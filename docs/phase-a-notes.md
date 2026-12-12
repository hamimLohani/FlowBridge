# FlowBridge Phase A: Triggers & Execution Control Notes

This document records the design, contracts, schema changes, runtime behavior, and verification for **Phase A** of evolving FlowBridge into an n8n-class workflow platform.

---

## Summary of Changes

Phase A adds three capabilities to the v1 baseline:
1. **Schedule / Cron Trigger (`schedule`)**: Timezone-aware 5-field cron workflows dispatched periodically by Celery Beat with atomic slot claiming.
2. **Synchronous Webhook Responses (`respond_to_webhook` + `WebhookParams.response_mode`)**: Webhook triggers can either acknowledge immediately (`202`) or wait for workflow execution and return a custom or last-node HTTP response.
3. **Execution Cancel & Replay**: Cooperative cancellation (`POST /api/executions/{id}/cancel`) and snapshot replay (`POST /api/executions/{id}/replay`), wired into the worker and the Run Details UI.

---

## 1. Contracts & Validation

- **Enums** ([backend/app/contracts/models.py](file:///Users/Inz_mac/Developer/SPL/FlowBridge/backend/app/contracts/models.py)):
  - Added `NodeType.SCHEDULE` (`"schedule"`) and `NodeType.RESPOND_TO_WEBHOOK` (`"respond_to_webhook"`).
  - Added `TriggerType.SCHEDULE` (`"schedule"`).
- **Node Parameter Models** ([backend/app/contracts/params.py](file:///Users/Inz_mac/Developer/SPL/FlowBridge/backend/app/contracts/params.py)):
  - `WebhookParams`: added `response_mode` (`"on_received" | "last_node" | "response_node"`, default `"on_received"`) and `timeout_seconds` (`1..120`, default `30`).
  - `ScheduleParams`: `cron` (default `"*/5 * * * *"`), `timezone` (default `"UTC"`), and `sample_data` (`dict[str, Any]`).
  - `RespondToWebhookParams`: `status_code` (`100..599`, default `200`), `headers` (`dict[str, str]`), and `body` (default `"{{ item }}"`).
- **Node Specs** ([backend/app/contracts/specs.py](file:///Users/Inz_mac/Developer/SPL/FlowBridge/backend/app/contracts/specs.py)):
  - Registered `schedule` (`trigger`, output `"main"`) and `respond_to_webhook` (`action`, output `"main"`).
- **Cron Evaluator** ([backend/app/contracts/cron.py](file:///Users/Inz_mac/Developer/SPL/FlowBridge/backend/app/contracts/cron.py)):
  - Zero-dependency 5-field parser (`parse_cron`) supporting `*`, steps (`*/n`), ranges (`a-b`, `a-b/n`), comma lists, month names (`JAN`–`DEC`), and weekday names/numbers (`SUN`–`SAT`, `0`–`7` where `0` and `7` both map to Sunday).
  - `validate_timezone` validates IANA zones via `zoneinfo.ZoneInfo`.
  - `due_slot(expr, tz_name, now)` returns the UTC minute-truncated slot timestamp if the schedule matches `now` in `tz_name`, or `None`.
- **Graph Validation** ([backend/app/contracts/validation.py](file:///Users/Inz_mac/Developer/SPL/FlowBridge/backend/app/contracts/validation.py)):
  - Emits `INVALID_CRON` or `INVALID_TIMEZONE` for invalid `schedule` trigger parameters.
  - Emits `MISSING_RESPONSE_NODE` if a `webhook` trigger sets `response_mode: "response_node"` without a `respond_to_webhook` node in the workflow.
- **Generated Contracts & Examples**:
  - Regenerated [contracts/workflow.schema.json](file:///Users/Inz_mac/Developer/SPL/FlowBridge/contracts/workflow.schema.json) and [contracts/node-types.json](file:///Users/Inz_mac/Developer/SPL/FlowBridge/contracts/node-types.json) via `backend/scripts/export_contracts.py`.
  - Added [contracts/examples/05-schedule-digest.json](file:///Users/Inz_mac/Developer/SPL/FlowBridge/contracts/examples/05-schedule-digest.json) and [contracts/examples/06-sync-webhook-response.json](file:///Users/Inz_mac/Developer/SPL/FlowBridge/contracts/examples/06-sync-webhook-response.json).
  - Updated [docs/00-contracts.md](file:///Users/Inz_mac/Developer/SPL/FlowBridge/docs/00-contracts.md) and [docs/api-contract.md](file:///Users/Inz_mac/Developer/SPL/FlowBridge/docs/api-contract.md).

---

## 2. Database Schema & Migration

- **Migration**: [backend/migrations/versions/0003_phase_a_triggers_and_cancel.py](file:///Users/Inz_mac/Developer/SPL/FlowBridge/backend/migrations/versions/0003_phase_a_triggers_and_cancel.py) (and reference SQL in [db/schema.sql](file:///Users/Inz_mac/Developer/SPL/FlowBridge/db/schema.sql)):
  - Replaces `executions_trigger_type_check` to allow `('manual', 'webhook', 'schedule')`.
  - Adds `executions.celery_task_id` (`text`) and `executions.webhook_response` (`jsonb`).
  - Adds `workflows.last_scheduled_at` (`timestamptz`) and partial index `idx_workflows_active_schedule` on `workflows (is_active) WHERE is_active = true`.
- **ORM Models** ([backend/app/database.py](file:///Users/Inz_mac/Developer/SPL/FlowBridge/backend/app/database.py)):
  - Added `last_scheduled_at` to `WorkflowRecord` and `celery_task_id`, `webhook_response` to `ExecutionRecord`.

---

## 3. Engine, Nodes, Worker & Scheduler

- **Nodes** ([backend/app/nodes/builtin.py](file:///Users/Inz_mac/Developer/SPL/FlowBridge/backend/app/nodes/builtin.py)):
  - `ScheduleTriggerNode`: passes the schedule trigger envelope through on `"main"`.
  - `RespondToWebhookNode`: attaches `{"status_code", "headers", "body"}` onto `output.meta["webhook_response"]` and passes `input.items` through unchanged on `"main"`.
- **Engine** ([backend/app/engine/runner.py](file:///Users/Inz_mac/Developer/SPL/FlowBridge/backend/app/engine/runner.py)):
  - `_make_trigger_payload` constructs `TriggerType.SCHEDULE` payloads (`scheduled_at`, `cron`, `timezone`, plus `sample_data`) when invoked without an explicit payload.
  - `WorkflowEngine.run(..., should_cancel=...)` checks `should_cancel()` before each node (and before retry backoff sleeps), transitioning to `ExecutionStatus.CANCELLED` and marking unstarted nodes `NodeRunStatus.SKIPPED`.
  - `_extract_webhook_response` populates `WorkflowRunResult.webhook_response` when `trigger_node.type == NodeType.WEBHOOK` and execution succeeds:
    - `response_mode == "response_node"`: reads `webhook_response` from the first succeeded `respond_to_webhook` node in topological order.
    - `response_mode == "last_node"`: returns `200` with the output data of the last succeeded node in topological order (`{}` if 0 items, single object if 1 item, array of objects if >1 items).
- **Worker & Beat** ([backend/app/worker.py](file:///Users/Inz_mac/Developer/SPL/FlowBridge/backend/app/worker.py), [compose.yaml](file:///Users/Inz_mac/Developer/SPL/FlowBridge/compose.yaml)):
  - `run_execution` passes `should_cancel` backed by `ExecutionRecord.status == "cancelled"`, preserves `"cancelled"` instead of overwriting it at completion, saves `webhook_response`, and publishes a best-effort completion signal on Redis channel `flowbridge:exec:{execution_id}`.
  - `dispatch_due_schedules` runs every 30 seconds via `celery_app.conf.beat_schedule` (and the new `beat` service in `compose.yaml`). For each active `schedule` workflow due at the current minute slot, it atomically claims `workflows.last_scheduled_at` with an `UPDATE ... WHERE last_scheduled_at IS NULL OR last_scheduled_at < slot` guard before creating and queueing the execution.

---

## 4. API Routes & Frontend Updates

- **API** ([backend/app/main.py](file:///Users/Inz_mac/Developer/SPL/FlowBridge/backend/app/main.py)):
  - `POST /api/executions/{execution_id}/cancel`: owner-scoped (`404` if unowned/missing, `409` if already terminal), atomically sets `status = "cancelled"`, revokes `celery_task_id` (best-effort), and wakes any synchronous webhook waiter.
  - `POST /api/executions/{execution_id}/replay`: owner-scoped, validates references on `definition_snapshot`, queues a fresh execution with the original `trigger_type`, `trigger_payload`, and `definition_snapshot` (`202 { execution_id }`).
  - `POST /api/workflows/{workflow_id}/run`: allows test-running both `manual_trigger` and `schedule` workflows.
  - `/api/hooks/{token}`: returns `202 { execution_id }` for `on_received`; for `last_node` / `response_node`, awaits completion via Redis pub/sub (`flowbridge:exec:{id}`) with DB polling fallback up to `timeout_seconds` (`504` on timeout, `502` on failed/cancelled/missing response, custom status/headers/body on success).
- **Frontend**:
  - [WorkflowNode.jsx](file:///Users/Inz_mac/Developer/SPL/FlowBridge/frontend/src/WorkflowNode.jsx) & [WorkflowEditor.jsx](file:///Users/Inz_mac/Developer/SPL/FlowBridge/frontend/src/WorkflowEditor.jsx): added icons/summaries for `schedule` and `respond_to_webhook`, JSON editor support for `respond_to_webhook.body`, and Active/Paused toolbar toggle for `schedule` workflows.
  - [RunPage.jsx](file:///Users/Inz_mac/Developer/SPL/FlowBridge/frontend/src/RunPage.jsx), [App.jsx](file:///Users/Inz_mac/Developer/SPL/FlowBridge/frontend/src/App.jsx), [style.css](file:///Users/Inz_mac/Developer/SPL/FlowBridge/frontend/src/style.css): added **Cancel** (while `queued`/`running`) and **Replay** (once terminal) buttons in the Run Details header.

---

## 5. Verification Status

- `backend/.venv/bin/python -m pytest -v backend/tests` — **149 passed** (`test_contracts.py`, `test_engine.py`, `test_worker.py`, `test_api.py`, `test_authz.py`, `test_hardening.py`, `test_mcp.py`, `test_app.py`).
- `npm --prefix frontend run build` — production bundle built (`vite build`).
- Not yet run against a live Docker Compose stack: Alembic migration `0003` and end-to-end Celery Beat scheduling / Redis pub/sub waiting.

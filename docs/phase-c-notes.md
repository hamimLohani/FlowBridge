# FlowBridge Phase C: Interactive Canvas UX & Live Streaming

This document tracks the implementation and verification of **Phase C (Phase 3)**.

---

## 1. Contract & Engine Support for Editor Tests
- **Pinned Test Data** ([backend/app/contracts/models.py](file:///Users/Inz_mac/Developer/SPL/FlowBridge/backend/app/contracts/models.py)):
  - Added optional `pinned_data: list[dict[str, Any]] | None = None` to `Node` and regenerated [contracts/workflow.schema.json](file:///Users/Inz_mac/Developer/SPL/FlowBridge/contracts/workflow.schema.json).
  - Production executions (`worker.py`) ignore `pinned_data`; editor test runs (`use_pinned_data=True`) emit pinned items directly without executing external requests.
- **Partial Execution & Cached Upstream Outputs** ([backend/app/engine/runner.py](file:///Users/Inz_mac/Developer/SPL/FlowBridge/backend/app/engine/runner.py)):
  - Added `stop_after_node_id`, `initial_outputs`, `use_pinned_data`, and `node_durations` (ms) to `WorkflowEngine.run()` / `WorkflowRunResult`.
  - `_ancestor_subgraph` limits execution to the target node and its ancestors while marking unrelated branches `skipped`.
  - [backend/app/worker.py](file:///Users/Inz_mac/Developer/SPL/FlowBridge/backend/app/worker.py) now populates `NodeRunRecord.duration_ms` and publishes an early Redis notification when transitioning `queued -> running`.

---

## 2. API Endpoints
- **`POST /api/workflows/test-step`** ([backend/app/main.py](file:///Users/Inz_mac/Developer/SPL/FlowBridge/backend/app/main.py)):
  - Synchronously validates and executes a draft or saved workflow up to `node_id`, optionally reusing `cached_outputs` and `pinned_data`, returning `node_statuses`, `node_inputs`, `node_outputs`, `node_errors`, and `node_durations`.
- **`GET /api/executions/{execution_id}/stream`** ([backend/app/main.py](file:///Users/Inz_mac/Developer/SPL/FlowBridge/backend/app/main.py)):
  - Owner-scoped SSE (`text/event-stream`, `X-Accel-Buffering: no`) streaming `execution` snapshots via Redis pub/sub (`flowbridge:exec:{id}`) with `0.5s` DB check fallback until terminal state.

---

## 3. Frontend Canvas & Inspector UX
- **Live Canvas Overlays** ([WorkflowNode.jsx](file:///Users/Inz_mac/Developer/SPL/FlowBridge/frontend/src/WorkflowNode.jsx), [WorkflowEditor.jsx](file:///Users/Inz_mac/Developer/SPL/FlowBridge/frontend/src/WorkflowEditor.jsx), [style.css](file:///Users/Inz_mac/Developer/SPL/FlowBridge/frontend/src/style.css)):
  - Added **Test canvas** toolbar action streaming live node statuses, per-node `duration_ms`, and edge item counts (`N items`) directly onto React Flow nodes and edges.
  - Added `PINNED` badge and status border/icon indicators (`running`, `success`, `failed`, `skipped`) on `WorkflowNode`.
- **Tabbed Inspector (`Parameters` | `Input` | `Output`)** ([WorkflowEditor.jsx](file:///Users/Inz_mac/Developer/SPL/FlowBridge/frontend/src/WorkflowEditor.jsx)):
  - Added **Test step** button in the inspector header.
  - **Input tab**: Schema field tree & Raw JSON toggle; clicking any field inserts `{{ item.path }}` into the last focused parameter input/textarea and copies it to clipboard.
  - **Output tab**: Per-handle output JSON viewer plus **Pin output** / **Pin JSON** / **Unpin** controls persisted in `node.pinned_data`.
- **Live Run Details** ([RunPage.jsx](file:///Users/Inz_mac/Developer/SPL/FlowBridge/frontend/src/RunPage.jsx)):
  - Uses `EventSource` on `/api/executions/{id}/stream` with automatic fallback to 2s polling.

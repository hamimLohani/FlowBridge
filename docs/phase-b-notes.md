# FlowBridge Phase B: Core Nodes, HTTP Credentials & Expression Filters

This document tracks the implementation and verification of **Phase B (Phase 2)** on top of Phase A.

---

## 1. Reusable HTTP Credentials
- **Migration**: [0004_phase_b_http_credentials.py](file:///Users/Inz_mac/Developer/SPL/FlowBridge/backend/migrations/versions/0004_phase_b_http_credentials.py) and [db/schema.sql](file:///Users/Inz_mac/Developer/SPL/FlowBridge/db/schema.sql) expand `credentials.type` to allow `http_bearer`, `http_api_key`, `http_basic`, and `http_header`.
- **API Validation** ([backend/app/main.py](file:///Users/Inz_mac/Developer/SPL/FlowBridge/backend/app/main.py)):
  - `POST /api/credentials` validates required fields per credential type (`token`/`bearer_token`, `key`/`value`/`location`, `username`/`password`, `headers`) and encrypts payloads via Fernet.
  - `_validate_workflow_references` validates static `http_request.credential_id` references against owned HTTP credentials at save and run time.
- **Runtime Injection** ([backend/app/nodes/builtin.py](file:///Users/Inz_mac/Developer/SPL/FlowBridge/backend/app/nodes/builtin.py)):
  - `HttpRequestParams.credential_id` (optional) loads the decrypted secret via `ctx.credentials.get(...)` and applies Bearer, Basic, API Key (header or query), or custom headers while preserving SSRF `Host` header pinning and explicit node-level overrides.

---

## 2. Core Flow-Control & Shaping Nodes
Added 4 new built-in node types across [models.py](file:///Users/Inz_mac/Developer/SPL/FlowBridge/backend/app/contracts/models.py), [params.py](file:///Users/Inz_mac/Developer/SPL/FlowBridge/backend/app/contracts/params.py), [specs.py](file:///Users/Inz_mac/Developer/SPL/FlowBridge/backend/app/contracts/specs.py), and [builtin.py](file:///Users/Inz_mac/Developer/SPL/FlowBridge/backend/app/nodes/builtin.py):

| Node Type | Handles | Parameters | Behavior |
|---|---|---|---|
| `switch` | `case_0`, `case_1`, `case_2`, `default` | `rules` (`left`, `operator`, `right`) | Per-item multi-branch routing; first matching rule wins, unmatched items go to `default`. |
| `merge` | `main` | `mode` (`append` / `combine_by_key` / `dedupe`), `key` | Combines active upstream items, merges objects by key, or deduplicates items. |
| `split_out` | `main` | `field`, `include_parent`, `target_key` | Expands an array (dot-path supported) into individual items; empty arrays skip downstream. |
| `wait` | `main` | `seconds` (`0..300`) | Pauses asynchronously before forwarding the input envelope unchanged. |

---

## 3. Safe Expression Pipe Filters
Upgraded [expressions.py](file:///Users/Inz_mac/Developer/SPL/FlowBridge/backend/app/engine/expressions.py) to support `{{ path | filter1 | filter2(arg) }}` without `eval` or arbitrary Python execution:
- **String & formatting**: `lower`, `upper`, `trim` / `strip`, `split`, `join`, `replace`, `str`
- **Numbers & JSON**: `int`, `float`, `bool`, `round`, `json`, `parse_json`
- **Collections & defaults**: `len` / `length`, `keys`, `values`, `first`, `last`, `default(value)`
- Strict path validation and allowlisted filter/literal parsing remain enforced (`EXPRESSION_ERROR` on unknown roots, unknown filters, or malformed quotes).

---

## 4. Frontend & Contracts
- Regenerated [contracts/workflow.schema.json](file:///Users/Inz_mac/Developer/SPL/FlowBridge/contracts/workflow.schema.json) and [contracts/node-types.json](file:///Users/Inz_mac/Developer/SPL/FlowBridge/contracts/node-types.json).
- Added [07-switch-split-merge.json](file:///Users/Inz_mac/Developer/SPL/FlowBridge/contracts/examples/07-switch-split-merge.json) and updated [00-contracts.md](file:///Users/Inz_mac/Developer/SPL/FlowBridge/docs/00-contracts.md) & [api-contract.md](file:///Users/Inz_mac/Developer/SPL/FlowBridge/docs/api-contract.md).
- Updated [WorkflowNode.jsx](file:///Users/Inz_mac/Developer/SPL/FlowBridge/frontend/src/WorkflowNode.jsx), [WorkflowEditor.jsx](file:///Users/Inz_mac/Developer/SPL/FlowBridge/frontend/src/WorkflowEditor.jsx), and [RunPage.jsx](file:///Users/Inz_mac/Developer/SPL/FlowBridge/frontend/src/RunPage.jsx) for multi-handle layout (4 outputs on `switch`), new node icons/summaries, and multi-type HTTP credential creation & selection.

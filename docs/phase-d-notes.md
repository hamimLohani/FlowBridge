# FlowBridge Phase D: Code, Postgres SQL, AI Agent, Sub-Workflows & Templates

This document tracks the implementation and verification of **Phase D (Phase 4)** of the n8n-class roadmap.

---

## 1. New Nodes & Credentials
- **Contracts & Migration**:
  - Added `NodeType.CODE`, `NodeType.SQL_QUERY`, `NodeType.AI_AGENT`, and `NodeType.EXECUTE_WORKFLOW` in [models.py](file:///Users/Inz_mac/Developer/SPL/FlowBridge/backend/app/contracts/models.py), [params.py](file:///Users/Inz_mac/Developer/SPL/FlowBridge/backend/app/contracts/params.py), and [specs.py](file:///Users/Inz_mac/Developer/SPL/FlowBridge/backend/app/contracts/specs.py).
  - Added migration [0005_phase_d_credentials.py](file:///Users/Inz_mac/Developer/SPL/FlowBridge/backend/migrations/versions/0005_phase_d_credentials.py) and updated [db/schema.sql](file:///Users/Inz_mac/Developer/SPL/FlowBridge/db/schema.sql) for `postgres` and `llm` credential types.
  - Added `subworkflow_depth` to `NodeContext` ([base.py](file:///Users/Inz_mac/Developer/SPL/FlowBridge/backend/app/nodes/base.py)) and propagated it in [runner.py](file:///Users/Inz_mac/Developer/SPL/FlowBridge/backend/app/engine/runner.py) (also skipping `render_value` on `CodeParams.code` so Python dicts/f-strings with `{{` aren't treated as expressions).
- **Sandboxed `code` Node** ([sandbox.py](file:///Users/Inz_mac/Developer/SPL/FlowBridge/backend/app/nodes/sandbox.py), [phase_d.py](file:///Users/Inz_mac/Developer/SPL/FlowBridge/backend/app/nodes/phase_d.py)):
  - AST-validated Python sandbox blocking imports, dunder identifiers, private/frame attributes, and non-subscript deletes.
  - AST loop-guard injects `__tick__()` checks capped at `100,000` iterations (`MAX_SANDBOX_STEPS`) and caps `range()` at `100,000` elements.
  - Supports `run_once_for_all_items` and `run_once_for_each_item`, exposing `items`, `item`, `trigger`, plus read-only `json`, `math`, and `re` helpers.
- **`sql_query` Node** ([phase_d.py](file:///Users/Inz_mac/Developer/SPL/FlowBridge/backend/app/nodes/phase_d.py)):
  - Uses encrypted `postgres` credentials (`dsn` or `host`/`port`/`database`/`user`/`password`) with `psycopg` and named `%(name)s` parameter binding.
  - Emits JSON-safe row items for `SELECT` (up to `max_rows`) or `{row_count}` for write statements.
- **`ai_agent` Node** ([phase_d.py](file:///Users/Inz_mac/Developer/SPL/FlowBridge/backend/app/nodes/phase_d.py)):
  - Uses encrypted `llm` credentials (`openai`, `anthropic`, `openai_compatible`) with SSRF validation on custom `base_url`.
  - Exposes user-owned MCP servers' cached tools (`server_ids`) and executes an iterative tool-calling loop up to `max_iterations` via `call_saved_tool`.
- **`execute_workflow` Node** ([phase_d.py](file:///Users/Inz_mac/Developer/SPL/FlowBridge/backend/app/nodes/phase_d.py)):
  - Invokes another workflow owned by the same user, maps `input_data` to its trigger type, enforces `max_depth` recursion guard, and returns the child workflow's final output.

---

## 2. API, Templates, Import/Export & UI
- **API** ([main.py](file:///Users/Inz_mac/Developer/SPL/FlowBridge/backend/app/main.py)):
  - Added `postgres` and `llm` credential validation in `POST /api/credentials` and save/run-time reference checks in `_validate_workflow_references` (including `MISSING_SUBWORKFLOW`).
  - Added `GET /api/templates` serving starter workflows from `contracts/examples/*.json`.
- **Frontend**:
  - [App.jsx](file:///Users/Inz_mac/Developer/SPL/FlowBridge/frontend/src/App.jsx): added **Templates** browser modal and **Import JSON** upload on `HomePage`.
  - [WorkflowEditor.jsx](file:///Users/Inz_mac/Developer/SPL/FlowBridge/frontend/src/WorkflowEditor.jsx), [WorkflowNode.jsx](file:///Users/Inz_mac/Developer/SPL/FlowBridge/frontend/src/WorkflowNode.jsx), [RunPage.jsx](file:///Users/Inz_mac/Developer/SPL/FlowBridge/frontend/src/RunPage.jsx): added **Export** JSON download, `postgres`/`llm` credential forms, sub-workflow picker, multi-MCP server checklist for `ai_agent`, code/SQL editor textareas, and new node icons/summaries.
- **Contracts & Examples**:
  - Added [08-code-sql-ai-subworkflow.json](file:///Users/Inz_mac/Developer/SPL/FlowBridge/contracts/examples/08-code-sql-ai-subworkflow.json), updated [00-contracts.md](file:///Users/Inz_mac/Developer/SPL/FlowBridge/docs/00-contracts.md) & [api-contract.md](file:///Users/Inz_mac/Developer/SPL/FlowBridge/docs/api-contract.md), and regenerated [contracts/](file:///Users/Inz_mac/Developer/SPL/FlowBridge/contracts/).

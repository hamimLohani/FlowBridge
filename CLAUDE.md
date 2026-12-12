# FlowBridge Project Guide

## Stack & Versions
- **Backend**: Python 3.12, FastAPI, Pydantic v2 (`>=2.6,<3`), SQLAlchemy 2 (`>=2.0,<3`), Alembic (`>=1.13,<2`), Celery 5 (`>=5.3,<6`) with Redis broker, PostgreSQL 16 (`psycopg[binary]`), `httpx`, `cryptography`, `mcp>=1.30,<2`.
- **Frontend**: React `18.3.1`, `@xyflow/react` `^13.0.2`, `lucide-react`, Vite `8.3.8` (`frontend/package.json`).
- **Containers**: Docker Compose (`compose.yaml`) running `frontend` (`:5173`), `api` (`:8000`), `worker`, `beat`, `redis`, `postgres` (plus `mailpit` under `--profile demo`).

## Folder Layout
- `backend/app/contracts/` — **Single source of truth** for workflow JSON, `Envelope`, `NodeResult`, node parameter models, cron parser, and graph validation.
- `contracts/` — Generated JSON Schemas, node catalog, and example workflows/templates (`python scripts/export_contracts.py` from `backend/`).
- `backend/app/engine/` — Pure-Python topological runner (`runner.py`) and safe path + pipe-filter `{{ }}` expression resolver (`expressions.py`).
- `backend/app/nodes/` — `BaseNode` contract (`base.py`), core built-ins (`builtin.py`), AST-validated Python sandbox (`sandbox.py`), and Phase D nodes (`phase_d.py`).
- `backend/app/main.py` — FastAPI API (`/api/*`), GitHub OAuth session auth, workflow CRUD, step tests, SSE stream, webhooks, credentials, MCP servers, templates.
- `backend/app/worker.py` — Celery task `app.worker.run_execution` (atomic `queued -> running` claim, cancellation checks, `node_runs` persistence) and Beat task `dispatch_due_schedules`.
- `backend/app/credentials.py` — Fernet encryption using key derived from `FLOWBRIDGE_SECRET_KEY`.
- `backend/app/mcp_client.py` — Official Python `mcp` SDK client (`streamable_http` and `sse` only).
- `frontend/src/` — React UI (`App.jsx`, `WorkflowEditor.jsx`, `WorkflowNode.jsx`, `RunPage.jsx`, `api.js`).
- `docs/` — Contracts (`00-contracts.md`), API contract (`api-contract.md`), architecture (`architecture.md`), decision log (`decision-log.md`), and phase notes (`roadmap-tracker.md`).

## Contracts & Workflow Rules
1. Do not change `backend/app/contracts/models.py` fields without updating `docs/00-contracts.md` and running `python scripts/export_contracts.py` from `backend/`.
2. Nodes communicate exclusively via `Envelope` (`items: list[Item]`, `meta: dict`). Absent output handles mark downstream-only branches as `skipped`.
3. Expressions (`{{ ... }}`) allow only strict path lookups and allowlisted pure pipe filters (no `eval` or arbitrary Python execution).

## Security & Reliability Rules
1. Every user-owned DB query must filter by `user_id` (`404` for missing or unowned resources).
2. Credential secrets (`smtp`, `mcp_auth`, `http_*`, `postgres`, `llm`) are encrypted with Fernet and never returned in API responses or logs.
3. `HttpRequestNode` rejects non-HTTP(S), embedded credentials, redirects, and private/non-global DNS targets (unless `FLOWBRIDGE_ALLOW_PRIVATE_URLS=true` is explicitly set for local dev), and streams responses up to `FLOWBRIDGE_HTTP_MAX_RESPONSE_BYTES`.
4. Webhook triggers (`/api/hooks/{token}`) require `is_active = True`, enforce the 1 MiB body limit (`413`), and support `Idempotency-Key`.

## Verification Commands
```bash
# Backend tests (from backend/)
.venv/bin/python -m pytest -v

# Regenerate contracts check (from backend/)
.venv/bin/python scripts/export_contracts.py

# Frontend production build (from repo root)
npm --prefix frontend run build
```

# FlowBridge n8n-Class Roadmap Tracker

Live status tracker for evolving FlowBridge beyond v1.

| Phase | Scope | Status | Notes |
|---|---|---|---|
| **Baseline (Steps 0–7)** | Core DAG engine, GitHub OAuth, React Flow editor, webhooks, SMTP, MCP client, hardening | **Done** | Baseline merged in `main` (`805bd7e`) |
| **Phase A (Phase 1)** | Cancel & Replay executions, Cron Schedule trigger + Beat, Synchronous Webhooks (`respond_to_webhook` / `last_node`) | **Done** | [phase-a-notes.md](phase-a-notes.md) |
| **Phase B (Phase 2)** | Generic HTTP credentials (`bearer`, `api_key`, `basic`, `header`), `switch` / `merge` / `split_out` / `wait` nodes, safe `{{ }}` pipe filters | **Done** | [phase-b-notes.md](phase-b-notes.md) |
| **Phase C (Phase 3)** | Interactive canvas UX: single-node "Test Step", inline input/output JSON & schema inspector, click-to-insert expression picker, pinned test data, live SSE/WS canvas execution status | **Done** | [phase-c-notes.md](phase-c-notes.md) |
| **Phase D (Phase 4)** | Sandboxed Code node, SQL/Postgres node, AI Agent node (LLM + MCP tool loop), sub-workflows, workflow templates & JSON import/export | **Done** | [phase-d-notes.md](phase-d-notes.md) |

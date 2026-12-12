"""Tests for Phase D: sandboxed Code, Postgres SQL, AI Agent + MCP loop, Execute Workflow, and templates."""
from __future__ import annotations

import asyncio
import ipaddress
import json
from datetime import datetime, timezone
from decimal import Decimal
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient

from app.contracts import ErrorCode, ExecutionStatus
from app.database import MCPServerRecord, User, WorkflowRecord, get_db
from app.engine import WorkflowEngine
from app.main import app, get_current_user


@pytest.fixture(autouse=True)
def public_dns(monkeypatch):
    async def resolve(_host, _port):
        return [ipaddress.ip_address("93.184.216.34")]

    monkeypatch.setattr("app.nodes.builtin._resolve_host_addresses", resolve)


def test_code_node_all_items_and_each_item_and_nested_braces():
    wf = {
        "schema_version": 1,
        "name": "Code",
        "nodes": [
            {"id": "s", "type": "manual_trigger", "name": "S", "params": {"sample_data": {"rows": [{"n": 2}, {"n": 5}]}}},
            {"id": "sp", "type": "split_out", "name": "Split", "params": {"field": "rows"}},
            {
                "id": "all",
                "type": "code",
                "name": "All",
                "params": {
                    "mode": "run_once_for_all_items",
                    "code": "return {'total': sum(x['n'] for x in items), 'nested': {'ok': True}}",
                },
            },
            {
                "id": "each",
                "type": "code",
                "name": "Each",
                "params": {
                    "mode": "run_once_for_each_item",
                    "code": "return {'doubled': item['total'] * 2, 'label': f'{{total={item[\"total\"]}}}' }",
                },
            },
        ],
        "edges": [
            {"id": "e1", "source": "s", "target": "sp"},
            {"id": "e2", "source": "sp", "target": "all"},
            {"id": "e3", "source": "all", "target": "each"},
        ],
    }

    res = asyncio.run(WorkflowEngine().run(wf))
    assert res.status == ExecutionStatus.SUCCESS
    assert res.outputs["all"]["main"].first() == {"total": 7, "nested": {"ok": True}}
    assert res.outputs["each"]["main"].first() == {"doubled": 14, "label": "{total=7}"}


@pytest.mark.parametrize(
    "bad_code",
    [
        "import os\nreturn {}",
        "from sys import exit\nreturn {}",
        "return {'x': ().__class__.__bases__}",
        "x = [1]\ndel x\nreturn {}",
        "while True:\n    pass",
    ],
)
def test_code_node_blocks_unsafe_syntax_and_infinite_loops(bad_code):
    wf = {
        "schema_version": 1,
        "name": "Unsafe Code",
        "nodes": [
            {"id": "s", "type": "manual_trigger", "name": "S"},
            {"id": "c", "type": "code", "name": "C", "params": {"code": bad_code}},
        ],
        "edges": [{"id": "e1", "source": "s", "target": "c"}],
    }
    res = asyncio.run(WorkflowEngine().run(wf))
    assert res.status == ExecutionStatus.FAILED
    assert res.node_results["c"].error.code == ErrorCode.NODE_ERROR


def test_sql_query_node_executes_parameterized_select_and_insert(monkeypatch):
    executed = []
    created_at = datetime(2026, 12, 12, 9, 0, tzinfo=timezone.utc)
    row_uuid = uuid4()

    class FakeCursor:
        def __init__(self, mode):
            self.mode = mode
            self.description = [type("C", (), {"name": "id"})(), type("C", (), {"name": "amount"})(), type("C", (), {"name": "created_at"})()] if mode == "select" else None
            self.rowcount = 1

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def execute(self, query, params=None):
            executed.append((query, params))

        def fetchmany(self, _limit):
            return [(row_uuid, Decimal("42.50"), created_at)]

    class FakeConn:
        def __init__(self, dsn, **_kwargs):
            self.dsn = dsn

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def cursor(self):
            return FakeCursor(executed_mode)

    executed_mode = "select"
    monkeypatch.setattr("app.nodes.phase_d.psycopg.connect", lambda dsn, **kw: FakeConn(dsn, **kw))

    class Store:
        async def get(self, _cid):
            return {"host": "db.internal", "port": 5432, "database": "app", "user": "svc", "password": "pw"}

    wf_select = {
        "schema_version": 1,
        "name": "SQL Select",
        "nodes": [
            {"id": "s", "type": "manual_trigger", "name": "S", "params": {"sample_data": {"cid": 7}}},
            {
                "id": "q",
                "type": "sql_query",
                "name": "Query",
                "params": {"credential_id": "pg-1", "query": "SELECT id, amount, created_at FROM orders WHERE cid = %(cid)s", "parameters": {"cid": "{{ item.cid }}"}},
            },
        ],
        "edges": [{"id": "e1", "source": "s", "target": "q"}],
    }
    res = asyncio.run(WorkflowEngine().run(wf_select, credentials=Store()))
    assert res.status == ExecutionStatus.SUCCESS
    assert res.outputs["q"]["main"].first() == {
        "id": str(row_uuid),
        "amount": 42.5,
        "created_at": created_at.isoformat(),
    }
    assert executed == [("SELECT id, amount, created_at FROM orders WHERE cid = %(cid)s", {"cid": 7})]

    executed_mode = "write"
    res2 = asyncio.run(WorkflowEngine().run(wf_select, credentials=Store()))
    assert res2.status == ExecutionStatus.SUCCESS
    assert res2.outputs["q"]["main"].first() == {"row_count": 1}


def test_ai_agent_node_runs_openai_mcp_tool_loop(monkeypatch):
    srv_id = uuid4()
    user_id = uuid4()
    server = MCPServerRecord(
        id=srv_id,
        user_id=user_id,
        name="Math",
        transport="streamable_http",
        url="https://mcp.example.com/mcp",
        tools_cache=[{"name": "add_numbers", "description": "Add two numbers", "input_schema": {"type": "object", "properties": {"a": {"type": "integer"}, "b": {"type": "integer"}}}}],
    )

    class FakeSession:
        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def query(self, _model):
            return type(
                "Q",
                (),
                {"filter": lambda _self, *_args: type("F", (), {"all": lambda _s: [server]})()},
            )()

    monkeypatch.setattr("app.nodes.phase_d.SessionLocal", lambda: FakeSession())

    async def fake_call_saved_tool(_ctx, got_srv_id, tool_name, arguments):
        assert got_srv_id == str(srv_id)
        assert tool_name == "add_numbers"
        return {"content": [{"type": "text", "text": str(arguments["a"] + arguments["b"])}], "structured": {"sum": arguments["a"] + arguments["b"]}, "is_error": False}

    monkeypatch.setattr("app.nodes.phase_d.call_saved_tool", fake_call_saved_tool)

    turn = 0
    original_client = httpx.AsyncClient

    def llm_handler(request: httpx.Request) -> httpx.Response:
        nonlocal turn
        turn += 1
        if turn == 1:
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": None,
                                "tool_calls": [
                                    {
                                        "id": "call_1",
                                        "type": "function",
                                        "function": {"name": "add_numbers", "arguments": json.dumps({"a": 3, "b": 4})},
                                    }
                                ],
                            }
                        }
                    ]
                },
            )
        body = json.loads(request.content.decode())
        assert body["messages"][-1]["role"] == "tool"
        assert "7" in body["messages"][-1]["content"]
        return httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": "The answer is 7."}}]})

    monkeypatch.setattr(
        "app.nodes.phase_d.httpx.AsyncClient",
        lambda **kwargs: original_client(transport=httpx.MockTransport(llm_handler), **kwargs),
    )

    class Store:
        async def get(self, _cid):
            return {"provider": "openai", "api_key": "sk-test"}

    wf = {
        "schema_version": 1,
        "name": "AI Agent",
        "nodes": [
            {"id": "s", "type": "manual_trigger", "name": "S", "params": {"sample_data": {"x": 3, "y": 4}}},
            {
                "id": "ai",
                "type": "ai_agent",
                "name": "Agent",
                "params": {
                    "credential_id": "llm-1",
                    "model": "gpt-4o-mini",
                    "prompt": "Add {{ item.x }} and {{ item.y }}",
                    "server_ids": [str(srv_id)],
                },
            },
        ],
        "edges": [{"id": "e1", "source": "s", "target": "ai"}],
    }

    res = asyncio.run(WorkflowEngine().run(wf, user_id=str(user_id), credentials=Store()))
    assert res.status == ExecutionStatus.SUCCESS
    out = res.outputs["ai"]["main"].first()
    assert out["output"] == "The answer is 7."
    assert out["iterations"] == 2
    assert len(out["tool_calls"]) == 1
    assert out["tool_calls"][0]["tool"] == "add_numbers"


def test_execute_workflow_runs_child_and_enforces_depth_limit(monkeypatch):
    user_id = uuid4()
    child_id = uuid4()
    child_record = WorkflowRecord(
        id=child_id,
        user_id=user_id,
        name="Child",
        description="",
        definition={
            "schema_version": 1,
            "name": "Child",
            "nodes": [
                {"id": "t", "type": "manual_trigger", "name": "T"},
                {"id": "d", "type": "data_processing", "name": "D", "params": {"fields": {"from_child": True, "echo": "{{ item.msg }}"}}},
            ],
            "edges": [{"id": "e1", "source": "t", "target": "d"}],
        },
        schema_version=1,
        version=1,
        is_active=True,
        webhook_token="child-tok",
    )

    class FakeSession:
        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def query(self, _model):
            return type(
                "Q",
                (),
                {"filter_by": lambda _s, **_kw: type("F", (), {"first": lambda _x: child_record})()},
            )()

    monkeypatch.setattr("app.nodes.phase_d.SessionLocal", lambda: FakeSession())

    parent_wf = {
        "schema_version": 1,
        "name": "Parent",
        "nodes": [
            {"id": "s", "type": "manual_trigger", "name": "S", "params": {"sample_data": {"msg": "hello"}}},
            {"id": "sub", "type": "execute_workflow", "name": "Call Child", "params": {"workflow_id": str(child_id), "input_data": {"msg": "{{ item.msg }}"}, "max_depth": 2}},
        ],
        "edges": [{"id": "e1", "source": "s", "target": "sub"}],
    }

    res = asyncio.run(WorkflowEngine().run(parent_wf, user_id=str(user_id)))
    assert res.status == ExecutionStatus.SUCCESS
    assert res.outputs["sub"]["main"].first() == {"msg": "hello", "from_child": True, "echo": "hello"}

    too_deep = asyncio.run(WorkflowEngine().run(parent_wf, user_id=str(user_id), subworkflow_depth=2))
    assert too_deep.status == ExecutionStatus.FAILED
    assert "max depth" in too_deep.node_results["sub"].error.message


def test_api_templates_and_phase_d_credentials_and_refs():
    user = User(id=uuid4(), github_id=1, login="alice")

    class FakeDB:
        def add(self, _r):
            pass

        def commit(self):
            pass

        def refresh(self, r):
            r.id = uuid4()

        def scalars(self, _q):
            return type("R", (), {"all": lambda self: []})()

    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_db] = lambda: (yield FakeDB())
    try:
        tpl_res = TestClient(app).get("/api/templates")
        pg_ok = TestClient(app).post("/api/credentials", json={"name": "PG", "type": "postgres", "data": {"dsn": "postgresql://u:p@db:5432/app"}})
        llm_ok = TestClient(app).post("/api/credentials", json={"name": "OpenAI", "type": "llm", "data": {"provider": "openai", "api_key": "sk-123"}})
        llm_bad = TestClient(app).post("/api/credentials", json={"name": "Bad LLM", "type": "llm", "data": {"provider": "unknown", "api_key": "sk-123"}})
        missing_sub = TestClient(app).post(
            "/api/workflows",
            json={
                "schema_version": 1,
                "name": "Missing Sub",
                "nodes": [
                    {"id": "t", "type": "manual_trigger", "name": "T"},
                    {"id": "sub", "type": "execute_workflow", "name": "Sub", "params": {"workflow_id": str(uuid4())}},
                ],
                "edges": [{"id": "e1", "source": "t", "target": "sub"}],
            },
        )
    finally:
        app.dependency_overrides.pop(get_current_user, None)
        app.dependency_overrides.pop(get_db, None)

    assert tpl_res.status_code == 200
    assert len(tpl_res.json()["items"]) >= 8
    assert pg_ok.status_code == 201
    assert llm_ok.status_code == 201
    assert llm_bad.status_code == 422
    assert missing_sub.status_code == 422
    assert missing_sub.json()["error"]["issues"][0]["code"] == "MISSING_SUBWORKFLOW"

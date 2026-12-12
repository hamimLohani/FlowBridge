"""Tests for Phase C: test-step execution, pinned test data, cached upstream outputs, and SSE streaming."""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from uuid import uuid4

from fastapi.testclient import TestClient

from app.contracts import Envelope, ExecutionStatus, NodeRunStatus
from app.database import ExecutionRecord, NodeRunRecord, User, get_db
from app.engine import WorkflowEngine
from app.main import app, get_current_user


def test_engine_stop_after_node_id_and_initial_outputs():
    ran_nodes: list[str] = []

    workflow = {
        "schema_version": 1,
        "name": "Step Test",
        "nodes": [
            {"id": "start", "type": "manual_trigger", "name": "Start", "params": {"sample_data": {"x": 1}}},
            {"id": "a", "type": "data_processing", "name": "A", "params": {"fields": {"step": "a"}}},
            {"id": "b", "type": "data_processing", "name": "B", "params": {"fields": {"step": "b", "prev": "{{ item.cached }}"}}},
            {"id": "c", "type": "data_processing", "name": "C", "params": {"fields": {"step": "c"}}},
            {"id": "side", "type": "data_processing", "name": "Side", "params": {"fields": {"side": True}}},
        ],
        "edges": [
            {"id": "e1", "source": "start", "target": "a"},
            {"id": "e2", "source": "a", "target": "b"},
            {"id": "e3", "source": "b", "target": "c"},
            {"id": "e4", "source": "start", "target": "side"},
        ],
    }

    # Test stopping at `b` with `a` pre-cached
    res = asyncio.run(
        WorkflowEngine().run(
            workflow,
            stop_after_node_id="b",
            initial_outputs={"a": {"main": Envelope.of({"cached": "from-cache"})}},
        )
    )
    assert res.status == ExecutionStatus.SUCCESS
    assert res.node_statuses["b"] == NodeRunStatus.SUCCESS
    assert res.node_statuses["c"] == NodeRunStatus.SKIPPED
    assert res.node_statuses["side"] == NodeRunStatus.SKIPPED
    assert res.outputs["b"]["main"].first()["prev"] == "from-cache"
    assert isinstance(res.node_durations["b"], int)
    assert ran_nodes == []


def test_engine_uses_pinned_data_only_when_enabled():
    workflow = {
        "schema_version": 1,
        "name": "Pinned Data",
        "nodes": [
            {"id": "start", "type": "manual_trigger", "name": "Start", "params": {"sample_data": {"live": True}}},
            {
                "id": "fetch",
                "type": "http_request",
                "name": "HTTP",
                "params": {"url": "http://127.0.0.1/blocked-in-live"},
                "pinned_data": [{"id": 99, "source": "pinned"}],
            },
            {"id": "shape", "type": "data_processing", "name": "Shape", "params": {"fields": {"seen_id": "{{ item.id }}"}}},
        ],
        "edges": [
            {"id": "e1", "source": "start", "target": "fetch"},
            {"id": "e2", "source": "fetch", "target": "shape"},
        ],
    }

    # Live run ignores pinned_data -> HTTP request fails SSRF check
    live = asyncio.run(WorkflowEngine().run(workflow, use_pinned_data=False))
    assert live.status == ExecutionStatus.FAILED

    # Editor test run uses pinned_data -> succeeds without hitting HTTP
    test_run = asyncio.run(WorkflowEngine().run(workflow, use_pinned_data=True))
    assert test_run.status == ExecutionStatus.SUCCESS
    assert test_run.outputs["shape"]["main"].first()["seen_id"] == 99


def test_api_test_step_runs_draft_workflow_and_returns_io():
    user = User(id=uuid4(), github_id=1, login="alice")

    class EmptyDB:
        def scalars(self, _q):
            return type("R", (), {"all": lambda self: []})()

    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_db] = lambda: (yield EmptyDB())
    try:
        res = TestClient(app).post(
            "/api/workflows/test-step",
            json={
                "definition": {
                    "schema_version": 1,
                    "name": "Draft",
                    "nodes": [
                        {"id": "t", "type": "manual_trigger", "name": "T", "params": {"sample_data": {"name": "  Ava  "}}},
                        {"id": "s", "type": "data_processing", "name": "S", "params": {"fields": {"clean": "{{ item.name | trim | upper }}"}}},
                        {"id": "after", "type": "data_processing", "name": "After", "params": {"fields": {"x": 1}}},
                    ],
                    "edges": [
                        {"id": "e1", "source": "t", "target": "s"},
                        {"id": "e2", "source": "s", "target": "after"},
                    ],
                },
                "node_id": "s",
            },
        )
    finally:
        app.dependency_overrides.pop(get_current_user, None)
        app.dependency_overrides.pop(get_db, None)

    assert res.status_code == 200
    body = res.json()
    assert body["status"] == "success"
    assert body["target_node_id"] == "s"
    assert body["node_statuses"]["s"] == "success"
    assert body["node_statuses"]["after"] == "skipped"
    assert body["node_inputs"]["s"]["items"][0]["data"]["name"] == "  Ava  "
    assert body["node_outputs"]["s"]["main"]["items"][0]["data"]["clean"] == "AVA"
    assert isinstance(body["node_durations"]["s"], int)


def test_api_execution_stream_emits_sse_events_until_terminal():
    user = User(id=uuid4(), github_id=1, login="alice")
    now = datetime.now(timezone.utc)
    exec_id = uuid4()
    wf_id = uuid4()
    execution = ExecutionRecord(
        id=exec_id,
        workflow_id=wf_id,
        user_id=user.id,
        status="success",
        trigger_type="manual",
        trigger_payload={"type": "manual", "data": {}},
        definition_snapshot={"schema_version": 1, "name": "Demo", "nodes": [{"id": "t", "type": "manual_trigger", "name": "T"}], "edges": []},
        created_at=now,
        started_at=now,
        finished_at=now,
    )
    node_run = NodeRunRecord(
        id=uuid4(),
        execution_id=exec_id,
        node_id="t",
        node_type="manual_trigger",
        node_name="T",
        attempt=1,
        status="success",
        output_data={"main": {"items": [{"data": {"ok": True}}], "meta": {}}},
        duration_ms=4,
    )

    class StreamDB:
        def expire_all(self):
            pass

        def scalar(self, _q):
            return execution

        def scalars(self, _q):
            return type("R", (), {"all": lambda self: [node_run]})()

    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_db] = lambda: (yield StreamDB())
    try:
        res = TestClient(app).get(f"/api/executions/{exec_id}/stream")
    finally:
        app.dependency_overrides.pop(get_current_user, None)
        app.dependency_overrides.pop(get_db, None)

    assert res.status_code == 200
    assert res.headers["content-type"].startswith("text/event-stream")
    assert "event: execution" in res.text
    data_line = next(line for line in res.text.splitlines() if line.startswith("data: "))
    payload = json.loads(data_line.removeprefix("data: "))
    assert payload["id"] == str(exec_id)
    assert payload["status"] == "success"
    assert payload["node_runs"][0]["duration_ms"] == 4

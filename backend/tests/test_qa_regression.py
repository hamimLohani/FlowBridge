"""Senior QA regression & edge-case tests across cron, sync webhooks, cancellation, and replay."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient

from app.contracts import ExecutionStatus, cron_matches, due_slot, parse_cron
from app.database import ExecutionRecord, User, WorkflowRecord, get_db
from app.engine import WorkflowEngine
from app.main import app, get_current_user


@pytest.mark.parametrize(
    "bad_expr",
    [
        "",
        "* * * *",
        "* * * * * *",
        "*/0 * * * *",
        "60 * * * *",
        "* 24 * * *",
        "* * 0 * *",
        "* * 32 * *",
        "* * * 13 *",
        "* * * * 8",
        "10-5 * * * *",
        "* * * XYZ *",
        123,
    ],
)
def test_cron_rejects_malformed_expressions(bad_expr):
    with pytest.raises(ValueError):
        parse_cron(bad_expr)


def test_cron_named_months_weekdays_and_dom_dow_or_semantics():
    # Both DOM (15) and DOW (MON=1) specified -> matches on 15th OR any Monday in Dec
    assert cron_matches("0 9 15 DEC MON", datetime(2026, 12, 14, 9, 0))  # Monday Dec 14
    assert cron_matches("0 9 15 DEC MON", datetime(2026, 12, 15, 9, 0))  # Tuesday Dec 15
    assert not cron_matches("0 9 15 DEC MON", datetime(2026, 12, 16, 9, 0))  # Wednesday Dec 16
    assert cron_matches("0 0 * * 7", datetime(2026, 12, 13, 0, 0))  # Sunday = 7 or 0
    assert cron_matches("0 0 * * SUN", datetime(2026, 12, 13, 0, 0))


def test_due_slot_handles_non_utc_timezones():
    # 03:00 Asia/Dhaka (+06:00) == 21:00 UTC previous day
    slot = due_slot("0 3 * * *", "Asia/Dhaka", datetime(2026, 12, 12, 21, 0, 45, tzinfo=timezone.utc))
    assert slot == datetime(2026, 12, 12, 21, 0, tzinfo=timezone.utc)
    assert due_slot("0 3 * * *", "Asia/Dhaka", datetime(2026, 12, 12, 21, 1, 0, tzinfo=timezone.utc)) is None


def test_engine_marks_cancelled_even_if_retry_fails_with_on_error_stop(monkeypatch):
    original_client = httpx.AsyncClient

    def failing_client(**kwargs):
        return original_client(
            transport=httpx.MockTransport(lambda _req: httpx.Response(503, text="down")),
            **kwargs,
        )

    monkeypatch.setattr("app.nodes.builtin.httpx.AsyncClient", failing_client)
    monkeypatch.setattr("app.nodes.builtin._resolve_host_addresses", lambda _h, _p: asyncio.sleep(0, result=[]))

    import ipaddress

    async def pub_ip(_h, _p):
        return [ipaddress.ip_address("93.184.216.34")]

    monkeypatch.setattr("app.nodes.builtin._resolve_host_addresses", pub_ip)

    checks = 0

    def cancel_during_retry() -> bool:
        nonlocal checks
        checks += 1
        # 1st check before trigger, 2nd check before http node -> False; 3rd check before retry sleep -> True
        return checks >= 3

    workflow = {
        "schema_version": 1,
        "name": "Cancel during retry",
        "nodes": [
            {"id": "start", "type": "manual_trigger", "name": "Start"},
            {
                "id": "req",
                "type": "http_request",
                "name": "Req",
                "params": {"url": "https://service.test/"},
                "retry": {"max_attempts": 3, "backoff_seconds": 5, "backoff_multiplier": 2},
                "on_error": "stop",
            },
        ],
        "edges": [{"id": "e1", "source": "start", "target": "req"}],
    }

    result = asyncio.run(WorkflowEngine().run(workflow, should_cancel=cancel_during_retry))
    assert result.status == ExecutionStatus.CANCELLED


def test_sync_webhook_handles_blank_timeout_204_and_text_body(monkeypatch):
    now = datetime.now(timezone.utc)

    def make_record(params):
        return WorkflowRecord(
            id=uuid4(),
            user_id=uuid4(),
            name="Sync",
            description="",
            definition={
                "schema_version": 1,
                "name": "Sync",
                "nodes": [
                    {"id": "hook", "type": "webhook", "name": "Hook", "params": params},
                    {"id": "reply", "type": "respond_to_webhook", "name": "Reply", "params": {}},
                ],
                "edges": [{"id": "e1", "source": "hook", "target": "reply"}],
            },
            schema_version=1,
            version=1,
            is_active=True,
            webhook_token="tok",
            created_at=now,
            updated_at=now,
        )

    def run_hook(params, webhook_response):
        record = make_record(params)

        class FakeDB:
            def __init__(self):
                self.execution = None
                self.calls = 0

            def scalar(self, _q):
                self.calls += 1
                if self.calls == 1:
                    return record
                self.execution.status = "success"
                self.execution.webhook_response = webhook_response
                return self.execution

            def add(self, ex):
                self.execution = ex

            def commit(self):
                pass

            def refresh(self, ex):
                ex.id = uuid4()

        monkeypatch.setattr("app.main.celery_app.send_task", lambda name, args: None)
        app.dependency_overrides[get_db] = lambda: (yield FakeDB())
        try:
            return TestClient(app).post("/api/hooks/tok", json={"x": 1})
        finally:
            app.dependency_overrides.pop(get_db, None)

    # Blank timeout_seconds from cleared UI input must not 500
    r_204 = run_hook({"http_method": "POST", "response_mode": "response_node", "timeout_seconds": ""}, {"status_code": 204, "headers": {"X-Done": "1"}, "body": ""})
    assert r_204.status_code == 204
    assert r_204.headers["X-Done"] == "1"
    assert r_204.content == b""

    r_text = run_hook({"http_method": "POST", "response_mode": "response_node", "timeout_seconds": None}, {"status_code": 200, "headers": {}, "body": "accepted"})
    assert r_text.status_code == 200
    assert r_text.text == "accepted"
    assert r_text.headers["content-type"].startswith("text/plain")


def test_sync_webhook_returns_502_on_failed_execution_and_504_on_timeout(monkeypatch):
    now = datetime.now(timezone.utc)
    record = WorkflowRecord(
        id=uuid4(),
        user_id=uuid4(),
        name="Sync",
        description="",
        definition={
            "schema_version": 1,
            "name": "Sync",
            "nodes": [
                {"id": "hook", "type": "webhook", "name": "Hook", "params": {"http_method": "POST", "response_mode": "last_node", "timeout_seconds": 1}},
            ],
            "edges": [],
        },
        schema_version=1,
        version=1,
        is_active=True,
        webhook_token="tok-fail",
        created_at=now,
        updated_at=now,
    )

    class FailDB:
        def __init__(self):
            self.execution = None
            self.calls = 0

        def scalar(self, _q):
            self.calls += 1
            if self.calls == 1:
                return record
            self.execution.status = "failed"
            self.execution.error = {"code": "NODE_ERROR", "message": "boom"}
            return self.execution

        def add(self, ex):
            self.execution = ex

        def commit(self):
            pass

        def refresh(self, ex):
            ex.id = uuid4()

    monkeypatch.setattr("app.main.celery_app.send_task", lambda name, args: None)
    app.dependency_overrides[get_db] = lambda: (yield FailDB())
    try:
        res_fail = TestClient(app).post("/api/hooks/tok-fail", json={})
    finally:
        app.dependency_overrides.pop(get_db, None)
    assert res_fail.status_code == 502
    assert res_fail.json()["error"]["code"] == "NODE_ERROR"

    async def immediate_timeout(_db, _eid, _timeout):
        return None

    class TimeoutDB:
        def scalar(self, _q):
            return record

        def add(self, _ex):
            pass

        def commit(self):
            pass

        def refresh(self, ex):
            ex.id = uuid4()

    monkeypatch.setattr("app.main._wait_for_execution_completion", immediate_timeout)
    app.dependency_overrides[get_db] = lambda: (yield TimeoutDB())
    try:
        res_timeout = TestClient(app).post("/api/hooks/tok-fail", json={})
    finally:
        app.dependency_overrides.pop(get_db, None)
    assert res_timeout.status_code == 504
    assert res_timeout.json()["error"]["code"] == "WEBHOOK_TIMEOUT"


def test_run_endpoint_accepts_schedule_workflow_for_manual_test_run(monkeypatch):
    user = User(id=uuid4(), github_id=1, login="alice")
    now = datetime.now(timezone.utc)
    wf = WorkflowRecord(
        id=uuid4(),
        user_id=user.id,
        name="Cron test",
        description="",
        definition={
            "schema_version": 1,
            "name": "Cron test",
            "nodes": [{"id": "sched", "type": "schedule", "name": "Cron", "params": {"cron": "0 9 * * *", "timezone": "UTC", "sample_data": {"env": "staging"}}}],
            "edges": [],
        },
        schema_version=1,
        version=1,
        is_active=True,
        webhook_token="tok",
        created_at=now,
        updated_at=now,
    )
    queued = []

    class FakeDB:
        def __init__(self):
            self.added = []

        def scalar(self, _q):
            return wf

        def add(self, item):
            self.added.append(item)

        def commit(self):
            pass

        def refresh(self, item):
            item.id = uuid4()

    db = FakeDB()
    monkeypatch.setattr("app.main.celery_app.send_task", lambda name, args: queued.append((name, args)))
    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_db] = lambda: (yield db)
    try:
        res = TestClient(app).post(f"/api/workflows/{wf.id}/run", json={})
    finally:
        app.dependency_overrides.pop(get_current_user, None)
        app.dependency_overrides.pop(get_db, None)

    assert res.status_code == 202
    assert len(db.added) == 1
    assert db.added[0].trigger_type == "schedule"
    assert db.added[0].trigger_payload["data"]["env"] == "staging"
    assert len(queued) == 1

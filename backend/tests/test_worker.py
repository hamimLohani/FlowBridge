"""Unit tests for Celery worker execution claiming and persistence."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from uuid import uuid4

from app.contracts import ErrorCode, ExecutionStatus, NodeRunStatus, TriggerType
from app.database import ExecutionRecord, NodeRunRecord, WorkflowRecord
from app.worker import dispatch_due_schedules, run_execution


def _execution_record(user_id, workflow_id, execution_id) -> ExecutionRecord:
    now = datetime.now(timezone.utc)
    return ExecutionRecord(
        id=execution_id,
        workflow_id=workflow_id,
        user_id=user_id,
        status="queued",
        trigger_type=TriggerType.MANUAL.value,
        trigger_payload={"type": "manual", "data": {"order": 42}},
        definition_snapshot={
            "schema_version": 1,
            "name": "Worker Demo",
            "description": "",
            "nodes": [
                {"id": "start", "type": "manual_trigger", "name": "Start"},
                {"id": "shape", "type": "data_processing", "name": "Shape", "params": {"fields": {"ok": True}}},
            ],
            "edges": [{"id": "e1", "source": "start", "target": "shape"}],
        },
        created_at=now,
    )


def test_worker_ignores_invalid_uuids():
    assert run_execution("not-a-uuid", str(uuid4())) == {"status": "invalid"}
    assert run_execution(str(uuid4()), "not-a-uuid") == {"status": "invalid"}


def test_worker_ignores_already_claimed_execution(monkeypatch):
    class FakeSession:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def scalar(self, _query):
            return None

    monkeypatch.setattr("app.worker.SessionLocal", lambda: FakeSession())

    assert run_execution(str(uuid4()), str(uuid4())) == {"status": "ignored"}


def test_worker_claims_queued_execution_and_persists_node_runs(monkeypatch):
    user_id = uuid4()
    workflow_id = uuid4()
    execution_id = uuid4()
    record = _execution_record(user_id, workflow_id, execution_id)
    added_records = []

    class FakeSession:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def scalar(self, _query):
            return record

        def add(self, item):
            added_records.append(item)

        def commit(self):
            pass

    monkeypatch.setattr("app.worker.SessionLocal", lambda: FakeSession())

    result = run_execution(str(execution_id), str(user_id))

    assert result == {"status": ExecutionStatus.SUCCESS.value}
    assert record.status == ExecutionStatus.SUCCESS.value
    assert record.finished_at is not None
    assert record.error is None
    assert len(added_records) == 2
    assert all(isinstance(item, NodeRunRecord) for item in added_records)
    assert {item.node_id: item.status for item in added_records} == {
        "start": NodeRunStatus.SUCCESS.value,
        "shape": NodeRunStatus.SUCCESS.value,
    }


def test_worker_marks_execution_timed_out_on_run_timeout(monkeypatch):
    user_id = uuid4()
    workflow_id = uuid4()
    execution_id = uuid4()
    record = _execution_record(user_id, workflow_id, execution_id)
    added_records = []

    class FakeSession:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def scalar(self, _query):
            return record

        def add(self, item):
            added_records.append(item)

        def commit(self):
            pass

    async def timeout_wait_for(coro, timeout):
        coro.close()
        raise asyncio.TimeoutError

    monkeypatch.setattr("app.worker.SessionLocal", lambda: FakeSession())
    monkeypatch.setattr("app.worker.asyncio.wait_for", timeout_wait_for)
    monkeypatch.setenv("FLOWBRIDGE_RUN_TIMEOUT_SECONDS", "12")

    result = run_execution(str(execution_id), str(user_id))

    assert result == {"status": ExecutionStatus.FAILED.value}
    assert record.status == ExecutionStatus.FAILED.value
    assert record.error["code"] == ErrorCode.TIMEOUT.value
    assert "12s" in record.error["message"]
    assert all(item.status == NodeRunStatus.SKIPPED.value for item in added_records)


def test_worker_preserves_cancelled_status_and_skips_overwriting(monkeypatch):
    user_id = uuid4()
    workflow_id = uuid4()
    execution_id = uuid4()
    record = _execution_record(user_id, workflow_id, execution_id)
    added_records = []

    class FakeSession:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def scalar(self, query):
            sql = str(query)
            if "SELECT executions.status" in sql:
                return ExecutionStatus.CANCELLED.value
            return record

        def add(self, item):
            added_records.append(item)

        def commit(self):
            pass

    monkeypatch.setattr("app.worker.SessionLocal", lambda: FakeSession())

    result = run_execution(str(execution_id), str(user_id))

    assert result == {"status": ExecutionStatus.CANCELLED.value}
    assert all(item.status == NodeRunStatus.SKIPPED.value for item in added_records)


def test_dispatch_due_schedules_claims_slot_and_enqueues_due_workflow(monkeypatch):
    user_id = uuid4()
    due_wf = WorkflowRecord(
        id=uuid4(),
        user_id=user_id,
        name="Due",
        description="",
        definition={
            "schema_version": 1,
            "name": "Due",
            "nodes": [
                {"id": "s", "type": "schedule", "name": "Cron", "params": {"cron": "0 9 * * *", "timezone": "UTC", "sample_data": {"job": "digest"}}},
            ],
            "edges": [],
        },
        schema_version=1,
        version=1,
        is_active=True,
        webhook_token="tok-1",
        last_scheduled_at=None,
    )
    not_due_wf = WorkflowRecord(
        id=uuid4(),
        user_id=user_id,
        name="Later",
        description="",
        definition={
            "schema_version": 1,
            "name": "Later",
            "nodes": [
                {"id": "s", "type": "schedule", "name": "Cron", "params": {"cron": "30 10 * * *", "timezone": "UTC"}},
            ],
            "edges": [],
        },
        schema_version=1,
        version=1,
        is_active=True,
        webhook_token="tok-2",
        last_scheduled_at=None,
    )
    added = []
    sent = []

    class FakeSession:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def scalars(self, _query):
            return type("R", (), {"all": lambda self: [due_wf, not_due_wf]})()

        def scalar(self, _query):
            return due_wf.id

        def add(self, item):
            added.append(item)

        def commit(self):
            pass

        def refresh(self, item):
            if getattr(item, "id", None) is None:
                item.id = uuid4()

    monkeypatch.setattr("app.worker.SessionLocal", lambda: FakeSession())
    monkeypatch.setattr("app.worker.celery_app.send_task", lambda name, args: sent.append((name, args)))

    summary = dispatch_due_schedules(now_iso="2026-12-12T09:00:25+00:00")

    assert summary == {"dispatched": 1}
    assert len(added) == 1
    assert added[0].trigger_type == TriggerType.SCHEDULE.value
    assert added[0].trigger_payload["data"]["job"] == "digest"
    assert len(sent) == 1

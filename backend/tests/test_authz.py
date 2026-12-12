"""Authorization matrix and webhook edge-case tests."""
from __future__ import annotations

from datetime import datetime, timezone
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import IntegrityError

from app.database import User, WorkflowRecord, get_db
from app.main import app, get_current_user

TARGET_ID = "00000000-0000-0000-0000-000000000099"
VALID_WORKFLOW = {
    "version": 1,
    "schema_version": 1,
    "name": "Demo",
    "nodes": [{"id": "trigger", "type": "manual_trigger", "name": "Manual"}],
    "edges": [],
}


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("GET", f"/api/workflows/{TARGET_ID}", None),
        ("PUT", f"/api/workflows/{TARGET_ID}", VALID_WORKFLOW),
        ("DELETE", f"/api/workflows/{TARGET_ID}", None),
        ("PATCH", f"/api/workflows/{TARGET_ID}/active", {"is_active": False}),
        ("POST", f"/api/workflows/{TARGET_ID}/run", {}),
        ("POST", f"/api/workflows/{TARGET_ID}/webhook-token/rotate", None),
        ("GET", f"/api/workflows/{TARGET_ID}/executions", None),
        ("GET", f"/api/executions/{TARGET_ID}", None),
        ("GET", f"/api/executions/{TARGET_ID}/stream", None),
        ("POST", f"/api/executions/{TARGET_ID}/cancel", None),
        ("POST", f"/api/executions/{TARGET_ID}/replay", None),
        ("DELETE", f"/api/credentials/{TARGET_ID}", None),
        ("DELETE", f"/api/mcp-servers/{TARGET_ID}", None),
        ("POST", f"/api/mcp-servers/{TARGET_ID}/refresh", None),
        ("GET", f"/api/mcp-servers/{TARGET_ID}/tools", None),
    ],
)
def test_cross_user_access_filters_by_user_id_and_returns_404(method, path, body):
    user_b = User(id=uuid4(), github_id=2, login="bob")
    queries: list[str] = []

    class OtherUserDatabase:
        def scalar(self, query):
            queries.append(str(query))
            return None

    app.dependency_overrides[get_current_user] = lambda: user_b
    app.dependency_overrides[get_db] = lambda: (yield OtherUserDatabase())
    try:
        response = TestClient(app).request(method, path, json=body)
    finally:
        app.dependency_overrides.pop(get_current_user, None)
        app.dependency_overrides.pop(get_db, None)

    assert response.status_code == 404
    assert queries, "expected a database query to run"
    assert all("user_id" in query for query in queries)


def _webhook_record(http_method: str = "POST") -> WorkflowRecord:
    now = datetime.now(timezone.utc)
    return WorkflowRecord(
        id=uuid4(),
        user_id=uuid4(),
        name="Hook",
        description="",
        definition={
            "schema_version": 1,
            "name": "Hook",
            "description": "",
            "nodes": [{"id": "hook", "type": "webhook", "name": "Webhook", "params": {"http_method": http_method}}],
            "edges": [],
        },
        schema_version=1,
        version=1,
        is_active=True,
        webhook_token="valid-token",
        created_at=now,
        updated_at=now,
    )


def test_webhook_rejects_wrong_http_method_with_405_and_allow_header():
    record = _webhook_record("POST")

    class FakeDatabase:
        def scalar(self, _query):
            return record

    app.dependency_overrides[get_db] = lambda: (yield FakeDatabase())
    try:
        response = TestClient(app).get("/api/hooks/valid-token")
    finally:
        app.dependency_overrides.pop(get_db, None)

    assert response.status_code == 405
    assert response.headers.get("allow") == "POST"


def test_webhook_rejects_invalid_idempotency_key():
    record = _webhook_record("POST")

    class FakeDatabase:
        def scalar(self, _query):
            return record

    app.dependency_overrides[get_db] = lambda: (yield FakeDatabase())
    try:
        blank = TestClient(app).post("/api/hooks/valid-token", json={}, headers={"Idempotency-Key": "   "})
        too_long = TestClient(app).post("/api/hooks/valid-token", json={}, headers={"Idempotency-Key": "k" * 256})
    finally:
        app.dependency_overrides.pop(get_db, None)

    assert blank.status_code == 422
    assert too_long.status_code == 422


def test_webhook_reuses_existing_execution_on_duplicate_idempotency_key(monkeypatch):
    record = _webhook_record("POST")
    existing_id = uuid4()
    queued = []

    class FakeDatabase:
        def __init__(self):
            self.calls = 0

        def scalar(self, _query):
            self.calls += 1
            if self.calls == 1:
                return record
            return type("Existing", (), {"id": existing_id})()

        def add(self, _execution):
            pass

        def commit(self):
            raise IntegrityError("dup", {}, Exception("duplicate key"))

        def rollback(self):
            pass

    monkeypatch.setattr("app.main.celery_app.send_task", lambda name, args: queued.append((name, args)))
    app.dependency_overrides[get_db] = lambda: (yield FakeDatabase())
    try:
        response = TestClient(app).post(
            "/api/hooks/valid-token",
            json={"event": "retry"},
            headers={"Idempotency-Key": "delivery-123"},
        )
    finally:
        app.dependency_overrides.pop(get_db, None)

    assert response.status_code == 202
    assert response.json() == {"execution_id": str(existing_id)}
    assert queued == []

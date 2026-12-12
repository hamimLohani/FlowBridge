"""Tests for Phase B: HTTP credentials, flow-control nodes, and safe expression filters."""
from __future__ import annotations

import asyncio
import base64
from datetime import datetime, timezone
import ipaddress
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient

from app.contracts import ErrorCode, ExecutionStatus, NodeRunStatus
from app.database import User, get_db
from app.engine import WorkflowEngine
from app.main import app, get_current_user


@pytest.fixture(autouse=True)
def public_dns(monkeypatch):
    async def resolve(_host, _port):
        return [ipaddress.ip_address("93.184.216.34")]

    monkeypatch.setattr("app.nodes.builtin._resolve_host_addresses", resolve)


def test_expression_pipe_filters_transform_and_preserve_types():
    workflow = {
        "schema_version": 1,
        "name": "Expression Filters",
        "nodes": [
            {"id": "start", "type": "manual_trigger", "name": "Start"},
            {
                "id": "shape",
                "type": "data_processing",
                "name": "Shape",
                "params": {
                    "operation": "set",
                    "fields": {
                        "clean": "{{ item.name | trim | lower }}",
                        "upper": "{{ item.name | trim | upper }}",
                        "count": "{{ item.qty | int }}",
                        "price": "{{ item.amount | round(1) }}",
                        "tags_csv": "{{ item.tags | join('|') }}",
                        "parts": "{{ item.csv | split(',') }}",
                        "first_tag": "{{ item.tags | first }}",
                        "last_tag": "{{ item.tags | last }}",
                        "tag_len": "{{ item.tags | len }}",
                        "fallback": "{{ item.missing | default('n/a') }}",
                        "replaced": "{{ item.code | replace('OLD', 'NEW') }}",
                        "parsed": "{{ item.raw_json | parse_json }}",
                        "encoded": "{{ item.meta | json }}",
                        "meta_keys": "{{ item.meta | keys }}",
                    },
                },
            },
        ],
        "edges": [{"id": "e1", "source": "start", "target": "shape"}],
    }
    payload = {
        "type": "manual",
        "data": {
            "name": "  Alice  ",
            "qty": "42",
            "amount": 12.345,
            "tags": ["alpha", "beta", "gamma"],
            "csv": "x,y,z",
            "code": "OLD-1",
            "raw_json": '{"ok":true}',
            "meta": {"a": 1, "b": 2},
        },
    }

    result = asyncio.run(WorkflowEngine().run(workflow, payload))
    assert result.status == ExecutionStatus.SUCCESS
    out = result.outputs["shape"]["main"].first()
    assert out["clean"] == "alice"
    assert out["upper"] == "ALICE"
    assert out["count"] == 42 and isinstance(out["count"], int)
    assert out["price"] == 12.3
    assert out["tags_csv"] == "alpha|beta|gamma"
    assert out["parts"] == ["x", "y", "z"]
    assert out["first_tag"] == "alpha"
    assert out["last_tag"] == "gamma"
    assert out["tag_len"] == 3
    assert out["fallback"] == "n/a"
    assert out["replaced"] == "NEW-1"
    assert out["parsed"] == {"ok": True}
    assert out["encoded"] == '{"a": 1, "b": 2}'
    assert out["meta_keys"] == ["a", "b"]


@pytest.mark.parametrize(
    "expr",
    [
        "{{ item.name | eval }}",
        "{{ item.name | __import__('os') }}",
        "{{ item.name | default('unterminated) }}",
        "{{ item.name | replace('only_one') }}",
        "{{ item.bad | int }}",
    ],
)
def test_expression_filters_reject_unsafe_or_invalid_usage(expr):
    workflow = {
        "schema_version": 1,
        "name": "Bad Filter",
        "nodes": [
            {"id": "start", "type": "manual_trigger", "name": "Start"},
            {"id": "shape", "type": "data_processing", "name": "Shape", "params": {"fields": {"x": expr}}},
        ],
        "edges": [{"id": "e1", "source": "start", "target": "shape"}],
    }
    result = asyncio.run(WorkflowEngine().run(workflow, {"type": "manual", "data": {"name": "a", "bad": "xyz"}}))
    assert result.status == ExecutionStatus.FAILED
    assert result.node_results["shape"].error.code == ErrorCode.EXPRESSION_ERROR


def test_split_switch_wait_and_merge_pipeline(monkeypatch):
    sleeps = []

    async def fake_sleep(seconds):
        sleeps.append(seconds)

    monkeypatch.setattr("app.nodes.builtin.asyncio.sleep", fake_sleep)

    workflow = {
        "schema_version": 1,
        "name": "Batch Pipeline",
        "nodes": [
            {
                "id": "start",
                "type": "manual_trigger",
                "name": "Start",
                "params": {
                    "sample_data": {
                        "batch": "b1",
                        "orders": [
                            {"id": "1", "tier": "vip"},
                            {"id": "2", "tier": "std"},
                            {"id": "3", "tier": "other"},
                        ],
                    }
                },
            },
            {"id": "split", "type": "split_out", "name": "Split", "params": {"field": "orders", "include_parent": True}},
            {
                "id": "sw",
                "type": "switch",
                "name": "Switch",
                "params": {
                    "rules": [
                        {"left": "{{ item.tier }}", "operator": "equals", "right": "vip"},
                        {"left": "{{ item.tier }}", "operator": "equals", "right": "std"},
                    ]
                },
            },
            {"id": "wait_vip", "type": "wait", "name": "Wait", "params": {"seconds": 0.25}},
            {"id": "tag_unused", "type": "data_processing", "name": "Unused", "params": {"fields": {"x": 1}}},
            {"id": "merge", "type": "merge", "name": "Merge", "params": {"mode": "append"}},
        ],
        "edges": [
            {"id": "e1", "source": "start", "target": "split"},
            {"id": "e2", "source": "split", "target": "sw"},
            {"id": "e3", "source": "sw", "source_handle": "case_0", "target": "wait_vip"},
            {"id": "e4", "source": "sw", "source_handle": "case_2", "target": "tag_unused"},
            {"id": "e5", "source": "wait_vip", "target": "merge"},
            {"id": "e6", "source": "sw", "source_handle": "case_1", "target": "merge"},
            {"id": "e7", "source": "sw", "source_handle": "default", "target": "merge"},
        ],
    }

    result = asyncio.run(WorkflowEngine().run(workflow))
    assert result.status == ExecutionStatus.SUCCESS
    assert sleeps == [0.25]
    assert result.node_statuses["tag_unused"] == NodeRunStatus.SKIPPED
    merged = [item.data for item in result.outputs["merge"]["main"].items]
    assert {item["id"] for item in merged} == {"1", "2", "3"}
    assert all(item["batch"] == "b1" for item in merged)


def test_merge_combine_by_key_and_dedupe():
    workflow = {
        "schema_version": 1,
        "name": "Merge Modes",
        "nodes": [
            {
                "id": "start",
                "type": "manual_trigger",
                "name": "Start",
                "params": {
                    "sample_data": {
                        "rows": [
                            {"id": "1", "name": "Ava"},
                            {"id": "1", "tier": "gold"},
                            {"id": "2", "name": "Bob"},
                        ]
                    }
                },
            },
            {"id": "split", "type": "split_out", "name": "Split", "params": {"field": "rows"}},
            {"id": "combined", "type": "merge", "name": "Combine", "params": {"mode": "combine_by_key", "key": "id"}},
            {"id": "deduped", "type": "merge", "name": "Dedupe", "params": {"mode": "dedupe", "key": "id"}},
        ],
        "edges": [
            {"id": "e1", "source": "start", "target": "split"},
            {"id": "e2", "source": "split", "target": "combined"},
            {"id": "e3", "source": "split", "target": "deduped"},
        ],
    }
    result = asyncio.run(WorkflowEngine().run(workflow))
    assert result.status == ExecutionStatus.SUCCESS
    assert [i.data for i in result.outputs["combined"]["main"].items] == [
        {"id": "1", "name": "Ava", "tier": "gold"},
        {"id": "2", "name": "Bob"},
    ]
    assert [i.data for i in result.outputs["deduped"]["main"].items] == [
        {"id": "1", "name": "Ava"},
        {"id": "2", "name": "Bob"},
    ]


@pytest.mark.parametrize(
    ("cred_data", "expected_header", "expected_query"),
    [
        ({"token": "secret-tok"}, ("authorization", "Bearer secret-tok"), None),
        ({"username": "u1", "password": "p1"}, ("authorization", f"Basic {base64.b64encode(b'u1:p1').decode()}"), None),
        ({"key": "X-API-Key", "value": "k-123", "location": "header"}, ("x-api-key", "k-123"), None),
        ({"key": "api_key", "value": "q-123", "location": "query"}, None, ("api_key", "q-123")),
        ({"headers": {"X-Custom": "abc"}}, ("x-custom", "abc"), None),
    ],
)
def test_http_request_applies_saved_http_credentials(monkeypatch, cred_data, expected_header, expected_query):
    captured = {}
    original_client = httpx.AsyncClient

    def handler(request: httpx.Request) -> httpx.Response:
        captured["headers"] = dict(request.headers)
        captured["params"] = dict(request.url.params)
        return httpx.Response(200, json={"ok": True})

    monkeypatch.setattr(
        "app.nodes.builtin.httpx.AsyncClient",
        lambda **kwargs: original_client(transport=httpx.MockTransport(handler), **kwargs),
    )

    class Store:
        async def get(self, credential_id: str):
            assert credential_id == "cred-1"
            return cred_data

    workflow = {
        "schema_version": 1,
        "name": "HTTP Auth",
        "nodes": [
            {"id": "start", "type": "manual_trigger", "name": "Start"},
            {"id": "req", "type": "http_request", "name": "Req", "params": {"url": "https://api.example.com/v1", "credential_id": "cred-1"}},
        ],
        "edges": [{"id": "e1", "source": "start", "target": "req"}],
    }
    result = asyncio.run(WorkflowEngine().run(workflow, credentials=Store()))
    assert result.status == ExecutionStatus.SUCCESS
    assert captured["headers"]["host"] == "api.example.com"
    if expected_header:
        assert captured["headers"][expected_header[0]] == expected_header[1]
    if expected_query:
        assert captured["params"][expected_query[0]] == expected_query[1]


def test_api_creates_http_credentials_and_validates_http_node_references():
    user = User(id=uuid4(), github_id=1, login="alice")
    valid_cred = uuid4()

    class FakeDB:
        def __init__(self):
            self.added = None

        def add(self, record):
            self.added = record

        def commit(self):
            pass

        def refresh(self, record):
            now = datetime.now(timezone.utc)
            if getattr(record, "id", None) is None:
                record.id = uuid4()
            if getattr(record, "version", None) is None:
                record.version = 1
            if getattr(record, "is_active", None) is None:
                record.is_active = True
            if getattr(record, "created_at", None) is None:
                record.created_at = now
            if getattr(record, "updated_at", None) is None:
                record.updated_at = now

        def scalars(self, _query):
            return type("R", (), {"all": lambda self: [valid_cred]})()

    db = FakeDB()
    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_db] = lambda: (yield db)
    try:
        ok_bearer = TestClient(app).post(
            "/api/credentials",
            json={"name": "GitHub PAT", "type": "http_bearer", "data": {"token": "ghp_123"}},
        )
        bad_key = TestClient(app).post(
            "/api/credentials",
            json={"name": "Bad Key", "type": "http_api_key", "data": {"key": "X-Key", "value": ""}},
        )
        missing_ref = TestClient(app).post(
            "/api/workflows",
            json={
                "schema_version": 1,
                "name": "HTTP Ref",
                "nodes": [
                    {"id": "t", "type": "manual_trigger", "name": "T"},
                    {"id": "r", "type": "http_request", "name": "R", "params": {"url": "https://x.io", "credential_id": str(uuid4())}},
                ],
                "edges": [{"id": "e1", "source": "t", "target": "r"}],
            },
        )
        valid_ref = TestClient(app).post(
            "/api/workflows",
            json={
                "schema_version": 1,
                "name": "HTTP Ref OK",
                "nodes": [
                    {"id": "t", "type": "manual_trigger", "name": "T"},
                    {"id": "r", "type": "http_request", "name": "R", "params": {"url": "https://x.io", "credential_id": str(valid_cred)}},
                ],
                "edges": [{"id": "e1", "source": "t", "target": "r"}],
            },
        )
    finally:
        app.dependency_overrides.pop(get_current_user, None)
        app.dependency_overrides.pop(get_db, None)

    assert ok_bearer.status_code == 201
    assert ok_bearer.json()["type"] == "http_bearer"
    assert bad_key.status_code == 422
    assert missing_ref.status_code == 422
    assert missing_ref.json()["error"]["issues"][0]["code"] == "MISSING_CREDENTIAL"
    assert valid_ref.status_code == 201

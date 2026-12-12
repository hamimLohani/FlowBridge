import asyncio
import ipaddress
import json
from pathlib import Path

import httpx
import pytest

from app.contracts import (
    ErrorCode,
    ExecutionStatus,
    NodeRunStatus,
    TriggerType,
    WorkflowValidationError,
)
from app.engine import WorkflowEngine


def graph(nodes, edges):
    return {"schema_version": 1, "name": "Engine test", "nodes": nodes, "edges": edges}


def node(node_id, node_type, params=None, **extra):
    return {
        "id": node_id,
        "type": node_type,
        "name": node_id,
        "params": params or {},
        **extra,
    }


def edge(edge_id, source, target, source_handle="main"):
    return {
        "id": edge_id,
        "source": source,
        "source_handle": source_handle,
        "target": target,
        "target_handle": "main",
    }


def run(workflow, trigger_payload=None):
    return asyncio.run(WorkflowEngine().run(workflow, trigger_payload))


@pytest.fixture(autouse=True)
def public_test_dns(monkeypatch):
    async def resolve(_host, _port):
        return [ipaddress.ip_address("93.184.216.34")]

    monkeypatch.setattr("app.nodes.builtin._resolve_host_addresses", resolve)


def test_runs_nodes_in_topological_order_and_passes_outputs():
    workflow = graph(
        [
            node("finish", "data_processing", {"fields": {"total": "{{ item.amount }}"}}),
            node("shape", "data_processing", {"fields": {"amount": 42}}),
            node("start", "manual_trigger", {"sample_data": {"source": "test"}}),
        ],
        [edge("e1", "shape", "finish"), edge("e2", "start", "shape")],
    )

    result = run(workflow)

    assert result.status == ExecutionStatus.SUCCESS
    assert result.node_statuses == {
        "start": NodeRunStatus.SUCCESS,
        "shape": NodeRunStatus.SUCCESS,
        "finish": NodeRunStatus.SUCCESS,
    }
    assert result.outputs["start"]["main"].first() == {"source": "test"}
    assert result.outputs["finish"]["main"].first() == {"source": "test", "amount": 42, "total": 42}


def test_rejects_cycles_before_executing_nodes():
    workflow = graph(
        [
            node("start", "manual_trigger"),
            node("a", "data_processing"),
            node("b", "data_processing"),
        ],
        [edge("e1", "start", "a"), edge("e2", "a", "b"), edge("e3", "b", "a")],
    )

    with pytest.raises(WorkflowValidationError, match="CYCLE"):
        run(workflow)


@pytest.mark.parametrize(
    ("amount", "active", "skipped"),
    [(1200, "large", "small"), (100, "small", "large")],
)
def test_condition_runs_only_the_active_branch(amount, active, skipped):
    workflow = graph(
        [
            node("start", "manual_trigger"),
            node("check", "condition", {"left": "{{ item.amount }}", "operator": "gt", "right": 1000}),
            node("large", "data_processing", {"fields": {"route": "large"}}),
            node("small", "data_processing", {"fields": {"route": "small"}}),
            node("after_small", "data_processing", {"fields": {"done": True}}),
        ],
        [
            edge("e1", "start", "check"),
            edge("e2", "check", "large", "true"),
            edge("e3", "check", "small", "false"),
            edge("e4", "small", "after_small"),
        ],
    )

    result = run(workflow, {"type": "manual", "data": {"amount": amount}})

    assert result.status == ExecutionStatus.SUCCESS
    assert result.node_statuses[active] == NodeRunStatus.SUCCESS
    assert result.node_statuses[skipped] == NodeRunStatus.SKIPPED
    assert result.node_statuses["check"] == NodeRunStatus.SUCCESS
    if skipped == "small":
        assert result.node_statuses["after_small"] == NodeRunStatus.SKIPPED


def test_condition_routes_each_merged_input_item_independently():
    workflow = graph(
        [
            node("start", "manual_trigger"),
            node("low_source", "data_processing", {"fields": {"amount": 5}}),
            node("high_source", "data_processing", {"fields": {"amount": 20}}),
            node("check", "condition", {"left": "{{ item.amount }}", "operator": "gt", "right": 10}),
            node("high", "data_processing", {"fields": {"route": "high"}}),
            node("low", "data_processing", {"fields": {"route": "low"}}),
        ],
        [
            edge("e1", "start", "low_source"),
            edge("e2", "start", "high_source"),
            edge("e3", "low_source", "check"),
            edge("e4", "high_source", "check"),
            edge("e5", "check", "high", "true"),
            edge("e6", "check", "low", "false"),
        ],
    )

    result = run(workflow)

    assert [item.data for item in result.outputs["high"]["main"].items] == [
        {"amount": 20, "route": "high"}
    ]
    assert [item.data for item in result.outputs["low"]["main"].items] == [
        {"amount": 5, "route": "low"}
    ]


def test_data_processing_supports_pick_rename_and_parse_json():
    workflow = graph(
        [
            node("start", "manual_trigger"),
            node("pick", "data_processing", {"operation": "pick", "keys": ["payload"]}),
            node("rename", "data_processing", {"operation": "rename", "fields": {"payload": "parsed"}}),
            node("parse", "data_processing", {"operation": "parse_json", "source_key": "parsed"}),
        ],
        [
            edge("e1", "start", "pick"),
            edge("e2", "pick", "rename"),
            edge("e3", "rename", "parse"),
        ],
    )

    result = run(
        workflow,
        {"type": "manual", "data": {"payload": '{"count": 3}', "drop": "ignored", "other": 1}},
    )

    assert result.outputs["parse"]["main"].first() == {"parsed": {"count": 3}}


def test_expression_preserves_types_and_resolves_lists():
    workflow = graph(
        [
            node("start", "manual_trigger"),
            node("shape", "data_processing", {"fields": {"second": "{{ item.values[1] }}", "id": "{{ execution.id }}"}}),
        ],
        [edge("e1", "start", "shape")],
    )

    result = asyncio.run(
        WorkflowEngine().run(
            workflow,
            {"type": "manual", "data": {"values": [1, 7]}},
            execution_id="run-123",
        )
    )

    assert result.outputs["shape"]["main"].first() == {
        "values": [1, 7],
        "second": 7,
        "id": "run-123",
    }


def test_expression_can_read_a_finished_node_main_output():
    workflow = graph(
        [
            node("start", "manual_trigger"),
            node("shape", "data_processing", {"fields": {"amount": 7}}),
            node("copy", "data_processing", {"fields": {"previous": "{{ nodes.shape.items[0].data.amount }}"}}),
        ],
        [edge("e1", "start", "shape"), edge("e2", "shape", "copy")],
    )

    result = run(workflow)

    assert result.outputs["copy"]["main"].first()["previous"] == 7


def test_http_request_returns_status_headers_and_json_body(monkeypatch):
    original_client = httpx.AsyncClient

    def client_factory(**kwargs):
        return original_client(
            transport=httpx.MockTransport(
                lambda request: (
                    httpx.Response(200, json={"ok": True}, headers={"x-test": "yes"})
                    if request.url.host == "93.184.216.34"
                    else httpx.Response(500, text="request was not pinned")
                )
            ),
            **kwargs,
        )

    monkeypatch.setattr("app.nodes.builtin.httpx.AsyncClient", client_factory)
    workflow = graph(
        [
            node("start", "manual_trigger"),
            node("request", "http_request", {"url": "https://service.test/"}),
        ],
        [edge("e1", "start", "request")],
    )

    result = run(workflow)

    response = result.outputs["request"]["main"].first()
    assert response["status"] == 200
    assert response["body"] == {"ok": True}
    assert response["headers"]["x-test"] == "yes"


@pytest.mark.parametrize("url", ["http://127.0.0.1/", "http://169.254.169.254/latest/meta-data/", "http://[::1]/"])
def test_http_request_blocks_private_literal_addresses(url):
    workflow = graph(
        [node("start", "manual_trigger"), node("request", "http_request", {"url": url})],
        [edge("e1", "start", "request")],
    )

    result = run(workflow)

    assert result.status == ExecutionStatus.FAILED
    assert result.node_results["request"].error.code == ErrorCode.HTTP_ERROR
    assert "public IP" in result.node_results["request"].error.message


def test_http_request_blocks_hostname_with_any_private_dns_answer(monkeypatch):
    async def mixed_answers(_host, _port):
        return [ipaddress.ip_address("93.184.216.34"), ipaddress.ip_address("10.0.0.7")]

    monkeypatch.setattr("app.nodes.builtin._resolve_host_addresses", mixed_answers)
    workflow = graph(
        [node("start", "manual_trigger"), node("request", "http_request", {"url": "https://service.test/"})],
        [edge("e1", "start", "request")],
    )

    result = run(workflow)

    assert result.status == ExecutionStatus.FAILED
    assert result.node_results["request"].error.code == ErrorCode.HTTP_ERROR


def test_http_request_does_not_follow_redirects(monkeypatch):
    original_client = httpx.AsyncClient
    calls = []

    def client_factory(**kwargs):
        def handler(request):
            calls.append(request)
            return httpx.Response(302, headers={"location": "http://127.0.0.1/private"})

        return original_client(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr("app.nodes.builtin.httpx.AsyncClient", client_factory)
    workflow = graph(
        [node("start", "manual_trigger"), node("request", "http_request", {"url": "https://service.test/"})],
        [edge("e1", "start", "request")],
    )

    result = run(workflow)

    assert result.status == ExecutionStatus.SUCCESS
    assert result.outputs["request"]["main"].first()["status"] == 302
    assert len(calls) == 1


def test_http_request_retries_retryable_server_errors(monkeypatch):
    original_client = httpx.AsyncClient
    calls = 0

    def handler(_request):
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(503, json={"error": "temporary"})
        return httpx.Response(200, json={"ok": True})

    def client_factory(**kwargs):
        return original_client(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr("app.nodes.builtin.httpx.AsyncClient", client_factory)
    workflow = graph(
        [
            node("start", "manual_trigger"),
            node(
                "request",
                "http_request",
                {"url": "https://service.test/"},
                retry={"max_attempts": 2, "backoff_seconds": 0, "backoff_multiplier": 1},
            ),
        ],
        [edge("e1", "start", "request")],
    )

    result = run(workflow)

    assert result.status == ExecutionStatus.SUCCESS
    assert result.attempts["request"] == 2
    assert [attempt.status for attempt in result.attempt_results["request"]] == [
        "failed",
        "success",
    ]
    assert calls == 2
    assert result.outputs["request"]["main"].first()["body"] == {"ok": True}


def test_http_failure_stops_execution_and_marks_later_nodes_skipped(monkeypatch):
    original_client = httpx.AsyncClient

    def client_factory(**kwargs):
        return original_client(
            transport=httpx.MockTransport(lambda _request: httpx.Response(400, text="bad request")),
            **kwargs,
        )

    monkeypatch.setattr("app.nodes.builtin.httpx.AsyncClient", client_factory)
    workflow = graph(
        [
            node("start", "manual_trigger"),
            node("request", "http_request", {"url": "https://service.test/"}),
            node("after", "data_processing"),
        ],
        [edge("e1", "start", "request"), edge("e2", "request", "after")],
    )

    result = run(workflow)

    assert result.status == ExecutionStatus.FAILED
    assert result.node_results["request"].error.code == ErrorCode.HTTP_ERROR
    assert result.node_statuses["after"] == NodeRunStatus.SKIPPED


def test_continue_policy_keeps_other_branches_running(monkeypatch):
    original_client = httpx.AsyncClient

    def client_factory(**kwargs):
        return original_client(
            transport=httpx.MockTransport(lambda _request: httpx.Response(400, text="bad request")),
            **kwargs,
        )

    monkeypatch.setattr("app.nodes.builtin.httpx.AsyncClient", client_factory)
    workflow = graph(
        [
            node("start", "manual_trigger"),
            node(
                "request",
                "http_request",
                {"url": "https://service.test/"},
                on_error="continue",
            ),
            node("after", "data_processing"),
            node("parallel", "data_processing", {"fields": {"continued": True}}),
        ],
        [
            edge("e1", "start", "request"),
            edge("e2", "request", "after"),
            edge("e3", "start", "parallel"),
        ],
    )

    result = run(workflow)

    assert result.status == ExecutionStatus.SUCCESS
    assert result.node_statuses["request"] == NodeRunStatus.FAILED
    assert result.node_statuses["after"] == NodeRunStatus.SKIPPED
    assert result.outputs["parallel"]["main"].first()["continued"] is True


def test_webhook_trigger_accepts_contract_payload():
    workflow = graph(
        [node("hook", "webhook"), node("shape", "data_processing", {"fields": {"seen": True}})],
        [edge("e1", "hook", "shape")],
    )

    result = run(
        workflow,
        {
            "type": TriggerType.WEBHOOK.value,
            "data": {"method": "POST", "body": {"value": 2}},
        },
    )

    assert result.outputs["shape"]["main"].first() == {
        "method": "POST",
        "body": {"value": 2},
        "seen": True,
    }


def test_self_hosted_demo_workflow_routes_high_value_order():
    demo_path = Path(__file__).resolve().parents[2] / "contracts" / "examples" / "04-order-triage-demo.json"
    result = run(json.loads(demo_path.read_text()))

    assert result.outputs["high_value"]["main"].first()["priority"] == "review"
    assert result.node_statuses["standard_value"] == NodeRunStatus.SKIPPED


def test_retry_backoff_uses_injectable_sleep_with_expected_delays(monkeypatch):
    original_client = httpx.AsyncClient
    sleeps = []

    async def fake_sleep(seconds):
        sleeps.append(seconds)

    def client_factory(**kwargs):
        return original_client(
            transport=httpx.MockTransport(lambda _request: httpx.Response(503, text="down")),
            **kwargs,
        )

    monkeypatch.setattr("app.nodes.builtin.httpx.AsyncClient", client_factory)
    workflow = graph(
        [
            node("start", "manual_trigger"),
            node(
                "request",
                "http_request",
                {"url": "https://service.test/"},
                retry={"max_attempts": 3, "backoff_seconds": 2.0, "backoff_multiplier": 2.0},
            ),
        ],
        [edge("e1", "start", "request")],
    )

    result = asyncio.run(WorkflowEngine(sleep=fake_sleep).run(workflow))

    assert result.status == ExecutionStatus.FAILED
    assert result.attempts["request"] == 3
    assert sleeps == [2.0, 4.0]


def test_node_timeout_marks_timeout_error_and_stops_on_exhaustion(monkeypatch):
    original_wait_for = asyncio.wait_for

    async def fake_wait_for(coro, timeout):
        if timeout == 5:
            coro.close()
            raise asyncio.TimeoutError
        return await original_wait_for(coro, timeout=timeout)

    monkeypatch.setattr("app.engine.runner.asyncio.wait_for", fake_wait_for)
    workflow = graph(
        [
            node("start", "manual_trigger"),
            node("shape", "data_processing", {"fields": {"ok": True}}, timeout_seconds=5),
        ],
        [edge("e1", "start", "shape")],
    )

    result = run(workflow)

    assert result.status == ExecutionStatus.FAILED
    assert result.node_results["shape"].error.code == ErrorCode.TIMEOUT
    assert "5s timeout" in result.node_results["shape"].error.message


def test_engine_truncates_oversized_node_outputs():
    workflow = graph(
        [
            node("start", "manual_trigger"),
            node("shape", "data_processing", {"fields": {"blob": "a" * 5000}}),
        ],
        [edge("e1", "start", "shape")],
    )

    result = asyncio.run(WorkflowEngine(max_output_bytes=512).run(workflow))

    assert result.status == ExecutionStatus.SUCCESS
    envelope = result.outputs["shape"]["main"]
    assert envelope.meta.get("truncated") is True
    assert envelope.meta["original_bytes"] > 512
    assert len(json.dumps(envelope.model_dump(mode="json"), separators=(",", ":")).encode("utf-8")) <= 512


def test_http_request_rejects_responses_exceeding_size_limit(monkeypatch):
    original_client = httpx.AsyncClient

    def client_factory(**kwargs):
        return original_client(
            transport=httpx.MockTransport(lambda _request: httpx.Response(200, text="x" * 4096)),
            **kwargs,
        )

    monkeypatch.setenv("FLOWBRIDGE_HTTP_MAX_RESPONSE_BYTES", "1024")
    monkeypatch.setattr("app.nodes.builtin.httpx.AsyncClient", client_factory)
    workflow = graph(
        [node("start", "manual_trigger"), node("request", "http_request", {"url": "https://service.test/"})],
        [edge("e1", "start", "request")],
    )

    result = run(workflow)

    assert result.status == ExecutionStatus.FAILED
    assert result.node_results["request"].error.code == ErrorCode.HTTP_ERROR
    assert "exceeds 1024 byte limit" in result.node_results["request"].error.message


def test_http_request_allows_private_urls_when_operator_override_enabled(monkeypatch):
    original_client = httpx.AsyncClient

    def client_factory(**kwargs):
        return original_client(
            transport=httpx.MockTransport(
                lambda request: (
                    httpx.Response(200, json={"local": True})
                    if request.url.host == "127.0.0.1"
                    else httpx.Response(500)
                )
            ),
            **kwargs,
        )

    monkeypatch.setenv("FLOWBRIDGE_ALLOW_PRIVATE_URLS", "true")
    monkeypatch.setattr("app.nodes.builtin.httpx.AsyncClient", client_factory)
    workflow = graph(
        [node("start", "manual_trigger"), node("request", "http_request", {"url": "http://127.0.0.1:8080/health"})],
        [edge("e1", "start", "request")],
    )

    result = run(workflow)

    assert result.status == ExecutionStatus.SUCCESS
    assert result.outputs["request"]["main"].first()["body"] == {"local": True}


@pytest.mark.parametrize(
    "expr",
    [
        "{{ item.name",
        "item.name }}",
        "{{ item.123 }}",
        "{{ __import__('os') }}",
        "{{ secrets.api_key }}",
    ],
)
def test_expression_rejects_malformed_or_disallowed_paths(expr):
    workflow = graph(
        [node("start", "manual_trigger"), node("shape", "data_processing", {"fields": {"bad": expr}})],
        [edge("e1", "start", "shape")],
    )

    result = run(workflow, {"type": "manual", "data": {"name": "Ava"}})

    assert result.status == ExecutionStatus.FAILED
    assert result.node_results["shape"].error.code == ErrorCode.EXPRESSION_ERROR


def test_expression_returns_none_or_empty_string_for_missing_nested_paths():
    workflow = graph(
        [
            node("start", "manual_trigger"),
            node(
                "shape",
                "data_processing",
                {
                    "fields": {
                        "missing_key": "{{ item.user.email }}",
                        "missing_index": "{{ item.items[9] }}",
                        "greeting": "Hi {{ item.user.name }}!",
                    }
                },
            ),
        ],
        [edge("e1", "start", "shape")],
    )

    result = run(workflow, {"type": "manual", "data": {"items": ["a"]}})

    assert result.status == ExecutionStatus.SUCCESS
    output = result.outputs["shape"]["main"].first()
    assert output["missing_key"] is None
    assert output["missing_index"] is None
    assert output["greeting"] == "Hi !"


def test_schedule_trigger_builds_default_payload_and_runs():
    workflow = graph(
        [
            node("sched", "schedule", {"cron": "0 9 * * *", "timezone": "UTC", "sample_data": {"env": "prod"}}),
            node("shape", "data_processing", {"fields": {"env": "{{ item.env }}", "cron": "{{ item.cron }}"}}),
        ],
        [edge("e1", "sched", "shape")],
    )

    result = run(workflow)

    assert result.status == ExecutionStatus.SUCCESS
    out = result.outputs["shape"]["main"].first()
    assert out["env"] == "prod"
    assert out["cron"] == "0 9 * * *"
    assert "scheduled_at" in out


def test_webhook_response_modes_extract_custom_and_last_node_responses():
    sync_node_wf = graph(
        [
            node("hook", "webhook", {"http_method": "POST", "response_mode": "response_node"}),
            node("shape", "data_processing", {"fields": {"id": "{{ item.body.id }}", "ok": True}}),
            node("reply", "respond_to_webhook", {"status_code": 201, "headers": {"X-Test": "1"}, "body": {"created": "{{ item.id }}"}}),
        ],
        [edge("e1", "hook", "shape"), edge("e2", "shape", "reply")],
    )
    payload = {"type": "webhook", "data": {"method": "POST", "headers": {}, "query": {}, "body": {"id": "ord_9"}}}
    res1 = run(sync_node_wf, payload)
    assert res1.status == ExecutionStatus.SUCCESS
    assert res1.webhook_response == {"status_code": 201, "headers": {"X-Test": "1"}, "body": {"created": "ord_9"}}

    last_node_wf = graph(
        [
            node("hook", "webhook", {"http_method": "POST", "response_mode": "last_node"}),
            node("shape", "data_processing", {"operation": "set", "fields": {"echo": "{{ item.body.id }}"}}),
            node("pick", "data_processing", {"operation": "pick", "keys": ["echo"]}),
        ],
        [edge("e1", "hook", "shape"), edge("e2", "shape", "pick")],
    )
    res2 = run(last_node_wf, payload)
    assert res2.status == ExecutionStatus.SUCCESS
    assert res2.webhook_response == {"status_code": 200, "headers": {}, "body": {"echo": "ord_9"}}


def test_engine_stops_and_skips_remaining_nodes_when_cancelled():
    workflow = graph(
        [
            node("start", "manual_trigger"),
            node("step1", "data_processing", {"fields": {"a": 1}}),
            node("step2", "data_processing", {"fields": {"b": 2}}),
        ],
        [edge("e1", "start", "step1"), edge("e2", "step1", "step2")],
    )
    checks = 0

    def cancel_after_step1() -> bool:
        nonlocal checks
        checks += 1
        return checks > 2

    result = asyncio.run(WorkflowEngine().run(workflow, should_cancel=cancel_after_step1))

    assert result.status == ExecutionStatus.CANCELLED
    assert result.node_statuses["start"] == NodeRunStatus.SUCCESS
    assert result.node_statuses["step1"] == NodeRunStatus.SUCCESS
    assert result.node_statuses["step2"] == NodeRunStatus.SKIPPED

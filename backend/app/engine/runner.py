"""In-memory async workflow execution. Persistence is owned by later API/worker steps."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Mapping

from pydantic import ValidationError

from app.contracts import (
    NODE_TYPE_SPECS,
    Edge,
    Envelope,
    ErrorCode,
    ExecutionStatus,
    Item,
    Node,
    NodeResult,
    NodeRunStatus,
    NodeType,
    TriggerPayload,
    TriggerType,
    Workflow,
    parse_workflow,
    topological_order,
)
from app.engine.expressions import render_value
from app.nodes.base import (
    BaseNode,
    CredentialStore,
    NodeContext,
    NodeFailure,
    get_node_class,
)

_PER_ITEM_NODE_TYPES = {NodeType.CONDITION, NodeType.SWITCH, NodeType.DATA_PROCESSING}
DEFAULT_MAX_OUTPUT_BYTES = 262_144  # 256 KiB
_logger = logging.getLogger("flowbridge.engine")


@dataclass
class WorkflowRunResult:
    status: ExecutionStatus
    outputs: dict[str, dict[str, Envelope]] = field(default_factory=dict)
    node_inputs: dict[str, Envelope] = field(default_factory=dict)
    node_statuses: dict[str, NodeRunStatus] = field(default_factory=dict)
    node_results: dict[str, NodeResult] = field(default_factory=dict)
    attempts: dict[str, int] = field(default_factory=dict)
    attempt_results: dict[str, list[NodeResult]] = field(default_factory=dict)
    node_durations: dict[str, int] = field(default_factory=dict)
    webhook_response: dict[str, Any] | None = None


class _UnavailableCredentials:
    async def get(self, credential_id: str) -> dict[str, Any]:
        raise NodeFailure(
            ErrorCode.CREDENTIAL_ERROR,
            f"credential '{credential_id}' is unavailable in the in-memory engine",
        )


class WorkflowEngine:
    """Validate a workflow and run its nodes in deterministic topological order."""

    def __init__(
        self,
        *,
        sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
        max_output_bytes: int | None = None,
    ) -> None:
        self._sleep = sleep
        if max_output_bytes is not None:
            self._max_output_bytes = max(256, max_output_bytes)
        else:
            raw = os.getenv("FLOWBRIDGE_MAX_OUTPUT_BYTES")
            try:
                self._max_output_bytes = max(256, int(raw)) if raw is not None else DEFAULT_MAX_OUTPUT_BYTES
            except ValueError:
                self._max_output_bytes = DEFAULT_MAX_OUTPUT_BYTES

    async def run(
        self,
        workflow: Workflow | dict[str, Any],
        trigger_payload: TriggerPayload | dict[str, Any] | None = None,
        *,
        execution_id: str | None = None,
        workflow_id: str = "local",
        user_id: str = "local",
        credentials: CredentialStore | None = None,
        should_cancel: Callable[[], bool] | None = None,
        stop_after_node_id: str | None = None,
        initial_outputs: Mapping[str, Mapping[str, Envelope]] | None = None,
        use_pinned_data: bool = False,
        subworkflow_depth: int = 0,
    ) -> WorkflowRunResult:
        parsed = _parse_input(workflow)
        trigger_node = next(
            node for node in parsed.nodes if NODE_TYPE_SPECS[node.type].is_trigger
        )
        payload = _make_trigger_payload(trigger_node, trigger_payload)
        run_id = execution_id or str(uuid.uuid4())
        credential_store = credentials if credentials is not None else _UnavailableCredentials()
        node_by_id = {node.id: node for node in parsed.nodes}
        order = topological_order(parsed)
        target_subgraph: set[str] | None = None
        if stop_after_node_id is not None:
            if stop_after_node_id not in node_by_id:
                raise ValueError(f"unknown target node '{stop_after_node_id}'")
            target_subgraph = _ancestor_subgraph(parsed.edges, stop_after_node_id)

        result = WorkflowRunResult(status=ExecutionStatus.SUCCESS)

        for node_id in order:
            if should_cancel is not None and should_cancel():
                result.status = ExecutionStatus.CANCELLED
                for remaining_id in order:
                    if remaining_id not in result.node_statuses:
                        result.node_statuses[remaining_id] = NodeRunStatus.SKIPPED
                break

            if target_subgraph is not None and node_id not in target_subgraph:
                result.node_statuses[node_id] = NodeRunStatus.SKIPPED
                continue

            node = node_by_id[node_id]
            incoming = _input_for_node(node, parsed.edges, result.outputs, payload)
            result.node_inputs[node_id] = incoming
            if not NODE_TYPE_SPECS[node.type].is_trigger and not incoming.items:
                result.node_statuses[node_id] = NodeRunStatus.SKIPPED
                continue

            if (
                initial_outputs is not None
                and node_id != stop_after_node_id
                and node_id in initial_outputs
            ):
                cached_handles = {
                    handle: env
                    for handle, env in initial_outputs[node_id].items()
                    if handle in NODE_TYPE_SPECS[node.type].outputs
                }
                if cached_handles:
                    cached_res = NodeResult.ok(**cached_handles)
                    result.outputs[node_id] = cached_handles
                    result.node_results[node_id] = cached_res
                    result.attempt_results[node_id] = [cached_res]
                    result.attempts[node_id] = 1
                    result.node_statuses[node_id] = NodeRunStatus.SUCCESS
                    result.node_durations[node_id] = 0
                    continue

            if use_pinned_data and node.pinned_data is not None:
                default_handle = NODE_TYPE_SPECS[node.type].outputs[0]
                pinned_env = Envelope.of(*(dict(item) for item in node.pinned_data), node_id=node.id)
                pinned_outputs = _truncate_outputs({default_handle: pinned_env}, self._max_output_bytes)
                pinned_res = NodeResult.ok(**pinned_outputs)
                result.outputs[node_id] = pinned_outputs
                result.node_results[node_id] = pinned_res
                result.attempt_results[node_id] = [pinned_res]
                result.attempts[node_id] = 1
                result.node_statuses[node_id] = NodeRunStatus.SUCCESS
                result.node_durations[node_id] = 0
                continue

            started = time.monotonic()
            try:
                node_result, attempts, attempt_results = await self._execute_node(
                    node,
                    incoming,
                    payload,
                    result.outputs,
                    run_id,
                    workflow_id,
                    user_id,
                    credential_store,
                    should_cancel=should_cancel,
                    subworkflow_depth=subworkflow_depth,
                )
            except NodeFailure as failure:
                node_result, attempts = failure.to_result(), 1
                attempt_results = [node_result]
            result.node_durations[node_id] = max(0, int((time.monotonic() - started) * 1000))

            result.attempts[node_id] = attempts
            result.attempt_results[node_id] = attempt_results
            if node_result.status == "success":
                bounded_outputs = _truncate_outputs(node_result.outputs, self._max_output_bytes)
                if bounded_outputs is not node_result.outputs:
                    node_result = NodeResult.ok(**bounded_outputs)
                    attempt_results[-1] = node_result
                result.node_results[node_id] = node_result
                result.node_statuses[node_id] = NodeRunStatus.SUCCESS
                result.outputs[node_id] = node_result.outputs
                continue
            result.node_results[node_id] = node_result

            result.node_statuses[node_id] = NodeRunStatus.FAILED
            if node.on_error == "stop":
                result.status = (
                    ExecutionStatus.CANCELLED
                    if should_cancel is not None and should_cancel()
                    else ExecutionStatus.FAILED
                )
                for remaining_id in order:
                    if remaining_id not in result.node_statuses:
                        result.node_statuses[remaining_id] = NodeRunStatus.SKIPPED
                break

        if result.status == ExecutionStatus.SUCCESS and trigger_node.type == NodeType.WEBHOOK:
            result.webhook_response = _extract_webhook_response(trigger_node, order, node_by_id, result)

        return result

    async def _execute_node(
        self,
        node: Node,
        incoming: Envelope,
        trigger: TriggerPayload,
        node_outputs: Mapping[str, Mapping[str, Envelope]],
        execution_id: str,
        workflow_id: str,
        user_id: str,
        credentials: CredentialStore,
        *,
        should_cancel: Callable[[], bool] | None = None,
        subworkflow_depth: int = 0,
    ) -> tuple[NodeResult, int, list[NodeResult]]:
        try:
            node_class = get_node_class(node.type)
        except LookupError as exc:
            failure = NodeResult.fail(ErrorCode.NODE_ERROR, str(exc))
            return failure, 1, [failure]
        instance: BaseNode = node_class()
        if node.type in _PER_ITEM_NODE_TYPES:
            return await self._execute_per_item(
                instance,
                node,
                incoming,
                trigger,
                node_outputs,
                execution_id,
                workflow_id,
                user_id,
                credentials,
                should_cancel=should_cancel,
                subworkflow_depth=subworkflow_depth,
            )

        scope = _expression_scope(incoming, trigger, node_outputs, execution_id)
        try:
            if node.type == NodeType.CODE:
                rendered = {
                    key: (val if key == "code" else render_value(val, scope))
                    for key, val in node.params.items()
                }
            else:
                rendered = render_value(node.params, scope)
            params = NODE_TYPE_SPECS[node.type].params_model.model_validate(rendered)
        except NodeFailure as failure:
            node_result = failure.to_result()
            return node_result, 1, [node_result]
        except ValidationError as exc:
            issues = [
                {"loc": list(error["loc"]), "msg": error["msg"]}
                for error in exc.errors()
            ]
            node_result = NodeResult.fail(
                ErrorCode.VALIDATION_ERROR,
                "node parameters are invalid",
                issues=issues,
            )
            return node_result, 1, [node_result]

        return await self._execute_with_retries(
            instance, node, incoming, params, trigger, node_outputs,
            execution_id, workflow_id, user_id, credentials,
            should_cancel=should_cancel,
            subworkflow_depth=subworkflow_depth,
        )

    async def _execute_per_item(
        self,
        instance: BaseNode,
        node: Node,
        incoming: Envelope,
        trigger: TriggerPayload,
        node_outputs: Mapping[str, Mapping[str, Envelope]],
        execution_id: str,
        workflow_id: str,
        user_id: str,
        credentials: CredentialStore,
        *,
        should_cancel: Callable[[], bool] | None = None,
        subworkflow_depth: int = 0,
    ) -> tuple[NodeResult, int, list[NodeResult]]:
        histories: list[list[NodeResult]] = []
        for item in incoming.items:
            single_input = Envelope(items=[item], meta=incoming.meta)
            try:
                rendered = render_value(
                    node.params,
                    _expression_scope(single_input, trigger, node_outputs, execution_id),
                )
                params = NODE_TYPE_SPECS[node.type].params_model.model_validate(rendered)
            except NodeFailure as failure:
                node_result = failure.to_result()
                histories.append([node_result])
                combined = _combine_attempt_histories(histories)
                return combined[-1], len(combined), combined
            except ValidationError as exc:
                issues = [
                    {"loc": list(error["loc"]), "msg": error["msg"]}
                    for error in exc.errors()
                ]
                node_result = NodeResult.fail(
                    ErrorCode.VALIDATION_ERROR,
                    "node parameters are invalid",
                    issues=issues,
                )
                histories.append([node_result])
                combined = _combine_attempt_histories(histories)
                return combined[-1], len(combined), combined

            node_result, _, item_history = await self._execute_with_retries(
                instance, node, single_input, params, trigger, node_outputs,
                execution_id, workflow_id, user_id, credentials,
                should_cancel=should_cancel,
                subworkflow_depth=subworkflow_depth,
            )
            histories.append(item_history)
            if node_result.status == "failed":
                combined = _combine_attempt_histories(histories)
                return combined[-1], len(combined), combined

        combined = _combine_attempt_histories(histories)
        return combined[-1], len(combined), combined

    async def _execute_with_retries(
        self,
        instance: BaseNode,
        node: Node,
        incoming: Envelope,
        params: Any,
        trigger: TriggerPayload,
        node_outputs: Mapping[str, Mapping[str, Envelope]],
        execution_id: str,
        workflow_id: str,
        user_id: str,
        credentials: CredentialStore,
        *,
        should_cancel: Callable[[], bool] | None = None,
        subworkflow_depth: int = 0,
    ) -> tuple[NodeResult, int, list[NodeResult]]:
        spec = NODE_TYPE_SPECS[node.type]
        history: list[NodeResult] = []
        for attempt in range(1, node.retry.max_attempts + 1):
            context = NodeContext(
                execution_id=execution_id,
                workflow_id=workflow_id,
                user_id=user_id,
                node_id=node.id,
                attempt=attempt,
                trigger=trigger,
                node_outputs=node_outputs,
                credentials=credentials,
                subworkflow_depth=subworkflow_depth,
            )
            try:
                node_result = await asyncio.wait_for(
                    instance.execute(incoming, params, context),
                    timeout=node.timeout_seconds,
                )
            except asyncio.TimeoutError:
                node_result = NodeResult.fail(
                    ErrorCode.TIMEOUT,
                    f"node exceeded its {node.timeout_seconds}s timeout",
                    retryable=True,
                )
            except NodeFailure as failure:
                node_result = failure.to_result()
            except Exception:
                _logger.exception("Unexpected error in node %s (%s)", node.id, node.type.value)
                node_result = NodeResult.fail(
                    ErrorCode.INTERNAL,
                    f"node '{node.id}' failed unexpectedly",
                )
            history.append(node_result)

            if node_result.status == "success":
                invalid_handles = set(node_result.outputs) - set(spec.outputs)
                if invalid_handles:
                    node_result = NodeResult.fail(
                        ErrorCode.NODE_ERROR,
                        f"node returned unsupported output handles: {sorted(invalid_handles)}",
                    )
                    history[-1] = node_result
                    return node_result, attempt, history
                return node_result, attempt, history

            error = node_result.error
            if error is None or not error.retryable or attempt == node.retry.max_attempts:
                return node_result, attempt, history
            if should_cancel is not None and should_cancel():
                return node_result, attempt, history
            delay = node.retry.backoff_seconds * node.retry.backoff_multiplier ** (attempt - 1)
            if delay:
                await self._sleep(delay)

        raise RuntimeError("retry loop exited without a node result")


def _combine_attempt_histories(histories: list[list[NodeResult]]) -> list[NodeResult]:
    attempt_count = max((len(history) for history in histories), default=0)
    combined: list[NodeResult] = []
    for attempt_index in range(attempt_count):
        results = [
            history[min(attempt_index, len(history) - 1)]
            for history in histories
            if history
        ]
        failed = next((result for result in results if result.status == "failed"), None)
        if failed is not None:
            combined.append(failed)
            continue
        outputs: dict[str, list[Any]] = {}
        for result in results:
            for handle, envelope in result.outputs.items():
                outputs.setdefault(handle, []).extend(envelope.items)
        combined.append(
            NodeResult.ok(
                **{
                    handle: Envelope(items=items)
                    for handle, items in outputs.items()
                    if items
                }
            )
        )
    return combined


def _ancestor_subgraph(edges: list[Edge], target_node_id: str) -> set[str]:
    parents: dict[str, list[str]] = {}
    for edge in edges:
        parents.setdefault(edge.target, []).append(edge.source)
    needed = {target_node_id}
    queue = deque([target_node_id])
    while queue:
        cur = queue.popleft()
        for parent_id in parents.get(cur, ()):
            if parent_id not in needed:
                needed.add(parent_id)
                queue.append(parent_id)
    return needed


def _parse_input(workflow: Workflow | dict[str, Any]) -> Workflow:
    definition = workflow.model_dump(mode="json") if isinstance(workflow, Workflow) else workflow
    if not isinstance(definition, dict):
        raise TypeError("workflow must be a Workflow or a JSON object")
    return parse_workflow(definition)


def _make_trigger_payload(
    trigger_node: Node,
    payload: TriggerPayload | dict[str, Any] | None,
) -> TriggerPayload:
    if trigger_node.type == NodeType.MANUAL_TRIGGER:
        trigger_type = TriggerType.MANUAL
    elif trigger_node.type == NodeType.SCHEDULE:
        trigger_type = TriggerType.SCHEDULE
    else:
        trigger_type = TriggerType.WEBHOOK

    if payload is None:
        if trigger_type == TriggerType.MANUAL:
            raw_data = trigger_node.params.get("sample_data", {})
            data = raw_data if isinstance(raw_data, dict) else {}
        elif trigger_type == TriggerType.SCHEDULE:
            sample = trigger_node.params.get("sample_data", {})
            extra = sample if isinstance(sample, dict) else {}
            data = {
                **extra,
                "scheduled_at": datetime.now(timezone.utc).isoformat(),
                "cron": trigger_node.params.get("cron", "*/5 * * * *"),
                "timezone": trigger_node.params.get("timezone", "UTC"),
            }
        else:
            data = {}
        return TriggerPayload(type=trigger_type, data=data)
    parsed = payload if isinstance(payload, TriggerPayload) else TriggerPayload.model_validate(payload)
    if parsed.type != trigger_type:
        raise ValueError(f"{trigger_node.type.value} requires a {trigger_type.value} trigger payload")
    return parsed


def _extract_webhook_response(
    trigger_node: Node,
    order: list[str],
    node_by_id: Mapping[str, Node],
    result: WorkflowRunResult,
) -> dict[str, Any] | None:
    mode = trigger_node.params.get("response_mode", "on_received")
    if mode == "response_node":
        for node_id in order:
            if (
                node_by_id[node_id].type == NodeType.RESPOND_TO_WEBHOOK
                and result.node_statuses.get(node_id) == NodeRunStatus.SUCCESS
            ):
                envelope = result.outputs.get(node_id, {}).get("main")
                if envelope is not None and isinstance(envelope.meta.get("webhook_response"), dict):
                    return envelope.meta["webhook_response"]
        return None
    if mode == "last_node":
        for node_id in reversed(order):
            if result.node_statuses.get(node_id) != NodeRunStatus.SUCCESS:
                continue
            outputs = result.outputs.get(node_id)
            if not outputs:
                continue
            envelope = outputs.get("main") or next(iter(outputs.values()))
            if not envelope.items:
                body: Any = {}
            elif len(envelope.items) == 1:
                body = envelope.items[0].data
            else:
                body = [item.data for item in envelope.items]
            return {"status_code": 200, "headers": {}, "body": body}
    return None


def _input_for_node(
    node: Node,
    edges: list[Edge],
    outputs: Mapping[str, Mapping[str, Envelope]],
    trigger: TriggerPayload,
) -> Envelope:
    if NODE_TYPE_SPECS[node.type].is_trigger:
        return Envelope.of(trigger.data, node_id=node.id)
    items = []
    for edge in edges:
        if edge.target != node.id:
            continue
        envelope = outputs.get(edge.source, {}).get(edge.source_handle)
        if envelope is not None and envelope.items:
            items.extend(envelope.items)
    return Envelope(items=items, meta={"node_id": node.id})


def _expression_scope(
    incoming: Envelope,
    trigger: TriggerPayload,
    node_outputs: Mapping[str, Mapping[str, Envelope]],
    execution_id: str,
) -> dict[str, Any]:
    node_values: dict[str, dict[str, Any]] = {}
    for node_id, handles in node_outputs.items():
        serialized = {
            handle: envelope.model_dump(mode="json")
            for handle, envelope in handles.items()
        }
        if "main" in serialized:
            serialized["items"] = serialized["main"]["items"]
        node_values[node_id] = serialized
    return {
        "item": incoming.first(),
        "items": [item.data for item in incoming.items],
        "trigger": trigger.data,
        "nodes": node_values,
        "execution": {"id": execution_id},
    }


def _serialized_size(envelope: Envelope) -> int:
    return len(json.dumps(envelope.model_dump(mode="json"), separators=(",", ":")).encode("utf-8"))


def _truncate_value(value: Any, max_string_len: int) -> Any:
    if isinstance(value, str):
        if len(value) <= max_string_len:
            return value
        return value[:max_string_len] + "...[truncated]"
    if isinstance(value, list):
        return [_truncate_value(child, max_string_len) for child in value]
    if isinstance(value, dict):
        return {key: _truncate_value(child, max_string_len) for key, child in value.items()}
    return value


def _truncate_envelope(envelope: Envelope, max_bytes: int) -> Envelope:
    original_bytes = _serialized_size(envelope)
    if original_bytes <= max_bytes:
        return envelope

    meta = {**envelope.meta, "truncated": True, "original_bytes": original_bytes}
    items = list(envelope.items)
    for max_str in (1024, 256, 64):
        shrunk = [Item(data=_truncate_value(item.data, max_str)) for item in items]
        candidate = Envelope(items=shrunk, meta=meta)
        if _serialized_size(candidate) <= max_bytes:
            return candidate
        items = shrunk

    while items:
        items.pop()
        candidate = Envelope(items=items, meta=meta)
        if _serialized_size(candidate) <= max_bytes:
            return candidate
    return Envelope(items=[], meta=meta)


def _truncate_outputs(outputs: dict[str, Envelope], max_bytes: int) -> dict[str, Envelope]:
    updated = {handle: _truncate_envelope(envelope, max_bytes) for handle, envelope in outputs.items()}
    if all(updated[h] is outputs[h] for h in outputs):
        return outputs
    return updated

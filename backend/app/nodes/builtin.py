"""First executable node implementations for the workflow engine."""
from __future__ import annotations

import asyncio
import base64
import ipaddress
import json
import operator
import os
import smtplib
import socket
import ssl
from email.message import EmailMessage
from email.utils import make_msgid
from typing import Any

import httpx
from pydantic import BaseModel

from app.contracts import (
    Envelope,
    ErrorCode,
    NodeResult,
    NodeType,
)
from app.contracts.params import (
    ConditionParams,
    DataProcessingParams,
    HttpRequestParams,
    ManualTriggerParams,
    McpToolParams,
    MergeParams,
    RespondToWebhookParams,
    ScheduleParams,
    SendEmailParams,
    SplitOutParams,
    SwitchParams,
    WaitParams,
    WebhookParams,
)
from app.nodes.base import BaseNode, NodeContext, NodeFailure, register_node
from app.mcp_client import call_saved_tool


@register_node
class ManualTriggerNode(BaseNode):
    node_type = NodeType.MANUAL_TRIGGER

    async def execute(
        self, input: Envelope, params: BaseModel, ctx: NodeContext
    ) -> NodeResult:
        assert isinstance(params, ManualTriggerParams)
        return NodeResult.ok(input)


@register_node
class WebhookTriggerNode(BaseNode):
    node_type = NodeType.WEBHOOK

    async def execute(
        self, input: Envelope, params: BaseModel, ctx: NodeContext
    ) -> NodeResult:
        assert isinstance(params, WebhookParams)
        return NodeResult.ok(input)


@register_node
class ScheduleTriggerNode(BaseNode):
    node_type = NodeType.SCHEDULE

    async def execute(
        self, input: Envelope, params: BaseModel, ctx: NodeContext
    ) -> NodeResult:
        assert isinstance(params, ScheduleParams)
        return NodeResult.ok(input)


@register_node
class RespondToWebhookNode(BaseNode):
    node_type = NodeType.RESPOND_TO_WEBHOOK

    async def execute(
        self, input: Envelope, params: BaseModel, ctx: NodeContext
    ) -> NodeResult:
        assert isinstance(params, RespondToWebhookParams)
        meta = {
            **input.meta,
            "node_id": ctx.node_id,
            "webhook_response": {
                "status_code": params.status_code,
                "headers": dict(params.headers),
                "body": params.body,
            },
        }
        return NodeResult.ok(Envelope(items=input.items, meta=meta))


@register_node
class DataProcessingNode(BaseNode):
    node_type = NodeType.DATA_PROCESSING

    async def execute(
        self, input: Envelope, params: BaseModel, ctx: NodeContext
    ) -> NodeResult:
        assert isinstance(params, DataProcessingParams)
        results: list[dict[str, Any]] = []
        for input_item in input.items:
            data = dict(input_item.data)
            if params.operation == "set":
                data.update(params.fields)
            elif params.operation == "pick":
                data = {key: data[key] for key in params.keys if key in data}
            elif params.operation == "rename":
                for old, new in params.fields.items():
                    if old in data:
                        data[new] = data.pop(old)
            elif params.operation == "parse_json":
                value = data.get(params.source_key)
                if not isinstance(value, str):
                    raise NodeFailure(
                        ErrorCode.VALIDATION_ERROR,
                        f"field '{params.source_key}' must contain a JSON string",
                    )
                try:
                    data[params.source_key] = json.loads(value)
                except json.JSONDecodeError as exc:
                    raise NodeFailure(
                        ErrorCode.VALIDATION_ERROR,
                        f"field '{params.source_key}' is not valid JSON",
                    ) from exc
            results.append(data)
        return NodeResult.ok(Envelope.of(*results, node_id=ctx.node_id))


@register_node
class ConditionNode(BaseNode):
    node_type = NodeType.CONDITION

    async def execute(
        self, input: Envelope, params: BaseModel, ctx: NodeContext
    ) -> NodeResult:
        assert isinstance(params, ConditionParams)
        if not input.items:
            return NodeResult.ok()
        left, right = params.left, params.right
        try:
            matched = _evaluate_condition(left, params.operator, right)
        except (TypeError, ValueError) as exc:
            raise NodeFailure(
                ErrorCode.VALIDATION_ERROR,
                f"condition operator '{params.operator}' cannot compare these values",
            ) from exc
        handle = "true" if matched else "false"
        return NodeResult.ok(**{handle: Envelope(items=input.items, meta=input.meta)})


@register_node
class SwitchNode(BaseNode):
    node_type = NodeType.SWITCH

    async def execute(
        self, input: Envelope, params: BaseModel, ctx: NodeContext
    ) -> NodeResult:
        assert isinstance(params, SwitchParams)
        if not input.items:
            return NodeResult.ok()
        for idx, rule in enumerate(params.rules):
            try:
                if _evaluate_condition(rule.left, rule.operator, rule.right):
                    return NodeResult.ok(**{f"case_{idx}": Envelope(items=input.items, meta=input.meta)})
            except (TypeError, ValueError) as exc:
                raise NodeFailure(
                    ErrorCode.VALIDATION_ERROR,
                    f"switch rule {idx} operator '{rule.operator}' cannot compare these values",
                ) from exc
        return NodeResult.ok(default=Envelope(items=input.items, meta=input.meta))


@register_node
class MergeNode(BaseNode):
    node_type = NodeType.MERGE

    async def execute(
        self, input: Envelope, params: BaseModel, ctx: NodeContext
    ) -> NodeResult:
        assert isinstance(params, MergeParams)
        if not input.items:
            return NodeResult.ok()
        if params.mode == "append":
            return NodeResult.ok(Envelope(items=input.items, meta={**input.meta, "node_id": ctx.node_id}))
        if params.mode == "dedupe":
            seen: set[str] = set()
            unique: list[dict[str, Any]] = []
            for idx, item in enumerate(input.items):
                if params.key:
                    marker = (
                        json.dumps(["k", item.data[params.key]], sort_keys=True)
                        if params.key in item.data
                        else f"missing:{idx}"
                    )
                else:
                    marker = json.dumps(item.data, sort_keys=True)
                if marker in seen:
                    continue
                seen.add(marker)
                unique.append(dict(item.data))
            return NodeResult.ok(Envelope.of(*unique, node_id=ctx.node_id))

        # combine_by_key
        key = params.key.strip()
        if not key:
            raise NodeFailure(ErrorCode.VALIDATION_ERROR, "merge combine_by_key requires a non-empty key")
        buckets: dict[str, dict[str, Any]] = {}
        ordered_keys: list[str] = []
        for idx, item in enumerate(input.items):
            if key not in item.data:
                bucket_id = f"__missing_{idx}"
                buckets[bucket_id] = dict(item.data)
                ordered_keys.append(bucket_id)
                continue
            bucket_id = json.dumps(item.data[key], sort_keys=True)
            if bucket_id not in buckets:
                buckets[bucket_id] = dict(item.data)
                ordered_keys.append(bucket_id)
            else:
                buckets[bucket_id].update(item.data)
        return NodeResult.ok(Envelope.of(*(buckets[k] for k in ordered_keys), node_id=ctx.node_id))


def _lookup_dot_path(data: dict[str, Any], path: str) -> Any:
    current: Any = data
    for part in path.split("."):
        if not isinstance(current, dict) or part not in current:
            return None
        current = current[part]
    return current


@register_node
class SplitOutNode(BaseNode):
    node_type = NodeType.SPLIT_OUT

    async def execute(
        self, input: Envelope, params: BaseModel, ctx: NodeContext
    ) -> NodeResult:
        assert isinstance(params, SplitOutParams)
        field_path = params.field.strip()
        if not field_path:
            raise NodeFailure(ErrorCode.VALIDATION_ERROR, "split_out field must not be empty")
        top_key = field_path.split(".", 1)[0]
        emitted: list[dict[str, Any]] = []
        for item in input.items:
            raw_list = _lookup_dot_path(item.data, field_path)
            if raw_list is None:
                continue
            if not isinstance(raw_list, list):
                raise NodeFailure(
                    ErrorCode.VALIDATION_ERROR,
                    f"field '{field_path}' must be an array",
                )
            parent_base = (
                {k: v for k, v in item.data.items() if k != top_key}
                if params.include_parent
                else {}
            )
            for elem in raw_list:
                if isinstance(elem, dict):
                    emitted.append({**parent_base, **elem})
                else:
                    emitted.append({**parent_base, params.target_key: elem})
        if not emitted:
            return NodeResult.ok()
        return NodeResult.ok(Envelope.of(*emitted, node_id=ctx.node_id))


@register_node
class WaitNode(BaseNode):
    node_type = NodeType.WAIT

    async def execute(
        self, input: Envelope, params: BaseModel, ctx: NodeContext
    ) -> NodeResult:
        assert isinstance(params, WaitParams)
        if params.seconds > 0:
            await asyncio.sleep(params.seconds)
        return NodeResult.ok(Envelope(items=input.items, meta={**input.meta, "node_id": ctx.node_id}))


async def _resolve_host_addresses(host: str, port: int) -> list[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    results = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    addresses = []
    for result in results:
        address = result[4][0].split("%", 1)[0]
        try:
            parsed = ipaddress.ip_address(address)
        except ValueError:
            continue
        if parsed not in addresses:
            addresses.append(parsed)
    return addresses


async def _resolve_public_ip(host: str, port: int) -> str:
    host = host.strip("[]")
    try:
        addresses = [ipaddress.ip_address(host)]
    except ValueError:
        try:
            addresses = await _resolve_host_addresses(host, port)
        except OSError as exc:
            raise NodeFailure(ErrorCode.HTTP_ERROR, "HTTP request host could not be resolved", retryable=True) from exc
    if not addresses:
        raise NodeFailure(ErrorCode.HTTP_ERROR, "HTTP request host has no usable address", retryable=True)
    if any(not address.is_global for address in addresses):
        raise NodeFailure(
            ErrorCode.HTTP_ERROR,
            "HTTP request targets must resolve only to public IP addresses",
        )
    return str(addresses[0])


HTTP_MAX_RESPONSE_BYTES = 2_097_152  # 2 MiB


def _allow_private_urls() -> bool:
    return os.getenv("FLOWBRIDGE_ALLOW_PRIVATE_URLS", "false").lower() == "true"


def _http_max_response_bytes() -> int:
    raw = os.getenv("FLOWBRIDGE_HTTP_MAX_RESPONSE_BYTES")
    if raw is None:
        return HTTP_MAX_RESPONSE_BYTES
    try:
        return max(1024, int(raw))
    except ValueError:
        return HTTP_MAX_RESPONSE_BYTES


async def _read_bounded_response(response: httpx.Response, max_bytes: int) -> bytes:
    content_length = response.headers.get("content-length")
    if content_length is not None:
        try:
            if int(content_length) > max_bytes:
                raise NodeFailure(
                    ErrorCode.HTTP_ERROR,
                    f"HTTP response exceeds {max_bytes} byte limit",
                )
        except ValueError:
            pass
    chunks: list[bytes] = []
    total = 0
    async for chunk in response.aiter_bytes():
        total += len(chunk)
        if total > max_bytes:
            raise NodeFailure(
                ErrorCode.HTTP_ERROR,
                f"HTTP response exceeds {max_bytes} byte limit",
            )
        chunks.append(chunk)
    return b"".join(chunks)


def _apply_http_credential(
    credential: dict[str, Any],
    request_headers: dict[str, str],
    request_query: dict[str, Any],
) -> None:
    headers = credential.get("headers")
    if isinstance(headers, dict):
        for key, value in headers.items():
            key_str = str(key)
            if key_str.lower() == "host":
                continue
            if not any(existing.lower() == key_str.lower() for existing in request_headers):
                request_headers[key_str] = str(value)

    token = credential.get("token") or credential.get("bearer_token")
    if isinstance(token, str) and token and not any(k.lower() == "authorization" for k in request_headers):
        request_headers["Authorization"] = f"Bearer {token}"

    username = credential.get("username")
    password = credential.get("password")
    if (
        isinstance(username, str)
        and isinstance(password, str)
        and username
        and not any(k.lower() == "authorization" for k in request_headers)
    ):
        encoded = base64.b64encode(f"{username}:{password}".encode("utf-8")).decode("ascii")
        request_headers["Authorization"] = f"Basic {encoded}"

    api_key = credential.get("key")
    api_value = credential.get("value")
    if isinstance(api_key, str) and api_key and api_value is not None:
        location = credential.get("location", "header")
        if location == "query":
            request_query.setdefault(api_key, str(api_value))
        elif not any(k.lower() == api_key.lower() for k in request_headers):
            request_headers[api_key] = str(api_value)


@register_node
class HttpRequestNode(BaseNode):
    node_type = NodeType.HTTP_REQUEST

    async def execute(
        self, input: Envelope, params: BaseModel, ctx: NodeContext
    ) -> NodeResult:
        assert isinstance(params, HttpRequestParams)
        try:
            target = httpx.URL(params.url)
        except httpx.InvalidURL as exc:
            raise NodeFailure(ErrorCode.HTTP_ERROR, "HTTP request URL is invalid") from exc
        if target.scheme not in {"http", "https"} or not target.host or target.username or target.password:
            raise NodeFailure(ErrorCode.HTTP_ERROR, "HTTP request URL must be HTTP(S) without embedded credentials")
        port = target.port or (443 if target.scheme == "https" else 80)
        hostname = target.host.strip("[]")
        request_query = dict(params.query)
        if _allow_private_urls():
            request_url = target
            request_headers = dict(params.headers)
            extensions: dict[str, Any] = {}
        else:
            resolved_ip = await _resolve_public_ip(hostname, port)
            request_url = target.copy_with(host=resolved_ip)
            host_header = f"[{hostname}]" if ":" in hostname else hostname
            if target.port is not None:
                host_header = f"{host_header}:{target.port}"
            request_headers = {key: value for key, value in params.headers.items() if key.lower() != "host"}
            request_headers["Host"] = host_header
            extensions = {"sni_hostname": hostname} if target.scheme == "https" else {}
        if params.credential_id:
            credential = await ctx.credentials.get(params.credential_id)
            _apply_http_credential(credential, request_headers, request_query)
        max_bytes = _http_max_response_bytes()
        try:
            async with httpx.AsyncClient(timeout=None, trust_env=False) as client:
                async with client.stream(
                    params.method,
                    request_url,
                    headers=request_headers,
                    params=request_query,
                    json=params.body,
                    extensions=extensions,
                    follow_redirects=False,
                ) as response:
                    status_code = response.status_code
                    response_headers = dict(response.headers)
                    raw_bytes = await _read_bounded_response(response, max_bytes)
        except httpx.TimeoutException as exc:
            raise NodeFailure(
                ErrorCode.HTTP_ERROR,
                "HTTP request timed out",
                retryable=True,
            ) from exc
        except httpx.RequestError as exc:
            raise NodeFailure(
                ErrorCode.HTTP_ERROR,
                f"HTTP request failed: {exc}",
                retryable=True,
            ) from exc

        try:
            body: Any = json.loads(raw_bytes.decode("utf-8")) if raw_bytes else ""
        except (ValueError, UnicodeDecodeError):
            body = raw_bytes.decode("utf-8", errors="replace")
        if params.fail_on_error_status and status_code >= 400:
            raise NodeFailure(
                ErrorCode.HTTP_ERROR,
                f"HTTP request returned status {status_code}",
                retryable=status_code >= 500,
                status=status_code,
                body=body,
            )
        return NodeResult.ok(
            Envelope.of(
                {
                    "status": status_code,
                    "headers": response_headers,
                    "body": body,
                },
                node_id=ctx.node_id,
            )
        )


@register_node
class SendEmailNode(BaseNode):
    node_type = NodeType.SEND_EMAIL

    async def execute(self, input: Envelope, params: BaseModel, ctx: NodeContext) -> NodeResult:
        assert isinstance(params, SendEmailParams)
        credential = await ctx.credentials.get(params.credential_id)
        required = ("host", "username", "password")
        if any(not isinstance(credential.get(key), str) or not credential[key] for key in required):
            raise NodeFailure(ErrorCode.CREDENTIAL_ERROR, "SMTP credential is incomplete")
        try:
            port = int(credential.get("port", 587))
            timeout = max(1, int(credential.get("timeout_seconds", 20)))
            use_ssl = bool(credential.get("use_ssl", False))
        except (TypeError, ValueError):
            raise NodeFailure(ErrorCode.CREDENTIAL_ERROR, "SMTP credential settings are invalid") from None
        message = EmailMessage()
        message["To"] = params.to
        message["From"] = params.from_address or credential.get("from_address") or credential["username"]
        message["Subject"] = params.subject
        message["Message-ID"] = make_msgid()
        message.set_content(params.body)

        def send() -> None:
            if use_ssl:
                with smtplib.SMTP_SSL(credential["host"], port, timeout=timeout, context=ssl.create_default_context()) as client:
                    client.login(credential["username"], credential["password"])
                    client.send_message(message)
            else:
                with smtplib.SMTP(credential["host"], port, timeout=timeout) as client:
                    client.ehlo()
                    if credential.get("starttls", True):
                        client.starttls(context=ssl.create_default_context())
                        client.ehlo()
                    client.login(credential["username"], credential["password"])
                    client.send_message(message)

        try:
            await asyncio.to_thread(send)
        except (smtplib.SMTPAuthenticationError, smtplib.SMTPRecipientsRefused, smtplib.SMTPHeloError) as exc:
            raise NodeFailure(ErrorCode.EMAIL_ERROR, f"SMTP rejected the email: {exc}") from exc
        except (smtplib.SMTPException, OSError, TimeoutError) as exc:
            raise NodeFailure(ErrorCode.EMAIL_ERROR, f"SMTP delivery failed: {exc}", retryable=True) from exc
        return NodeResult.ok(Envelope.of({"sent": True, "to": params.to, "subject": params.subject, "message_id": message["Message-ID"]}, node_id=ctx.node_id))


@register_node
class MCPToolNode(BaseNode):
    node_type = NodeType.MCP_TOOL

    async def execute(self, input: Envelope, params: BaseModel, ctx: NodeContext) -> NodeResult:
        assert isinstance(params, McpToolParams)
        result = await call_saved_tool(ctx, params.server_id, params.tool_name, params.arguments)
        return NodeResult.ok(Envelope.of(result, node_id=ctx.node_id))


def _evaluate_condition(left: Any, condition_operator: str, right: Any) -> bool:
    if condition_operator == "equals":
        return left == right
    if condition_operator == "not_equals":
        return left != right
    if condition_operator == "contains":
        return right in left
    if condition_operator == "gt":
        return operator.gt(left, right)
    if condition_operator == "gte":
        return operator.ge(left, right)
    if condition_operator == "lt":
        return operator.lt(left, right)
    if condition_operator == "lte":
        return operator.le(left, right)
    if condition_operator == "is_empty":
        return left is None or left == "" or left == [] or left == {}
    if condition_operator == "is_not_empty":
        return not (left is None or left == "" or left == [] or left == {})
    raise ValueError(f"unsupported condition operator: {condition_operator}")

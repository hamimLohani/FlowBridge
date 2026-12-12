"""Phase D nodes: Code, Postgres SQL Query, AI Agent (MCP tool loop), and Execute Workflow."""
from __future__ import annotations

import asyncio
import json
import re
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any
from urllib.parse import quote_plus
from uuid import UUID

import httpx
import psycopg
from pydantic import BaseModel

from app.contracts import (
    Envelope,
    ErrorCode,
    ExecutionStatus,
    NodeResult,
    NodeType,
    TriggerPayload,
    TriggerType,
    parse_workflow,
    topological_order,
)
from app.contracts.params import (
    AiAgentParams,
    CodeParams,
    ExecuteWorkflowParams,
    SqlQueryParams,
)
from app.database import MCPServerRecord, SessionLocal, WorkflowRecord
from app.mcp_client import call_saved_tool
from app.nodes.base import BaseNode, NodeContext, NodeFailure, register_node
from app.nodes.builtin import _allow_private_urls, _resolve_public_ip
from app.nodes.sandbox import run_sandboxed_code


@register_node
class CodeNode(BaseNode):
    node_type = NodeType.CODE

    async def execute(self, input: Envelope, params: BaseModel, ctx: NodeContext) -> NodeResult:
        assert isinstance(params, CodeParams)
        raw_items = [dict(item.data) for item in input.items]
        trigger_data = dict(ctx.trigger.data)

        if params.mode == "run_once_for_each_item":
            results: list[dict[str, Any]] = []
            for entry in raw_items:
                out = run_sandboxed_code(
                    params.code,
                    items=[entry],
                    item=entry,
                    trigger=trigger_data,
                )
                results.extend(out)
        else:
            results = run_sandboxed_code(
                params.code,
                items=raw_items,
                item=raw_items[0] if raw_items else {},
                trigger=trigger_data,
            )

        if not results:
            return NodeResult.ok()
        return NodeResult.ok(Envelope.of(*results, node_id=ctx.node_id))


def _json_safe(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    if isinstance(value, list):
        return [_json_safe(v) for v in value]
    if isinstance(value, dict):
        return {str(k): _json_safe(v) for k, v in value.items()}
    return str(value)


def _postgres_dsn(credential: dict[str, Any]) -> str:
    dsn = credential.get("dsn") or credential.get("connection_url")
    if isinstance(dsn, str) and dsn.strip():
        return dsn.strip()
    host = credential.get("host")
    database = credential.get("database") or credential.get("dbname")
    user = credential.get("user") or credential.get("username")
    password = credential.get("password", "")
    port = int(credential.get("port", 5432))
    sslmode = credential.get("sslmode")
    if not all(isinstance(v, str) and v for v in (host, database, user)):
        raise NodeFailure(ErrorCode.CREDENTIAL_ERROR, "Postgres credential is incomplete")
    auth = f"{quote_plus(user)}:{quote_plus(str(password))}"
    url = f"postgresql://{auth}@{host}:{port}/{quote_plus(database)}"
    if isinstance(sslmode, str) and sslmode:
        url += f"?sslmode={quote_plus(sslmode)}"
    return url


@register_node
class SqlQueryNode(BaseNode):
    node_type = NodeType.SQL_QUERY

    async def execute(self, input: Envelope, params: BaseModel, ctx: NodeContext) -> NodeResult:
        assert isinstance(params, SqlQueryParams)
        credential = await ctx.credentials.get(params.credential_id)
        dsn = _postgres_dsn(credential)

        def run_query() -> list[dict[str, Any]]:
            with psycopg.connect(dsn, connect_timeout=10, autocommit=True) as conn:
                with conn.cursor() as cur:
                    cur.execute(params.query, params.parameters or None)
                    if cur.description is None:
                        return [{"row_count": cur.rowcount}]
                    cols = [desc.name for desc in cur.description]
                    fetched = cur.fetchmany(params.max_rows)
                    return [
                        {col: _json_safe(val) for col, val in zip(cols, row)}
                        for row in fetched
                    ]

        try:
            rows = await asyncio.to_thread(run_query)
        except NodeFailure:
            raise
        except psycopg.Error as exc:
            raise NodeFailure(ErrorCode.NODE_ERROR, f"PostgreSQL query failed: {exc}") from exc
        except OSError as exc:
            raise NodeFailure(ErrorCode.NODE_ERROR, f"PostgreSQL connection failed: {exc}", retryable=True) from exc

        if not rows:
            return NodeResult.ok()
        return NodeResult.ok(Envelope.of(*rows, node_id=ctx.node_id))


def _load_mcp_tools(user_id: str, server_ids: list[str]) -> tuple[list[dict[str, Any]], dict[str, tuple[str, str]]]:
    if not server_ids:
        return [], {}
    parsed_ids: list[UUID] = []
    for raw in server_ids:
        try:
            parsed_ids.append(UUID(raw))
        except ValueError:
            raise NodeFailure(ErrorCode.VALIDATION_ERROR, f"invalid MCP server id '{raw}'") from None

    with SessionLocal() as db:
        records = db.query(MCPServerRecord).filter(
            MCPServerRecord.id.in_(parsed_ids),
            MCPServerRecord.user_id == UUID(user_id),
        ).all()

    by_id = {record.id: record for record in records}
    tools: list[dict[str, Any]] = []
    mapping: dict[str, tuple[str, str]] = {}
    used_names: set[str] = set()
    for srv_uuid in parsed_ids:
        record = by_id.get(srv_uuid)
        if record is None:
            raise NodeFailure(ErrorCode.CREDENTIAL_ERROR, f"MCP server '{srv_uuid}' is unavailable")
        for tool in record.tools_cache or []:
            raw_name = str(tool.get("name", "")).strip()
            if not raw_name:
                continue
            fn_name = re.sub(r"[^A-Za-z0-9_-]", "_", raw_name)[:64] or "tool"
            if fn_name in used_names:
                fn_name = f"{fn_name[:55]}_{len(used_names)}"
            used_names.add(fn_name)
            mapping[fn_name] = (str(record.id), raw_name)
            tools.append({
                "name": fn_name,
                "description": tool.get("description") or f"MCP tool {raw_name}",
                "input_schema": tool.get("input_schema") or {"type": "object", "properties": {}},
            })
    return tools, mapping


async def _post_llm(url: str, headers: dict[str, str], payload: dict[str, Any]) -> dict[str, Any]:
    target = httpx.URL(url)
    if target.scheme not in {"http", "https"} or not target.host or target.username or target.password:
        raise NodeFailure(ErrorCode.CREDENTIAL_ERROR, "LLM base URL must be HTTP(S) without embedded credentials")
    port = target.port or (443 if target.scheme == "https" else 80)
    hostname = target.host.strip("[]")
    if _allow_private_urls():
        request_url = target
        request_headers = dict(headers)
        extensions: dict[str, Any] = {}
    else:
        resolved_ip = await _resolve_public_ip(hostname, port)
        request_url = target.copy_with(host=resolved_ip)
        host_header = f"[{hostname}]" if ":" in hostname else hostname
        if target.port is not None:
            host_header = f"{host_header}:{target.port}"
        request_headers = {**headers, "Host": host_header}
        extensions = {"sni_hostname": hostname} if target.scheme == "https" else {}

    try:
        async with httpx.AsyncClient(timeout=60, trust_env=False) as client:
            resp = await client.post(
                request_url,
                headers=request_headers,
                json=payload,
                extensions=extensions,
                follow_redirects=False,
            )
    except httpx.TimeoutException as exc:
        raise NodeFailure(ErrorCode.HTTP_ERROR, "LLM request timed out", retryable=True) from exc
    except httpx.HTTPError as exc:
        raise NodeFailure(ErrorCode.HTTP_ERROR, f"LLM request failed: {exc}", retryable=True) from exc

    if resp.status_code >= 400:
        retryable = resp.status_code == 429 or resp.status_code >= 500
        raise NodeFailure(
            ErrorCode.HTTP_ERROR,
            f"LLM provider returned HTTP {resp.status_code}",
            retryable=retryable,
            status=resp.status_code,
        )
    try:
        return resp.json()
    except ValueError as exc:
        raise NodeFailure(ErrorCode.HTTP_ERROR, "LLM provider returned invalid JSON") from exc


@register_node
class AiAgentNode(BaseNode):
    node_type = NodeType.AI_AGENT

    async def execute(self, input: Envelope, params: BaseModel, ctx: NodeContext) -> NodeResult:
        assert isinstance(params, AiAgentParams)
        credential = await ctx.credentials.get(params.credential_id)
        api_key = credential.get("api_key")
        if not isinstance(api_key, str) or not api_key.strip():
            raise NodeFailure(ErrorCode.CREDENTIAL_ERROR, "LLM credential is missing api_key")
        provider = str(credential.get("provider") or "openai").lower()
        base_url = credential.get("base_url")

        tools, tool_map = _load_mcp_tools(ctx.user_id, params.server_ids)
        tool_trace: list[dict[str, Any]] = []

        if provider == "anthropic":
            endpoint = (str(base_url).rstrip("/") if base_url else "https://api.anthropic.com") + "/v1/messages"
            headers = {"x-api-key": api_key, "anthropic-version": "2023-06-01"}
            messages: list[dict[str, Any]] = [{"role": "user", "content": params.prompt}]
            anthropic_tools = [
                {
                    "name": t["name"],
                    "description": t["description"],
                    "input_schema": t["input_schema"],
                }
                for t in tools
            ]
            for iteration in range(1, params.max_iterations + 1):
                body: dict[str, Any] = {
                    "model": params.model,
                    "max_tokens": 2048,
                    "temperature": params.temperature,
                    "system": params.system_prompt,
                    "messages": messages,
                }
                if anthropic_tools:
                    body["tools"] = anthropic_tools
                data = await _post_llm(endpoint, headers, body)
                content = data.get("content") or []
                tool_uses = [block for block in content if isinstance(block, dict) and block.get("type") == "tool_use"]
                if not tool_uses:
                    text = "".join(
                        block.get("text", "")
                        for block in content
                        if isinstance(block, dict) and block.get("type") == "text"
                    )
                    return NodeResult.ok(
                        Envelope.of(
                            {
                                "output": text,
                                "model": params.model,
                                "iterations": iteration,
                                "tool_calls": tool_trace,
                            },
                            node_id=ctx.node_id,
                        )
                    )
                messages.append({"role": "assistant", "content": content})
                tool_results: list[dict[str, Any]] = []
                for call in tool_uses:
                    fn_name = str(call.get("name", ""))
                    if fn_name not in tool_map:
                        raise NodeFailure(ErrorCode.NODE_ERROR, f"LLM requested unknown tool '{fn_name}'")
                    srv_id, real_tool = tool_map[fn_name]
                    args = call.get("input") if isinstance(call.get("input"), dict) else {}
                    result = await call_saved_tool(ctx, srv_id, real_tool, args)
                    tool_trace.append({"tool": real_tool, "arguments": args, "result": result})
                    tool_results.append({
                        "type": "tool_result",
                        "tool_use_id": call.get("id", fn_name),
                        "content": json.dumps(result),
                    })
                messages.append({"role": "user", "content": tool_results})
            raise NodeFailure(ErrorCode.NODE_ERROR, "AI Agent reached max_iterations without a final answer")

        # OpenAI / openai_compatible
        endpoint = (str(base_url).rstrip("/") if base_url else "https://api.openai.com/v1") + "/chat/completions"
        headers = {"Authorization": f"Bearer {api_key}"}
        oai_messages: list[dict[str, Any]] = [
            {"role": "system", "content": params.system_prompt},
            {"role": "user", "content": params.prompt},
        ]
        oai_tools = [
            {
                "type": "function",
                "function": {
                    "name": t["name"],
                    "description": t["description"],
                    "parameters": t["input_schema"],
                },
            }
            for t in tools
        ]
        for iteration in range(1, params.max_iterations + 1):
            body = {
                "model": params.model,
                "temperature": params.temperature,
                "messages": oai_messages,
            }
            if oai_tools:
                body["tools"] = oai_tools
            data = await _post_llm(endpoint, headers, body)
            choices = data.get("choices") or []
            message = choices[0].get("message", {}) if choices else {}
            tool_calls = message.get("tool_calls") or []
            if not tool_calls:
                return NodeResult.ok(
                    Envelope.of(
                        {
                            "output": message.get("content", ""),
                            "model": params.model,
                            "iterations": iteration,
                            "tool_calls": tool_trace,
                        },
                        node_id=ctx.node_id,
                    )
                )
            oai_messages.append(message)
            for call in tool_calls:
                fn = call.get("function") or {}
                fn_name = str(fn.get("name", ""))
                if fn_name not in tool_map:
                    raise NodeFailure(ErrorCode.NODE_ERROR, f"LLM requested unknown tool '{fn_name}'")
                raw_args = fn.get("arguments", "{}")
                try:
                    parsed_args = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)
                except ValueError as exc:
                    raise NodeFailure(ErrorCode.NODE_ERROR, f"LLM produced invalid JSON arguments for '{fn_name}'") from exc
                srv_id, real_tool = tool_map[fn_name]
                result = await call_saved_tool(ctx, srv_id, real_tool, parsed_args)
                tool_trace.append({"tool": real_tool, "arguments": parsed_args, "result": result})
                oai_messages.append({
                    "role": "tool",
                    "tool_call_id": call.get("id", fn_name),
                    "content": json.dumps(result),
                })

        raise NodeFailure(ErrorCode.NODE_ERROR, "AI Agent reached max_iterations without a final answer")


@register_node
class ExecuteWorkflowNode(BaseNode):
    node_type = NodeType.EXECUTE_WORKFLOW

    async def execute(self, input: Envelope, params: BaseModel, ctx: NodeContext) -> NodeResult:
        assert isinstance(params, ExecuteWorkflowParams)
        if ctx.subworkflow_depth >= params.max_depth:
            raise NodeFailure(ErrorCode.NODE_ERROR, f"sub-workflow recursion exceeded max depth {params.max_depth}")
        try:
            target_wf_id = UUID(params.workflow_id)
            owner_id = UUID(ctx.user_id)
        except ValueError:
            raise NodeFailure(ErrorCode.VALIDATION_ERROR, "sub-workflow id is invalid") from None

        with SessionLocal() as db:
            record = db.query(WorkflowRecord).filter_by(id=target_wf_id, user_id=owner_id).first()
            if record is None:
                raise NodeFailure(ErrorCode.CREDENTIAL_ERROR, "target sub-workflow is unavailable")
            definition = record.definition

        from app.engine import WorkflowEngine

        child_wf = parse_workflow(definition)
        trigger_node = next(n for n in child_wf.nodes if n.type in {NodeType.MANUAL_TRIGGER, NodeType.WEBHOOK, NodeType.SCHEDULE})
        if trigger_node.type == NodeType.MANUAL_TRIGGER:
            child_payload = TriggerPayload(type=TriggerType.MANUAL, data=params.input_data)
        elif trigger_node.type == NodeType.SCHEDULE:
            child_payload = TriggerPayload(
                type=TriggerType.SCHEDULE,
                data={**params.input_data, "scheduled_at": datetime.now(timezone.utc).isoformat()},
            )
        else:
            child_payload = TriggerPayload(
                type=TriggerType.WEBHOOK,
                data={"method": "POST", "headers": {}, "query": {}, "body": params.input_data},
            )

        run_result = await WorkflowEngine().run(
            child_wf,
            child_payload,
            execution_id=f"{ctx.execution_id}:sub:{ctx.subworkflow_depth + 1}",
            workflow_id=str(target_wf_id),
            user_id=ctx.user_id,
            credentials=ctx.credentials,
            subworkflow_depth=ctx.subworkflow_depth + 1,
        )
        if run_result.status != ExecutionStatus.SUCCESS:
            failed = next(
                (res.error for res in run_result.node_results.values() if res.status == "failed" and res.error),
                None,
            )
            msg = failed.message if failed else f"sub-workflow ended with status {run_result.status.value}"
            raise NodeFailure(ErrorCode.NODE_ERROR, f"sub-workflow failed: {msg}")

        for node_id in reversed(topological_order(child_wf)):
            outputs = run_result.outputs.get(node_id)
            if outputs:
                env = outputs.get("main") or next(iter(outputs.values()))
                return NodeResult.ok(Envelope(items=env.items, meta={**env.meta, "node_id": ctx.node_id}))
        return NodeResult.ok()

"""Per-node `params` models.

Params are validated at RUN time, after {{ expressions }} are rendered
(a field typed `int` may hold "{{ item.count }}" while the user is editing).
The JSON Schema of each model drives the frontend's config form.
"""
from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class _Params(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ManualTriggerParams(_Params):
    sample_data: dict[str, Any] = Field(default_factory=dict, description="Data emitted when run manually.")


class WebhookParams(_Params):
    http_method: Literal["GET", "POST", "PUT", "PATCH", "DELETE"] = "POST"
    response_mode: Literal["on_received", "last_node", "response_node"] = Field(
        default="on_received",
        description="on_received returns 202 immediately; last_node or response_node waits and returns an HTTP response.",
    )
    timeout_seconds: int = Field(
        default=30,
        ge=1,
        le=120,
        description="Max seconds to wait for a synchronous webhook response.",
    )


class ScheduleParams(_Params):
    cron: str = Field(
        default="*/5 * * * *",
        description="5-field cron expression (minute hour day month weekday).",
    )
    timezone: str = Field(
        default="UTC",
        description="IANA timezone name, e.g. UTC or Asia/Dhaka.",
    )
    sample_data: dict[str, Any] = Field(
        default_factory=dict,
        description="Optional static payload merged into each scheduled trigger run.",
    )


class RespondToWebhookParams(_Params):
    status_code: int = Field(default=200, ge=100, le=599, description="HTTP status code to return.")
    headers: dict[str, str] = Field(default_factory=dict, description="HTTP response headers.")
    body: Any = Field(
        default="{{ item }}",
        description="Response body (JSON or text). Supports {{ expressions }}.",
    )


class CodeParams(_Params):
    mode: Literal["run_once_for_all_items", "run_once_for_each_item"] = "run_once_for_all_items"
    code: str = Field(
        default="return items",
        description="Sandboxed Python function body with access to items, item, and trigger.",
    )


class SqlQueryParams(_Params):
    credential_id: str = Field(description="Saved Postgres credential.")
    query: str = Field(description="SQL statement using %(name)s parameter placeholders.")
    parameters: dict[str, Any] = Field(
        default_factory=dict,
        description="Named parameter values bound safely to %(name)s.",
    )
    max_rows: int = Field(default=500, ge=1, le=5000)


class AiAgentParams(_Params):
    credential_id: str = Field(description="Saved LLM credential.")
    model: str = Field(default="gpt-4o-mini", description="Model name, e.g. gpt-4o-mini or claude-3-5-sonnet-latest.")
    system_prompt: str = Field(default="You are a helpful workflow automation assistant.")
    prompt: str = Field(description="Prompt sent to the model. Supports {{ expressions }}.")
    server_ids: list[str] = Field(
        default_factory=list,
        description="Optional saved MCP server IDs exposed as tools to the agent.",
    )
    max_iterations: int = Field(default=5, ge=1, le=15)
    temperature: float = Field(default=0.2, ge=0.0, le=2.0)


class ExecuteWorkflowParams(_Params):
    workflow_id: str = Field(description="ID of another workflow owned by you.")
    input_data: dict[str, Any] = Field(
        default_factory=dict,
        description="Payload passed to the sub-workflow trigger. Supports {{ expressions }}.",
    )
    max_depth: int = Field(default=5, ge=1, le=10)


class HttpRequestParams(_Params):
    method: Literal["GET", "POST", "PUT", "PATCH", "DELETE"] = "GET"
    url: str = Field(description="Full URL. Supports {{ expressions }}.")
    credential_id: str | None = Field(default=None, description="Optional saved HTTP auth credential.")
    headers: dict[str, str] = Field(default_factory=dict)
    query: dict[str, Any] = Field(default_factory=dict)
    body: Any = None
    fail_on_error_status: bool = Field(default=True, description="Treat HTTP status >= 400 as a failure.")


class DataProcessingParams(_Params):
    operation: Literal["set", "pick", "rename", "parse_json"] = "set"
    fields: dict[str, Any] = Field(default_factory=dict, description="set: name -> value. rename: old -> new.")
    keys: list[str] = Field(default_factory=list, description="pick: keys to keep.")
    source_key: str = Field(default="", description="parse_json: key holding a JSON string.")


ConditionOperator = Literal[
    "equals", "not_equals", "contains", "gt", "gte", "lt", "lte", "is_empty", "is_not_empty"
]


class ConditionParams(_Params):
    left: Any = Field(description="Usually an expression, e.g. {{ item.amount }}.")
    operator: ConditionOperator = "equals"
    right: Any = None


class SwitchRule(_Params):
    left: Any = Field(description="Value or expression to test, e.g. {{ item.status }}.")
    operator: ConditionOperator = "equals"
    right: Any = None


class SwitchParams(_Params):
    rules: list[SwitchRule] = Field(
        default_factory=list,
        max_length=3,
        description="Up to 3 ordered rules routed to case_0, case_1, case_2; unmatched items route to default.",
    )


class MergeParams(_Params):
    mode: Literal["append", "combine_by_key", "dedupe"] = "append"
    key: str = Field(
        default="",
        description="Field name used by combine_by_key or dedupe (empty dedupes by full item JSON).",
    )


class SplitOutParams(_Params):
    field: str = Field(default="items", description="Dot-path to the array field to split into items.")
    include_parent: bool = Field(default=False, description="Merge parent item fields into each emitted item.")
    target_key: str = Field(default="value", description="Key used when array elements are primitives.")


class WaitParams(_Params):
    seconds: float = Field(default=1.0, ge=0, le=300, description="Seconds to pause before forwarding items.")


class SendEmailParams(_Params):
    credential_id: str = Field(description="Saved SMTP credential.")
    to: str
    subject: str
    body: str
    from_address: str | None = None


class McpToolParams(_Params):
    server_id: str = Field(description="A saved MCP server.")
    tool_name: str
    arguments: dict[str, Any] = Field(
        default_factory=dict,
        description="Validated against the tool's own input schema, cached from the server.",
    )

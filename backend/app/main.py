from __future__ import annotations

import asyncio
import json
import logging
import os
import secrets
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlencode, urlsplit
from uuid import UUID

import httpx
from fastapi import APIRouter, Body, Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, RedirectResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, field_validator
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.sessions import SessionMiddleware

from app.contracts import (
    Envelope,
    NODE_TYPE_SPECS,
    NodeType,
    TriggerPayload,
    TriggerType,
    ValidationIssue,
    Workflow,
    WorkflowValidationError,
    node_catalog,
    parse_workflow,
)
from app.engine import WorkflowEngine
from app.database import (
    CredentialRecord,
    ExecutionRecord,
    MCPServerRecord,
    NodeRunRecord,
    User,
    WorkflowRecord,
    get_db,
    SessionLocal,
)
from app.credentials import encrypt_credential
from app.credentials import DatabaseCredentialStore
from app.mcp_client import discover_tools
from app.worker import REDIS_URL, _notify_execution_finished, celery_app

logger = logging.getLogger("flowbridge.api")
WEBHOOK_MAX_BODY_BYTES = 1_048_576  # 1 MiB

app = FastAPI(title="FlowBridge API", version="0.1.0")
app.add_middleware(
    SessionMiddleware,
    secret_key=os.getenv("FLOWBRIDGE_SECRET_KEY", "local-dev-only-change-this-secret"),
    session_cookie="flowbridge_session",
    same_site="lax",
    https_only=os.getenv("SESSION_COOKIE_SECURE", "false").lower() == "true",
)

api = APIRouter(prefix="/api")


class RunRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    data: dict[str, Any] | None = None


class TestStepRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    definition: dict[str, Any]
    node_id: str
    trigger_data: dict[str, Any] | None = None
    cached_outputs: dict[str, dict[str, Any]] | None = None
    use_pinned_data: bool = True


class ActiveRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    is_active: bool


HTTP_CREDENTIAL_TYPES = ("http_bearer", "http_api_key", "http_basic", "http_header")


class CredentialRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str
    type: Literal[
        "smtp",
        "mcp_auth",
        "http_bearer",
        "http_api_key",
        "http_basic",
        "http_header",
        "postgres",
        "llm",
    ] = "smtp"
    data: dict[str, Any]


class MCPServerRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str
    transport: Literal["streamable_http", "sse"]
    url: str
    credential_id: UUID | None = None

    @field_validator("url")
    @classmethod
    def validate_url(cls, value: str) -> str:
        parsed = urlsplit(value)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password or parsed.fragment:
            raise ValueError("URL must be an HTTP(S) URL without embedded credentials or a fragment")
        return value


@app.exception_handler(StarletteHTTPException)
async def http_error_handler(_request: Request, exc: StarletteHTTPException) -> JSONResponse:
    if isinstance(exc.detail, dict):
        error = exc.detail
    else:
        code = {
            401: "UNAUTHORIZED",
            404: "NOT_FOUND",
            409: "VERSION_CONFLICT",
            413: "PAYLOAD_TOO_LARGE",
            422: "VALIDATION_ERROR",
            502: "OAUTH_ERROR",
            503: "SERVICE_UNAVAILABLE",
        }.get(exc.status_code, "HTTP_ERROR")
        error = {"code": code, "message": str(exc.detail)}
    return JSONResponse(status_code=exc.status_code, content={"error": error}, headers=exc.headers)


@app.exception_handler(RequestValidationError)
async def request_validation_error_handler(
    _request: Request, exc: RequestValidationError
) -> JSONResponse:
    issues = [
        {"loc": list(issue["loc"]), "message": issue["msg"]}
        for issue in exc.errors()
    ]
    return JSONResponse(
        status_code=422,
        content={
            "error": {
                "code": "VALIDATION_ERROR",
                "message": "request validation failed",
                "issues": issues,
            }
        },
    )


@app.exception_handler(WorkflowValidationError)
async def workflow_validation_error_handler(
    _request: Request, exc: WorkflowValidationError
) -> JSONResponse:
    return JSONResponse(
        status_code=422,
        content={
            "error": {
                "code": "WORKFLOW_VALIDATION_ERROR",
                "message": "workflow definition is invalid",
                "issues": [issue.to_dict() for issue in exc.issues],
            }
        },
    )


@app.exception_handler(Exception)
async def unhandled_error_handler(_request: Request, exc: Exception) -> JSONResponse:
    logger.exception("Unhandled API error", exc_info=exc)
    return JSONResponse(
        status_code=500,
        content={
            "error": {
                "code": "INTERNAL",
                "message": "an unexpected server error occurred",
            }
        },
    )


def _required_setting(name: str) -> str:
    value = os.getenv(name)
    if not value:
        raise HTTPException(
            status_code=503,
            detail={"code": "OAUTH_NOT_CONFIGURED", "message": f"{name} is not configured"},
        )
    return value


def get_current_user(
    request: Request,
    db: Session = Depends(get_db),
) -> User:
    user_id = request.session.get("user_id")
    if not isinstance(user_id, str):
        raise HTTPException(status_code=401, detail="authentication required")
    try:
        parsed_user_id = UUID(user_id)
    except ValueError:
        request.session.clear()
        raise HTTPException(status_code=401, detail="authentication required") from None
    user = db.get(User, parsed_user_id)
    if user is None:
        request.session.clear()
        raise HTTPException(status_code=401, detail="authentication required")
    return user


def _public_user(user: User) -> dict[str, Any]:
    return {
        "id": str(user.id),
        "github_id": user.github_id,
        "login": user.login,
        "name": user.name,
        "email": user.email,
        "avatar_url": user.avatar_url,
    }


def _public_workflow(workflow: WorkflowRecord, *, include_definition: bool) -> dict[str, Any]:
    result = {
        "id": str(workflow.id),
        "name": workflow.name,
        "description": workflow.description,
        "version": workflow.version,
        "is_active": workflow.is_active,
        "created_at": workflow.created_at.isoformat(),
        "updated_at": workflow.updated_at.isoformat(),
    }
    if include_definition:
        result["definition"] = workflow.definition
        result["webhook_url"] = f"/api/hooks/{workflow.webhook_token}"
        result["webhook_token"] = workflow.webhook_token
    return result


def _public_node_run(node_run: NodeRunRecord) -> dict[str, Any]:
    return {
        "id": str(node_run.id),
        "node_id": node_run.node_id,
        "node_type": node_run.node_type,
        "node_name": node_run.node_name,
        "attempt": node_run.attempt,
        "status": node_run.status,
        "input": node_run.input_data,
        "output": node_run.output_data,
        "error": node_run.error,
        "started_at": node_run.started_at.isoformat() if node_run.started_at else None,
        "finished_at": node_run.finished_at.isoformat() if node_run.finished_at else None,
        "duration_ms": node_run.duration_ms,
    }


@app.get("/health", tags=["health"])
@api.get("/health", tags=["health"])
def health() -> dict[str, str]:
    return {"status": "ok"}


@api.get("/auth/github/login", tags=["auth"])
def github_login(request: Request) -> RedirectResponse:
    client_id = _required_setting("GITHUB_CLIENT_ID")
    _required_setting("GITHUB_CLIENT_SECRET")
    state = secrets.token_urlsafe(32)
    request.session["oauth_state"] = state
    callback_url = os.getenv(
        "GITHUB_REDIRECT_URI",
        "http://localhost:8000/api/auth/github/callback",
    )
    query = urlencode(
        {
            "client_id": client_id,
            "redirect_uri": callback_url,
            "scope": "read:user user:email",
            "state": state,
        }
    )
    return RedirectResponse(f"https://github.com/login/oauth/authorize?{query}", status_code=302)


@api.get("/auth/github/callback", tags=["auth"])
def github_callback(
    request: Request,
    code: str | None = None,
    state: str | None = None,
    db: Session = Depends(get_db),
) -> RedirectResponse:
    if not code or not state:
        raise HTTPException(status_code=400, detail="GitHub did not return an authorization code and state")
    expected_state = request.session.pop("oauth_state", None)
    if not isinstance(expected_state, str) or not secrets.compare_digest(expected_state, state):
        raise HTTPException(status_code=400, detail="OAuth state validation failed")

    client_id = _required_setting("GITHUB_CLIENT_ID")
    client_secret = _required_setting("GITHUB_CLIENT_SECRET")
    callback_url = os.getenv(
        "GITHUB_REDIRECT_URI",
        "http://localhost:8000/api/auth/github/callback",
    )
    try:
        with httpx.Client(timeout=10) as client:
            token_response = client.post(
                "https://github.com/login/oauth/access_token",
                headers={"Accept": "application/json"},
                data={
                    "client_id": client_id,
                    "client_secret": client_secret,
                    "code": code,
                    "redirect_uri": callback_url,
                },
            )
            token_response.raise_for_status()
            token_data = token_response.json()
            access_token = token_data.get("access_token") if isinstance(token_data, dict) else None
            if not isinstance(access_token, str):
                raise HTTPException(status_code=502, detail="GitHub did not return an access token")

            user_response = client.get(
                "https://api.github.com/user",
                headers={
                    "Accept": "application/vnd.github+json",
                    "Authorization": f"Bearer {access_token}",
                    "X-GitHub-Api-Version": "2022-11-28",
                },
            )
            user_response.raise_for_status()
            profile = user_response.json()
    except httpx.HTTPError as exc:
        logger.exception("GitHub OAuth exchange failed")
        raise HTTPException(status_code=502, detail="GitHub authentication failed") from exc
    except ValueError as exc:
        logger.exception("GitHub returned invalid OAuth JSON")
        raise HTTPException(status_code=502, detail="GitHub returned an invalid response") from exc

    if (
        not isinstance(profile, dict)
        or not isinstance(profile.get("id"), int)
        or isinstance(profile.get("id"), bool)
        or not isinstance(profile.get("login"), str)
    ):
        raise HTTPException(status_code=502, detail="GitHub returned an invalid user profile")

    user = db.scalar(select(User).where(User.github_id == profile["id"]))
    if user is None:
        user = User(
            github_id=profile["id"],
            login=profile["login"],
            name=profile.get("name"),
            email=profile.get("email"),
            avatar_url=profile.get("avatar_url"),
        )
        db.add(user)
    else:
        user.login = profile["login"]
        user.name = profile.get("name")
        user.email = profile.get("email")
        user.avatar_url = profile.get("avatar_url")
    try:
        db.commit()
        db.refresh(user)
    except SQLAlchemyError:
        db.rollback()
        logger.exception("Could not save GitHub user")
        raise HTTPException(status_code=503, detail="could not save authenticated user") from None

    request.session.clear()
    request.session["user_id"] = str(user.id)
    frontend_url = os.getenv("FRONTEND_URL", "http://localhost:5173")
    return RedirectResponse(frontend_url, status_code=303)


@api.post("/auth/logout", status_code=204, tags=["auth"])
def logout(request: Request, _user: User = Depends(get_current_user)) -> Response:
    request.session.clear()
    return Response(status_code=204)


@api.get("/me", tags=["auth"])
def me(user: User = Depends(get_current_user)) -> dict[str, Any]:
    return _public_user(user)


@api.get("/node-types", tags=["workflows"])
def get_node_types() -> list[dict[str, Any]]:
    return node_catalog()


@api.get("/templates", tags=["workflows"])
def list_templates() -> dict[str, list[dict[str, Any]]]:
    examples_dir = Path(__file__).resolve().parents[2] / "contracts" / "examples"
    items: list[dict[str, Any]] = []
    if examples_dir.is_dir():
        for path in sorted(examples_dir.glob("*.json")):
            try:
                definition = json.loads(path.read_text())
                items.append({
                    "id": path.stem,
                    "name": definition.get("name", path.stem),
                    "description": definition.get("description", ""),
                    "definition": definition,
                })
            except Exception:
                continue
    return {"items": items}


@api.get("/workflows", tags=["workflows"])
def list_workflows(
    limit: int = Query(default=50, ge=1, le=100),
    cursor: str | None = None,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict[str, Any]:
    offset = 0
    if cursor is not None:
        try:
            offset = int(cursor)
            if offset < 0:
                raise ValueError
        except ValueError:
            raise HTTPException(status_code=422, detail="cursor must be a non-negative integer") from None
    workflows = db.scalars(
        select(WorkflowRecord)
        .where(WorkflowRecord.user_id == user.id)
        .order_by(WorkflowRecord.updated_at.desc(), WorkflowRecord.id.desc())
        .offset(offset)
        .limit(limit + 1)
    ).all()
    has_more = len(workflows) > limit
    page = workflows[:limit]
    return {
        "items": [_public_workflow(item, include_definition=False) for item in page],
        "next_cursor": str(offset + limit) if has_more else None,
    }


def _is_expression(value: Any) -> bool:
    return isinstance(value, str) and ("{{" in value or "}}" in value)


def _parse_uuid(value: Any) -> UUID | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return UUID(value)
    except ValueError:
        return None


def _validate_workflow_references(workflow: Workflow, db: Session, user_id: UUID) -> None:
    email_nodes = [n for n in workflow.nodes if n.type == NodeType.SEND_EMAIL]
    http_nodes = [
        n
        for n in workflow.nodes
        if n.type == NodeType.HTTP_REQUEST and n.params.get("credential_id") not in {None, ""}
    ]
    sql_nodes = [n for n in workflow.nodes if n.type == NodeType.SQL_QUERY]
    ai_nodes = [n for n in workflow.nodes if n.type == NodeType.AI_AGENT]
    mcp_nodes = [n for n in workflow.nodes if n.type == NodeType.MCP_TOOL]
    subwf_nodes = [n for n in workflow.nodes if n.type == NodeType.EXECUTE_WORKFLOW]
    if not email_nodes and not http_nodes and not sql_nodes and not ai_nodes and not mcp_nodes and not subwf_nodes:
        return

    smtp_cred_ids = {
        parsed
        for n in email_nodes
        if not _is_expression(n.params.get("credential_id"))
        for parsed in [_parse_uuid(n.params.get("credential_id"))]
        if parsed is not None
    }
    http_cred_ids = {
        parsed
        for n in http_nodes
        if not _is_expression(n.params.get("credential_id"))
        for parsed in [_parse_uuid(n.params.get("credential_id"))]
        if parsed is not None
    }
    pg_cred_ids = {
        parsed
        for n in sql_nodes
        if not _is_expression(n.params.get("credential_id"))
        for parsed in [_parse_uuid(n.params.get("credential_id"))]
        if parsed is not None
    }
    llm_cred_ids = {
        parsed
        for n in ai_nodes
        if not _is_expression(n.params.get("credential_id"))
        for parsed in [_parse_uuid(n.params.get("credential_id"))]
        if parsed is not None
    }
    server_ids = {
        parsed
        for n in mcp_nodes
        if not _is_expression(n.params.get("server_id"))
        for parsed in [_parse_uuid(n.params.get("server_id"))]
        if parsed is not None
    }
    for n in ai_nodes:
        raw_srv_ids = n.params.get("server_ids") or []
        if isinstance(raw_srv_ids, list):
            for raw_srv in raw_srv_ids:
                if not _is_expression(raw_srv):
                    parsed = _parse_uuid(raw_srv)
                    if parsed is not None:
                        server_ids.add(parsed)

    subwf_ids = {
        parsed
        for n in subwf_nodes
        if not _is_expression(n.params.get("workflow_id"))
        for parsed in [_parse_uuid(n.params.get("workflow_id"))]
        if parsed is not None
    }

    owned_smtp_ids: set[UUID] = set()
    if smtp_cred_ids:
        owned_smtp_ids = set(
            db.scalars(
                select(CredentialRecord.id).where(
                    CredentialRecord.id.in_(smtp_cred_ids),
                    CredentialRecord.user_id == user_id,
                    CredentialRecord.type == "smtp",
                )
            ).all()
        )

    owned_http_ids: set[UUID] = set()
    if http_cred_ids:
        owned_http_ids = set(
            db.scalars(
                select(CredentialRecord.id).where(
                    CredentialRecord.id.in_(http_cred_ids),
                    CredentialRecord.user_id == user_id,
                    CredentialRecord.type.in_(HTTP_CREDENTIAL_TYPES),
                )
            ).all()
        )

    owned_pg_ids: set[UUID] = set()
    if pg_cred_ids:
        owned_pg_ids = set(
            db.scalars(
                select(CredentialRecord.id).where(
                    CredentialRecord.id.in_(pg_cred_ids),
                    CredentialRecord.user_id == user_id,
                    CredentialRecord.type == "postgres",
                )
            ).all()
        )

    owned_llm_ids: set[UUID] = set()
    if llm_cred_ids:
        owned_llm_ids = set(
            db.scalars(
                select(CredentialRecord.id).where(
                    CredentialRecord.id.in_(llm_cred_ids),
                    CredentialRecord.user_id == user_id,
                    CredentialRecord.type == "llm",
                )
            ).all()
        )

    owned_servers: dict[UUID, MCPServerRecord] = {}
    if server_ids:
        owned_servers = {
            record.id: record
            for record in db.scalars(
                select(MCPServerRecord).where(
                    MCPServerRecord.id.in_(server_ids),
                    MCPServerRecord.user_id == user_id,
                )
            ).all()
        }

    owned_subwf_ids: set[UUID] = set()
    if subwf_ids:
        owned_subwf_ids = set(
            db.scalars(
                select(WorkflowRecord.id).where(
                    WorkflowRecord.id.in_(subwf_ids),
                    WorkflowRecord.user_id == user_id,
                )
            ).all()
        )

    issues: list[ValidationIssue] = []
    for node in email_nodes:
        cred_raw = node.params.get("credential_id")
        if _is_expression(cred_raw):
            continue
        cred_uuid = _parse_uuid(cred_raw)
        if cred_uuid is None or cred_uuid not in owned_smtp_ids:
            issues.append(
                ValidationIssue(
                    "MISSING_CREDENTIAL",
                    f"'{node.name}' references an unavailable SMTP credential",
                    node_id=node.id,
                )
            )

    for node in http_nodes:
        cred_raw = node.params.get("credential_id")
        if _is_expression(cred_raw):
            continue
        cred_uuid = _parse_uuid(cred_raw)
        if cred_uuid is None or cred_uuid not in owned_http_ids:
            issues.append(
                ValidationIssue(
                    "MISSING_CREDENTIAL",
                    f"'{node.name}' references an unavailable HTTP credential",
                    node_id=node.id,
                )
            )

    for node in sql_nodes:
        cred_raw = node.params.get("credential_id")
        if _is_expression(cred_raw):
            continue
        cred_uuid = _parse_uuid(cred_raw)
        if cred_uuid is None or cred_uuid not in owned_pg_ids:
            issues.append(
                ValidationIssue(
                    "MISSING_CREDENTIAL",
                    f"'{node.name}' references an unavailable Postgres credential",
                    node_id=node.id,
                )
            )

    for node in ai_nodes:
        cred_raw = node.params.get("credential_id")
        if not _is_expression(cred_raw):
            cred_uuid = _parse_uuid(cred_raw)
            if cred_uuid is None or cred_uuid not in owned_llm_ids:
                issues.append(
                    ValidationIssue(
                        "MISSING_CREDENTIAL",
                        f"'{node.name}' references an unavailable LLM credential",
                        node_id=node.id,
                    )
                )
        raw_srv_ids = node.params.get("server_ids") or []
        if isinstance(raw_srv_ids, list):
            for raw_srv in raw_srv_ids:
                if _is_expression(raw_srv):
                    continue
                srv_uuid = _parse_uuid(raw_srv)
                if srv_uuid is None or srv_uuid not in owned_servers:
                    issues.append(
                        ValidationIssue(
                            "MISSING_MCP_SERVER",
                            f"'{node.name}' references an unavailable MCP server",
                            node_id=node.id,
                        )
                    )
                    break

    for node in subwf_nodes:
        wf_raw = node.params.get("workflow_id")
        if _is_expression(wf_raw):
            continue
        wf_uuid = _parse_uuid(wf_raw)
        if wf_uuid is None or wf_uuid not in owned_subwf_ids:
            issues.append(
                ValidationIssue(
                    "MISSING_SUBWORKFLOW",
                    f"'{node.name}' references an unavailable workflow",
                    node_id=node.id,
                )
            )

    for node in mcp_nodes:
        server_raw = node.params.get("server_id")
        if _is_expression(server_raw):
            continue
        server_uuid = _parse_uuid(server_raw)
        if server_uuid is None or server_uuid not in owned_servers:
            issues.append(
                ValidationIssue(
                    "MISSING_MCP_SERVER",
                    f"'{node.name}' references an unavailable MCP server",
                    node_id=node.id,
                )
            )
            continue
        tool_raw = node.params.get("tool_name")
        if _is_expression(tool_raw):
            continue
        server = owned_servers[server_uuid]
        cached_tools = {
            tool.get("name")
            for tool in (server.tools_cache or [])
            if isinstance(tool, dict)
        }
        if not isinstance(tool_raw, str) or not tool_raw.strip() or tool_raw not in cached_tools:
            issues.append(
                ValidationIssue(
                    "UNKNOWN_MCP_TOOL",
                    f"'{node.name}' references tool '{tool_raw or ''}' which is not cached on MCP server '{server.name}'",
                    node_id=node.id,
                )
            )

    if issues:
        raise WorkflowValidationError(issues)


@api.post("/workflows", status_code=201, tags=["workflows"])
def create_workflow(
    definition: dict[str, Any],
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict[str, Any]:
    workflow = parse_workflow(definition)
    _validate_workflow_references(workflow, db, user.id)
    record = WorkflowRecord(
        user_id=user.id,
        name=workflow.name,
        description=workflow.description,
        definition=workflow.model_dump(mode="json"),
        schema_version=workflow.schema_version,
        webhook_token=secrets.token_urlsafe(32),
    )
    db.add(record)
    try:
        db.commit()
        db.refresh(record)
    except SQLAlchemyError:
        db.rollback()
        logger.exception("Could not create workflow")
        raise HTTPException(status_code=503, detail="could not save workflow") from None
    return _public_workflow(record, include_definition=True)


@api.get("/workflows/{workflow_id}", tags=["workflows"])
def get_workflow(
    workflow_id: UUID,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict[str, Any]:
    record = db.scalar(
        select(WorkflowRecord).where(
            WorkflowRecord.id == workflow_id,
            WorkflowRecord.user_id == user.id,
        )
    )
    if record is None:
        raise HTTPException(status_code=404, detail="workflow not found")
    return _public_workflow(record, include_definition=True)


@api.put("/workflows/{workflow_id}", tags=["workflows"])
def update_workflow(
    workflow_id: UUID,
    payload: dict[str, Any],
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict[str, Any]:
    definition = dict(payload)
    version = definition.pop("version", None)
    if not isinstance(version, int) or isinstance(version, bool) or version < 1:
        raise HTTPException(status_code=422, detail="body must include a positive integer version")
    workflow = parse_workflow(definition)
    _validate_workflow_references(workflow, db, user.id)
    record = db.scalar(
        update(WorkflowRecord)
        .where(
            WorkflowRecord.id == workflow_id,
            WorkflowRecord.user_id == user.id,
            WorkflowRecord.version == version,
        )
        .values(
            name=workflow.name,
            description=workflow.description,
            definition=workflow.model_dump(mode="json"),
            schema_version=workflow.schema_version,
            version=WorkflowRecord.version + 1,
            updated_at=func.now(),
        )
        .returning(WorkflowRecord)
    )
    if record is None:
        exists = db.scalar(
            select(WorkflowRecord.id).where(
                WorkflowRecord.id == workflow_id,
                WorkflowRecord.user_id == user.id,
            )
        )
        if exists is None:
            raise HTTPException(status_code=404, detail="workflow not found")
        raise HTTPException(status_code=409, detail="workflow version is stale")
    db.commit()
    db.refresh(record)
    return _public_workflow(record, include_definition=True)


@api.delete("/workflows/{workflow_id}", status_code=204, tags=["workflows"])
def delete_workflow(
    workflow_id: UUID,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> Response:
    record = db.scalar(
        select(WorkflowRecord).where(
            WorkflowRecord.id == workflow_id,
            WorkflowRecord.user_id == user.id,
        )
    )
    if record is None:
        raise HTTPException(status_code=404, detail="workflow not found")
    db.delete(record)
    db.commit()
    return Response(status_code=204)


@api.patch("/workflows/{workflow_id}/active", tags=["workflows"])
def set_workflow_active(
    workflow_id: UUID,
    payload: ActiveRequest,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict[str, Any]:
    record = db.scalar(
        select(WorkflowRecord).where(
            WorkflowRecord.id == workflow_id,
            WorkflowRecord.user_id == user.id,
        )
    )
    if record is None:
        raise HTTPException(status_code=404, detail="workflow not found")
    record.is_active = payload.is_active
    db.commit()
    db.refresh(record)
    return _public_workflow(record, include_definition=True)


@api.post("/workflows/{workflow_id}/run", status_code=202, tags=["executions"])
def run_workflow(
    workflow_id: UUID,
    body: RunRequest | None = Body(default=None),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict[str, str]:
    workflow_record = db.scalar(
        select(WorkflowRecord).where(
            WorkflowRecord.id == workflow_id,
            WorkflowRecord.user_id == user.id,
        )
    )
    if workflow_record is None:
        raise HTTPException(status_code=404, detail="workflow not found")
    workflow = parse_workflow(workflow_record.definition)
    _validate_workflow_references(workflow, db, user.id)
    trigger = next(node for node in workflow.nodes if NODE_TYPE_SPECS[node.type].is_trigger)
    if trigger.type not in {NodeType.MANUAL_TRIGGER, NodeType.SCHEDULE}:
        raise HTTPException(status_code=422, detail="workflow does not have a manual or schedule trigger")
    if trigger.type == NodeType.MANUAL_TRIGGER:
        payload_data = body.data if body is not None and body.data is not None else trigger.params.get("sample_data", {})
        if not isinstance(payload_data, dict):
            raise HTTPException(status_code=422, detail="manual trigger data must be an object")
        trigger_payload = TriggerPayload(type=TriggerType.MANUAL, data=payload_data)
    else:
        sample = trigger.params.get("sample_data", {})
        extra = body.data if body is not None and body.data is not None else (sample if isinstance(sample, dict) else {})
        if not isinstance(extra, dict):
            raise HTTPException(status_code=422, detail="trigger data must be an object")
        trigger_payload = TriggerPayload(
            type=TriggerType.SCHEDULE,
            data={
                **extra,
                "scheduled_at": datetime.now(timezone.utc).isoformat(),
                "cron": trigger.params.get("cron", "*/5 * * * *"),
                "timezone": trigger.params.get("timezone", "UTC"),
            },
        )
    execution = ExecutionRecord(
        workflow_id=workflow_record.id,
        user_id=user.id,
        status="queued",
        trigger_type=trigger_payload.type.value,
        trigger_payload=trigger_payload.model_dump(mode="json"),
        definition_snapshot=workflow.model_dump(mode="json"),
    )
    db.add(execution)
    db.commit()
    db.refresh(execution)

    _enqueue_execution(db, execution, user.id)
    return {"execution_id": str(execution.id)}


@api.post("/workflows/test-step", tags=["executions"])
async def test_workflow_step(
    payload: TestStepRequest,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict[str, Any]:
    workflow = parse_workflow(payload.definition)
    node_ids = {node.id for node in workflow.nodes}
    if payload.node_id not in node_ids:
        raise WorkflowValidationError(
            [ValidationIssue("UNKNOWN_NODE", f"node '{payload.node_id}' does not exist", node_id=payload.node_id)]
        )
    _validate_workflow_references(workflow, db, user.id)

    trigger_node = next(node for node in workflow.nodes if NODE_TYPE_SPECS[node.type].is_trigger)
    if payload.trigger_data is not None:
        if trigger_node.type == NodeType.MANUAL_TRIGGER:
            trig_type = TriggerType.MANUAL
        elif trigger_node.type == NodeType.SCHEDULE:
            trig_type = TriggerType.SCHEDULE
        else:
            trig_type = TriggerType.WEBHOOK
        trigger_payload: TriggerPayload | None = TriggerPayload(type=trig_type, data=payload.trigger_data)
    else:
        trigger_payload = None

    initial_outputs: dict[str, dict[str, Envelope]] | None = None
    if payload.cached_outputs:
        initial_outputs = {}
        for nid, handles in payload.cached_outputs.items():
            if nid == payload.node_id or nid not in node_ids or not isinstance(handles, dict):
                continue
            parsed_handles: dict[str, Envelope] = {}
            for handle, raw_env in handles.items():
                try:
                    parsed_handles[handle] = Envelope.model_validate(raw_env)
                except Exception:
                    continue
            if parsed_handles:
                initial_outputs[nid] = parsed_handles

    try:
        run_result = await asyncio.wait_for(
            WorkflowEngine().run(
                workflow,
                trigger_payload,
                execution_id=f"test-{secrets.token_hex(6)}",
                workflow_id="draft",
                user_id=str(user.id),
                credentials=DatabaseCredentialStore(str(user.id)),
                stop_after_node_id=payload.node_id,
                initial_outputs=initial_outputs,
                use_pinned_data=payload.use_pinned_data,
            ),
            timeout=60,
        )
    except asyncio.TimeoutError:
        raise HTTPException(status_code=504, detail="step test timed out after 60s") from None

    return {
        "status": run_result.status.value,
        "target_node_id": payload.node_id,
        "node_statuses": {nid: status.value for nid, status in run_result.node_statuses.items()},
        "node_inputs": {nid: env.model_dump(mode="json") for nid, env in run_result.node_inputs.items()},
        "node_outputs": {
            nid: {handle: env.model_dump(mode="json") for handle, env in handles.items()}
            for nid, handles in run_result.outputs.items()
        },
        "node_errors": {
            nid: res.error.model_dump(mode="json")
            for nid, res in run_result.node_results.items()
            if res.status == "failed" and res.error is not None
        },
        "node_durations": dict(run_result.node_durations),
    }


def _enqueue_execution(db: Session, execution: ExecutionRecord, user_id: UUID) -> None:
    try:
        task = celery_app.send_task("app.worker.run_execution", args=[str(execution.id), str(user_id)])
        task_id = getattr(task, "id", None)
        if isinstance(task_id, str):
            execution.celery_task_id = task_id
            db.commit()
    except Exception:
        logger.exception("Could not enqueue execution %s", execution.id)
        execution.status = "failed"
        execution.error = {"code": "INTERNAL", "message": "execution could not be queued", "retryable": False, "details": {}}
        execution.finished_at = datetime.now(timezone.utc)
        db.commit()
        raise HTTPException(status_code=503, detail="execution could not be queued") from None


async def _read_bounded_body(request: Request, max_bytes: int) -> bytes:
    content_length = request.headers.get("content-length")
    if content_length is not None:
        try:
            if int(content_length) > max_bytes:
                raise HTTPException(
                    status_code=413,
                    detail={"code": "PAYLOAD_TOO_LARGE", "message": "webhook body exceeds 1 MB limit"},
                )
        except ValueError:
            pass
    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > max_bytes:
            raise HTTPException(
                status_code=413,
                detail={"code": "PAYLOAD_TOO_LARGE", "message": "webhook body exceeds 1 MB limit"},
            )
        chunks.append(chunk)
    return b"".join(chunks)


def _render_webhook_sync_response(execution: ExecutionRecord) -> Response:
    if execution.status in {"failed", "cancelled"}:
        return JSONResponse(
            content={
                "error": execution.error
                or {"code": "EXECUTION_FAILED", "message": f"execution {execution.status}"}
            },
            status_code=502,
        )
    resp = execution.webhook_response
    if not isinstance(resp, dict):
        return JSONResponse(
            content={
                "error": {
                    "code": "WEBHOOK_NO_RESPONSE",
                    "message": "workflow completed without producing a webhook response",
                }
            },
            status_code=502,
        )
    status_code = int(resp.get("status_code", 200))
    headers = {str(k): str(v) for k, v in (resp.get("headers") or {}).items()}
    if status_code in {204, 304}:
        return Response(status_code=status_code, headers=headers)
    body_val = resp.get("body")
    if isinstance(body_val, str):
        has_content_type = any(k.lower() == "content-type" for k in headers)
        return Response(
            content=body_val,
            status_code=status_code,
            headers=headers,
            media_type=None if has_content_type else "text/plain; charset=utf-8",
        )
    return JSONResponse(content=body_val, status_code=status_code, headers=headers)


async def _wait_for_execution_completion(
    db: Session,
    execution_id: UUID,
    timeout_seconds: int,
) -> ExecutionRecord | None:
    terminal_statuses = {"success", "failed", "cancelled"}
    deadline = time.monotonic() + timeout_seconds
    pubsub = None
    redis_client = None
    try:
        import redis.asyncio as aioredis

        redis_client = aioredis.from_url(REDIS_URL, socket_connect_timeout=1)
        pubsub = redis_client.pubsub()
        await pubsub.subscribe(f"flowbridge:exec:{execution_id}")
    except Exception:
        if pubsub is not None:
            try:
                await pubsub.aclose()
            except Exception:
                pass
        if redis_client is not None:
            try:
                await redis_client.aclose()
            except Exception:
                pass
        pubsub = None
        redis_client = None

    try:
        while True:
            expire = getattr(db, "expire_all", None)
            if callable(expire):
                expire()
            current = db.scalar(select(ExecutionRecord).where(ExecutionRecord.id == execution_id))
            if current is not None and current.status in terminal_statuses:
                return current
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            wait_slice = min(0.25, remaining)
            if pubsub is not None:
                try:
                    await asyncio.wait_for(
                        pubsub.get_message(ignore_subscribe_messages=True, timeout=wait_slice),
                        timeout=wait_slice + 0.05,
                    )
                except Exception:
                    await asyncio.sleep(wait_slice)
            else:
                await asyncio.sleep(wait_slice)
    finally:
        if pubsub is not None:
            try:
                await pubsub.aclose()
            except Exception:
                pass
        if redis_client is not None:
            try:
                await redis_client.aclose()
            except Exception:
                pass


@api.api_route("/hooks/{token}", methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"], status_code=202, tags=["triggers"])
async def webhook_trigger(token: str, request: Request, db: Session = Depends(get_db)) -> Response:
    workflow_record = db.scalar(select(WorkflowRecord).where(WorkflowRecord.webhook_token == token, WorkflowRecord.is_active.is_(True)))
    if workflow_record is None:
        raise HTTPException(status_code=404, detail="webhook not found")
    workflow = parse_workflow(workflow_record.definition)
    trigger = next(node for node in workflow.nodes if NODE_TYPE_SPECS[node.type].is_trigger)
    if trigger.type != NodeType.WEBHOOK:
        raise HTTPException(status_code=404, detail="webhook not found")
    allowed_method = trigger.params.get("http_method", "POST")
    if request.method != allowed_method:
        raise HTTPException(status_code=405, detail=f"webhook only accepts {allowed_method}", headers={"Allow": allowed_method})
    response_mode = trigger.params.get("response_mode", "on_received")
    raw_timeout = trigger.params.get("timeout_seconds", 30)
    try:
        sync_timeout = max(1, min(120, int(raw_timeout)))
    except (TypeError, ValueError):
        sync_timeout = 30

    raw_body = await _read_bounded_body(request, WEBHOOK_MAX_BODY_BYTES)
    if not raw_body:
        body_data: Any = {}
    else:
        try:
            body_data = json.loads(raw_body.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            body_data = raw_body.decode("utf-8", errors="replace")
    payload = TriggerPayload(type=TriggerType.WEBHOOK, data={
        "method": request.method,
        "headers": dict(request.headers),
        "query": dict(request.query_params),
        "body": body_data,
    })
    key = request.headers.get("Idempotency-Key")
    if key is not None and (not key.strip() or len(key) > 255):
        raise HTTPException(status_code=422, detail="Idempotency-Key must contain 1 to 255 characters")
    execution = ExecutionRecord(
        workflow_id=workflow_record.id,
        user_id=workflow_record.user_id,
        status="queued",
        trigger_type="webhook",
        trigger_payload=payload.model_dump(mode="json"),
        definition_snapshot=workflow.model_dump(mode="json"),
        idempotency_key=key,
    )
    db.add(execution)
    try:
        db.commit()
        db.refresh(execution)
    except IntegrityError:
        db.rollback()
        if key:
            existing = db.scalar(select(ExecutionRecord).where(ExecutionRecord.workflow_id == workflow_record.id, ExecutionRecord.idempotency_key == key))
            if existing is not None:
                if response_mode != "on_received":
                    if existing.status in {"success", "failed", "cancelled"}:
                        return _render_webhook_sync_response(existing)
                    finished_existing = await _wait_for_execution_completion(db, existing.id, sync_timeout)
                    if finished_existing is None:
                        return JSONResponse(
                            content={
                                "error": {
                                    "code": "WEBHOOK_TIMEOUT",
                                    "message": "workflow execution did not finish before webhook timeout",
                                }
                            },
                            status_code=504,
                        )
                    return _render_webhook_sync_response(finished_existing)
                return JSONResponse(content={"execution_id": str(existing.id)}, status_code=202)
        raise HTTPException(status_code=503, detail="could not queue webhook") from None
    _enqueue_execution(db, execution, workflow_record.user_id)

    if response_mode == "on_received":
        return JSONResponse(content={"execution_id": str(execution.id)}, status_code=202)

    finished = await _wait_for_execution_completion(db, execution.id, sync_timeout)
    if finished is None:
        return JSONResponse(
            content={
                "error": {
                    "code": "WEBHOOK_TIMEOUT",
                    "message": "workflow execution did not finish before webhook timeout",
                }
            },
            status_code=504,
        )
    return _render_webhook_sync_response(finished)


@api.post("/workflows/{workflow_id}/webhook-token/rotate", tags=["workflows"])
def rotate_webhook_token(workflow_id: UUID, db: Session = Depends(get_db), user: User = Depends(get_current_user)) -> dict[str, str]:
    record = db.scalar(select(WorkflowRecord).where(WorkflowRecord.id == workflow_id, WorkflowRecord.user_id == user.id))
    if record is None:
        raise HTTPException(status_code=404, detail="workflow not found")
    record.webhook_token = secrets.token_urlsafe(32)
    db.commit()
    return {"webhook_url": f"/api/hooks/{record.webhook_token}", "webhook_token": record.webhook_token}


@api.get("/credentials", tags=["credentials"])
def list_credentials(db: Session = Depends(get_db), user: User = Depends(get_current_user)) -> dict[str, list[dict[str, str]]]:
    records = db.scalars(select(CredentialRecord).where(CredentialRecord.user_id == user.id).order_by(CredentialRecord.name)).all()
    return {"items": [{"id": str(r.id), "name": r.name, "type": r.type} for r in records]}


@api.post("/credentials", status_code=201, tags=["credentials"])
def create_credential(payload: CredentialRequest, db: Session = Depends(get_db), user: User = Depends(get_current_user)) -> dict[str, str]:
    if not payload.name.strip():
        raise HTTPException(status_code=422, detail="credential name is required")
    if payload.type == "http_bearer":
        token = payload.data.get("token") or payload.data.get("bearer_token")
        if not isinstance(token, str) or not token.strip():
            raise HTTPException(status_code=422, detail="http_bearer credential requires a token")
    elif payload.type == "http_api_key":
        key = payload.data.get("key")
        value = payload.data.get("value")
        location = payload.data.get("location", "header")
        if not isinstance(key, str) or not key.strip() or not isinstance(value, str) or not value.strip():
            raise HTTPException(status_code=422, detail="http_api_key credential requires a key and value")
        if location not in {"header", "query"}:
            raise HTTPException(status_code=422, detail="http_api_key location must be header or query")
    elif payload.type == "http_basic":
        username = payload.data.get("username")
        password = payload.data.get("password")
        if not isinstance(username, str) or not username.strip() or not isinstance(password, str) or not password:
            raise HTTPException(status_code=422, detail="http_basic credential requires username and password")
    elif payload.type == "http_header":
        headers = payload.data.get("headers")
        if not isinstance(headers, dict) or not headers or not all(
            isinstance(key, str) and key.strip() and isinstance(value, str)
            for key, value in headers.items()
        ):
            raise HTTPException(status_code=422, detail="http_header credential requires a non-empty headers object")
    elif payload.type == "postgres":
        dsn = payload.data.get("dsn") or payload.data.get("connection_url")
        has_dsn = isinstance(dsn, str) and bool(dsn.strip())
        host = payload.data.get("host")
        db_name = payload.data.get("database") or payload.data.get("dbname")
        username = payload.data.get("user") or payload.data.get("username")
        has_fields = all(isinstance(v, str) and bool(v.strip()) for v in (host, db_name, username))
        if not has_dsn and not has_fields:
            raise HTTPException(
                status_code=422,
                detail="postgres credential requires a dsn or host, database, and user",
            )
    elif payload.type == "llm":
        api_key = payload.data.get("api_key")
        provider = payload.data.get("provider", "openai")
        base_url = payload.data.get("base_url")
        if not isinstance(api_key, str) or not api_key.strip():
            raise HTTPException(status_code=422, detail="llm credential requires an api_key")
        if provider not in {"openai", "anthropic", "openai_compatible"}:
            raise HTTPException(status_code=422, detail="llm provider must be openai, anthropic, or openai_compatible")
        if base_url is not None and base_url != "":
            parsed = urlsplit(str(base_url))
            if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password:
                raise HTTPException(status_code=422, detail="llm base_url must be a valid HTTP(S) URL")
    elif payload.type == "mcp_auth":
        token = payload.data.get("bearer_token")
        headers = payload.data.get("headers")
        has_token = isinstance(token, str) and bool(token.strip())
        has_headers = isinstance(headers, dict) and bool(headers) and all(
            isinstance(key, str) and key.strip() and isinstance(value, str)
            for key, value in headers.items()
        )
        if not has_token and not has_headers:
            raise HTTPException(
                status_code=422,
                detail="mcp_auth credential requires a bearer_token or headers",
            )
    record = CredentialRecord(user_id=user.id, name=payload.name.strip(), type=payload.type, data_encrypted=encrypt_credential(payload.data))
    db.add(record)
    try:
        db.commit()
        db.refresh(record)
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail="a credential with that name already exists") from None
    return {"id": str(record.id), "name": record.name, "type": record.type}


@api.delete("/credentials/{credential_id}", status_code=204, tags=["credentials"])
def delete_credential(credential_id: UUID, db: Session = Depends(get_db), user: User = Depends(get_current_user)) -> Response:
    record = db.scalar(select(CredentialRecord).where(CredentialRecord.id == credential_id, CredentialRecord.user_id == user.id))
    if record is None:
        raise HTTPException(status_code=404, detail="credential not found")
    db.delete(record)
    db.commit()
    return Response(status_code=204)


async def _discover_for_user(user_id: UUID, url: str, transport: str, credential_id: UUID | None) -> list[dict[str, Any]]:
    credential = None
    if credential_id is not None:
        with SessionLocal() as db:
            credential_record = db.scalar(select(CredentialRecord).where(
                CredentialRecord.id == credential_id,
                CredentialRecord.user_id == user_id,
                CredentialRecord.type == "mcp_auth",
            ))
        if credential_record is None:
            raise HTTPException(status_code=422, detail="MCP auth credential was not found")
        credential = await DatabaseCredentialStore(str(user_id)).get(str(credential_id))
    try:
        return await discover_tools({"url": url, "transport": transport}, credential)
    except HTTPException:
        raise
    except Exception as exc:
        logger.info("MCP discovery failed for user %s: %s", user_id, exc)
        raise HTTPException(status_code=502, detail="could not connect to MCP server or read its tools") from None


def _public_mcp_server(record: MCPServerRecord) -> dict[str, Any]:
    return {
        "id": str(record.id),
        "name": record.name,
        "transport": record.transport,
        "url": record.url,
        "credential_id": str(record.credential_id) if record.credential_id else None,
        "tools_cache": record.tools_cache or [],
        "tools_refreshed_at": record.tools_refreshed_at.isoformat() if record.tools_refreshed_at else None,
    }


@api.get("/mcp-servers", tags=["mcp"])
def list_mcp_servers(db: Session = Depends(get_db), user: User = Depends(get_current_user)) -> dict[str, list[dict[str, Any]]]:
    records = db.scalars(select(MCPServerRecord).where(MCPServerRecord.user_id == user.id).order_by(MCPServerRecord.name)).all()
    return {"items": [_public_mcp_server(record) for record in records]}


@api.post("/mcp-servers", status_code=201, tags=["mcp"])
async def create_mcp_server(payload: MCPServerRequest, db: Session = Depends(get_db), user: User = Depends(get_current_user)) -> dict[str, Any]:
    if not payload.name.strip():
        raise HTTPException(status_code=422, detail="MCP server name is required")
    tools = await _discover_for_user(user.id, payload.url, payload.transport, payload.credential_id)
    record = MCPServerRecord(
        user_id=user.id,
        name=payload.name.strip(),
        transport=payload.transport,
        url=payload.url,
        credential_id=payload.credential_id,
        tools_cache=tools,
        tools_refreshed_at=datetime.now(timezone.utc),
    )
    db.add(record)
    try:
        db.commit()
        db.refresh(record)
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail="an MCP server with that name already exists") from None
    return _public_mcp_server(record)


@api.delete("/mcp-servers/{server_id}", status_code=204, tags=["mcp"])
def delete_mcp_server(server_id: UUID, db: Session = Depends(get_db), user: User = Depends(get_current_user)) -> Response:
    record = db.scalar(select(MCPServerRecord).where(MCPServerRecord.id == server_id, MCPServerRecord.user_id == user.id))
    if record is None:
        raise HTTPException(status_code=404, detail="MCP server not found")
    db.delete(record)
    db.commit()
    return Response(status_code=204)


@api.post("/mcp-servers/{server_id}/refresh", tags=["mcp"])
async def refresh_mcp_server(server_id: UUID, db: Session = Depends(get_db), user: User = Depends(get_current_user)) -> dict[str, Any]:
    record = db.scalar(select(MCPServerRecord).where(MCPServerRecord.id == server_id, MCPServerRecord.user_id == user.id))
    if record is None:
        raise HTTPException(status_code=404, detail="MCP server not found")
    record.tools_cache = await _discover_for_user(user.id, record.url, record.transport, record.credential_id)
    record.tools_refreshed_at = datetime.now(timezone.utc)
    db.commit()
    db.refresh(record)
    return _public_mcp_server(record)


@api.get("/mcp-servers/{server_id}/tools", tags=["mcp"])
def list_mcp_server_tools(server_id: UUID, db: Session = Depends(get_db), user: User = Depends(get_current_user)) -> list[dict[str, Any]]:
    record = db.scalar(select(MCPServerRecord).where(MCPServerRecord.id == server_id, MCPServerRecord.user_id == user.id))
    if record is None:
        raise HTTPException(status_code=404, detail="MCP server not found")
    return record.tools_cache or []


@api.get("/workflows/{workflow_id}/executions", tags=["executions"])
def list_workflow_executions(
    workflow_id: UUID,
    limit: int = Query(default=50, ge=1, le=100),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict[str, Any]:
    owned_workflow = db.scalar(
        select(WorkflowRecord.id).where(
            WorkflowRecord.id == workflow_id,
            WorkflowRecord.user_id == user.id,
        )
    )
    if owned_workflow is None:
        raise HTTPException(status_code=404, detail="workflow not found")
    executions = db.scalars(
        select(ExecutionRecord)
        .where(
            ExecutionRecord.workflow_id == workflow_id,
            ExecutionRecord.user_id == user.id,
        )
        .order_by(ExecutionRecord.queued_at.desc())
        .limit(limit)
    ).all()
    return {"items": [_public_execution(execution) for execution in executions]}


@api.get("/executions/{execution_id}", tags=["executions"])
def get_execution(
    execution_id: UUID,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict[str, Any]:
    execution = db.scalar(
        select(ExecutionRecord).where(
            ExecutionRecord.id == execution_id,
            ExecutionRecord.user_id == user.id,
        )
    )
    if execution is None:
        raise HTTPException(status_code=404, detail="execution not found")
    node_runs = db.scalars(
        select(NodeRunRecord)
        .join(ExecutionRecord, NodeRunRecord.execution_id == ExecutionRecord.id)
        .where(
            NodeRunRecord.execution_id == execution.id,
            ExecutionRecord.user_id == user.id,
        )
        .order_by(NodeRunRecord.node_id, NodeRunRecord.attempt)
    ).all()
    result = _public_execution(execution)
    result["node_runs"] = [_public_node_run(node_run) for node_run in node_runs]
    return result


def _load_execution_snapshot(db: Session, execution_id: UUID, user_id: UUID) -> dict[str, Any] | None:
    expire = getattr(db, "expire_all", None)
    if callable(expire):
        expire()
    execution = db.scalar(
        select(ExecutionRecord).where(
            ExecutionRecord.id == execution_id,
            ExecutionRecord.user_id == user_id,
        )
    )
    if execution is None:
        return None
    node_runs = db.scalars(
        select(NodeRunRecord)
        .join(ExecutionRecord, NodeRunRecord.execution_id == ExecutionRecord.id)
        .where(
            NodeRunRecord.execution_id == execution.id,
            ExecutionRecord.user_id == user_id,
        )
        .order_by(NodeRunRecord.node_id, NodeRunRecord.attempt)
    ).all()
    snapshot = _public_execution(execution)
    snapshot["node_runs"] = [_public_node_run(node_run) for node_run in node_runs]
    return snapshot


@api.get("/executions/{execution_id}/stream", tags=["executions"])
async def stream_execution(
    execution_id: UUID,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> StreamingResponse:
    initial = _load_execution_snapshot(db, execution_id, user.id)
    if initial is None:
        raise HTTPException(status_code=404, detail="execution not found")

    async def event_generator():
        terminal_statuses = {"success", "failed", "cancelled"}
        last_payload = ""
        pubsub = None
        redis_client = None
        try:
            import redis.asyncio as aioredis

            redis_client = aioredis.from_url(REDIS_URL, socket_connect_timeout=1)
            pubsub = redis_client.pubsub()
            await pubsub.subscribe(f"flowbridge:exec:{execution_id}")
        except Exception:
            pubsub = None
            redis_client = None

        deadline = time.monotonic() + 300.0
        try:
            current_snapshot: dict[str, Any] | None = initial
            while current_snapshot is not None:
                encoded = json.dumps(current_snapshot)
                if encoded != last_payload:
                    last_payload = encoded
                    yield f"event: execution\ndata: {encoded}\n\n"
                if current_snapshot["status"] in terminal_statuses or time.monotonic() >= deadline:
                    break
                if pubsub is not None:
                    try:
                        await asyncio.wait_for(
                            pubsub.get_message(ignore_subscribe_messages=True, timeout=0.5),
                            timeout=0.55,
                        )
                    except Exception:
                        await asyncio.sleep(0.5)
                else:
                    await asyncio.sleep(0.5)
                current_snapshot = _load_execution_snapshot(db, execution_id, user.id)
        finally:
            if pubsub is not None:
                try:
                    await pubsub.aclose()
                except Exception:
                    pass
            if redis_client is not None:
                try:
                    await redis_client.aclose()
                except Exception:
                    pass

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@api.post("/executions/{execution_id}/cancel", tags=["executions"])
def cancel_execution(
    execution_id: UUID,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict[str, Any]:
    execution = db.scalar(
        select(ExecutionRecord).where(
            ExecutionRecord.id == execution_id,
            ExecutionRecord.user_id == user.id,
        )
    )
    if execution is None:
        raise HTTPException(status_code=404, detail="execution not found")
    if execution.status in {"success", "failed", "cancelled"}:
        raise HTTPException(status_code=409, detail="execution is already finished")

    now = datetime.now(timezone.utc)
    updated = db.scalar(
        update(ExecutionRecord)
        .where(
            ExecutionRecord.id == execution_id,
            ExecutionRecord.user_id == user.id,
            ExecutionRecord.status.in_(["queued", "running"]),
        )
        .values(status="cancelled", finished_at=now)
        .returning(ExecutionRecord)
    )
    if updated is None:
        raise HTTPException(status_code=409, detail="execution is already finished")
    db.commit()
    db.refresh(updated)

    task_id = updated.celery_task_id or str(updated.id)
    try:
        celery_app.control.revoke(task_id, terminate=True)
    except Exception:
        logger.debug("Could not revoke Celery task %s", task_id, exc_info=True)
    _notify_execution_finished(str(updated.id))
    return _public_execution(updated)


@api.post("/executions/{execution_id}/replay", status_code=202, tags=["executions"])
def replay_execution(
    execution_id: UUID,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict[str, str]:
    execution = db.scalar(
        select(ExecutionRecord).where(
            ExecutionRecord.id == execution_id,
            ExecutionRecord.user_id == user.id,
        )
    )
    if execution is None:
        raise HTTPException(status_code=404, detail="execution not found")
    workflow = parse_workflow(execution.definition_snapshot)
    _validate_workflow_references(workflow, db, user.id)
    replay = ExecutionRecord(
        workflow_id=execution.workflow_id,
        user_id=user.id,
        status="queued",
        trigger_type=execution.trigger_type,
        trigger_payload=execution.trigger_payload,
        definition_snapshot=execution.definition_snapshot,
    )
    db.add(replay)
    db.commit()
    db.refresh(replay)
    _enqueue_execution(db, replay, user.id)
    return {"execution_id": str(replay.id)}


def _public_execution(execution: ExecutionRecord) -> dict[str, Any]:
    return {
        "id": str(execution.id),
        "workflow_id": str(execution.workflow_id),
        "status": execution.status,
        "trigger_type": execution.trigger_type,
        "trigger_payload": execution.trigger_payload,
        "error": execution.error,
        "queued_at": execution.queued_at.isoformat(),
        "started_at": execution.started_at.isoformat() if execution.started_at else None,
        "finished_at": execution.finished_at.isoformat() if execution.finished_at else None,
    }


app.include_router(api)

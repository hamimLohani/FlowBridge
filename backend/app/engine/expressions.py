"""Safe expression rendering for workflow node parameters."""
from __future__ import annotations

import json
import re
from typing import Any

from app.contracts import ErrorCode
from app.nodes.base import NodeFailure

_EXPRESSION = re.compile(r"{{\s*(.*?)\s*}}")
_PATH = re.compile(r"[A-Za-z_][A-Za-z0-9_-]*(?:(?:\.[A-Za-z_][A-Za-z0-9_-]*)|(?:\[\d+\]))*")
_FILTER_CALL = re.compile(r"^([a-z_][a-z0-9_]*)(?:\((.*)\))?$", re.DOTALL)


def render_value(value: Any, scope: dict[str, Any]) -> Any:
    if isinstance(value, dict):
        return {key: render_value(child, scope) for key, child in value.items()}
    if isinstance(value, list):
        return [render_value(child, scope) for child in value]
    if not isinstance(value, str):
        return value

    matches = list(_EXPRESSION.finditer(value))
    if not matches:
        if "{{" in value or "}}" in value:
            raise _expression_failure("malformed expression")
        return value

    if len(matches) == 1 and matches[0].span() == (0, len(value)):
        return _resolve(matches[0].group(1), scope)

    pieces: list[str] = []
    cursor = 0
    for match in matches:
        pieces.append(value[cursor:match.start()])
        resolved = _resolve(match.group(1), scope)
        pieces.append("" if resolved is None else str(resolved))
        cursor = match.end()
    pieces.append(value[cursor:])
    rendered = "".join(pieces)
    if "{{" in rendered or "}}" in rendered:
        raise _expression_failure("malformed expression")
    return rendered


def _split_outside_quotes(text: str, delimiter: str) -> list[str]:
    parts: list[str] = []
    current: list[str] = []
    quote: str | None = None
    escaped = False
    for ch in text:
        if escaped:
            current.append(ch)
            escaped = False
            continue
        if ch == "\\" and quote is not None:
            current.append(ch)
            escaped = True
            continue
        if ch in {"'", '"'}:
            if quote is None:
                quote = ch
            elif quote == ch:
                quote = None
            current.append(ch)
            continue
        if ch == delimiter and quote is None:
            parts.append("".join(current))
            current = []
            continue
        current.append(ch)
    if quote is not None:
        raise _expression_failure("unterminated string literal in expression")
    parts.append("".join(current))
    return parts


def _parse_literal(raw: str) -> Any:
    token = raw.strip()
    if not token:
        raise _expression_failure("empty filter argument")
    if len(token) >= 2 and token[0] == token[-1] and token[0] in {'"', "'"}:
        if token[0] == '"':
            try:
                return json.loads(token)
            except json.JSONDecodeError as exc:
                raise _expression_failure(f"invalid string literal {token}") from exc
        inner = token[1:-1]
        return bytes(inner, "utf-8").decode("unicode_escape")
    if token in {"true", "True"}:
        return True
    if token in {"false", "False"}:
        return False
    if token in {"null", "None"}:
        return None
    try:
        return int(token)
    except ValueError:
        pass
    try:
        return float(token)
    except ValueError as exc:
        raise _expression_failure(f"unsupported filter argument '{token}'") from exc


def _resolve_path(path: str, scope: dict[str, Any]) -> Any:
    if not _PATH.fullmatch(path):
        raise _expression_failure(f"invalid expression path '{path}'")

    tokens: list[str | int] = []
    for match in re.finditer(r"[A-Za-z_][A-Za-z0-9_-]*|\[(\d+)\]", path):
        token = match.group()
        tokens.append(int(token[1:-1]) if token.startswith("[") else token)

    if not tokens or tokens[0] not in scope:
        raise _expression_failure(f"unknown expression root in '{path}'")
    current: Any = scope[tokens[0]]
    for token in tokens[1:]:
        if current is None:
            return None
        if isinstance(token, int):
            if not isinstance(current, list):
                return None
            current = current[token] if token < len(current) else None
        elif isinstance(current, dict):
            current = current.get(token)
        else:
            return None
    return current


def _apply_filter(value: Any, filter_expr: str) -> Any:
    match = _FILTER_CALL.fullmatch(filter_expr.strip())
    if not match:
        raise _expression_failure(f"invalid filter '{filter_expr}'")
    name = match.group(1)
    raw_args = match.group(2)
    args = [_parse_literal(arg) for arg in _split_outside_quotes(raw_args, ",")] if raw_args and raw_args.strip() else []

    if name == "default":
        if len(args) != 1:
            raise _expression_failure("default() requires 1 argument")
        return args[0] if value is None or value == "" else value
    if name in {"lower", "upper", "trim", "strip"}:
        if args:
            raise _expression_failure(f"{name}() takes no arguments")
        text = "" if value is None else str(value)
        if name == "lower":
            return text.lower()
        if name == "upper":
            return text.upper()
        return text.strip()
    if name in {"len", "length"}:
        if args:
            raise _expression_failure(f"{name}() takes no arguments")
        if value is None:
            return 0
        if not isinstance(value, (str, list, dict)):
            raise _expression_failure(f"{name}() requires a string, list, or object")
        return len(value)
    if name == "int":
        if args:
            raise _expression_failure("int() takes no arguments")
        try:
            return int(value)
        except (TypeError, ValueError) as exc:
            raise _expression_failure(f"cannot convert {value!r} to int") from exc
    if name == "float":
        if args:
            raise _expression_failure("float() takes no arguments")
        try:
            return float(value)
        except (TypeError, ValueError) as exc:
            raise _expression_failure(f"cannot convert {value!r} to float") from exc
    if name == "str":
        if args:
            raise _expression_failure("str() takes no arguments")
        return "" if value is None else str(value)
    if name == "bool":
        if args:
            raise _expression_failure("bool() takes no arguments")
        return bool(value)
    if name == "round":
        if len(args) > 1:
            raise _expression_failure("round() takes at most 1 argument")
        digits = args[0] if args else 0
        if not isinstance(digits, int) or isinstance(digits, bool):
            raise _expression_failure("round() digits must be an integer")
        try:
            return round(float(value), digits)
        except (TypeError, ValueError) as exc:
            raise _expression_failure(f"cannot round {value!r}") from exc
    if name == "json":
        if args:
            raise _expression_failure("json() takes no arguments")
        try:
            return json.dumps(value)
        except TypeError as exc:
            raise _expression_failure("value is not JSON serializable") from exc
    if name == "parse_json":
        if args:
            raise _expression_failure("parse_json() takes no arguments")
        if not isinstance(value, str):
            raise _expression_failure("parse_json() requires a JSON string")
        try:
            return json.loads(value)
        except json.JSONDecodeError as exc:
            raise _expression_failure("parse_json() input is not valid JSON") from exc
    if name in {"keys", "values"}:
        if args:
            raise _expression_failure(f"{name}() takes no arguments")
        if value is None:
            return []
        if not isinstance(value, dict):
            raise _expression_failure(f"{name}() requires an object")
        return list(value.keys()) if name == "keys" else list(value.values())
    if name in {"first", "last"}:
        if args:
            raise _expression_failure(f"{name}() takes no arguments")
        if value is None or value == []:
            return None
        if not isinstance(value, list):
            raise _expression_failure(f"{name}() requires an array")
        return value[0] if name == "first" else value[-1]
    if name == "join":
        if len(args) > 1:
            raise _expression_failure("join() takes at most 1 argument")
        sep = str(args[0]) if args else ","
        if value is None:
            return ""
        if not isinstance(value, list):
            raise _expression_failure("join() requires an array")
        return sep.join("" if item is None else str(item) for item in value)
    if name == "split":
        if len(args) > 1:
            raise _expression_failure("split() takes at most 1 argument")
        sep = str(args[0]) if args else ","
        if value is None:
            return []
        return str(value).split(sep)
    if name == "replace":
        if len(args) != 2:
            raise _expression_failure("replace() requires 2 arguments")
        if value is None:
            return ""
        return str(value).replace(str(args[0]), str(args[1]))

    raise _expression_failure(f"unknown expression filter '{name}'")


def _resolve(expression: str, scope: dict[str, Any]) -> Any:
    segments = _split_outside_quotes(expression, "|")
    path = segments[0].strip()
    current = _resolve_path(path, scope)
    for filter_expr in segments[1:]:
        current = _apply_filter(current, filter_expr)
    return current


def _expression_failure(message: str) -> NodeFailure:
    return NodeFailure(ErrorCode.EXPRESSION_ERROR, message)

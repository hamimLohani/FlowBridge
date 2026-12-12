"""AST-validated, loop-bounded Python sandbox for the Code node."""
from __future__ import annotations

import ast
import json
import math
import re
import textwrap
from typing import Any

from app.contracts import ErrorCode
from app.nodes.base import NodeFailure

MAX_SANDBOX_STEPS = 100_000
MAX_RANGE_ITEMS = 100_000

_FORBIDDEN_ATTRS = frozenset({
    "gi_frame", "gi_code", "gi_yieldfrom",
    "cr_frame", "cr_code", "cr_await",
    "ag_frame", "ag_code", "ag_await",
    "f_back", "f_globals", "f_locals", "f_builtins",
    "func_globals", "func_code", "mro", "subclasses",
})

_DISALLOWED_NODES = (
    ast.Import,
    ast.ImportFrom,
    ast.Global,
    ast.Nonlocal,
    ast.ClassDef,
    ast.AsyncFunctionDef,
    ast.AsyncFor,
    ast.AsyncWith,
    ast.With,
)


class _SafeNamespace:
    def __init__(self, **entries: Any) -> None:
        for key, value in entries.items():
            object.__setattr__(self, key, value)

    def __setattr__(self, _name: str, _value: Any) -> None:
        raise AttributeError("read-only helper")


def _safe_range(*args: int) -> range:
    r = range(*args)
    if len(r) > MAX_RANGE_ITEMS:
        raise ValueError(f"range exceeds {MAX_RANGE_ITEMS} item limit")
    return r


class _SandboxValidator(ast.NodeVisitor):
    def generic_visit(self, node: ast.AST) -> None:
        if isinstance(node, _DISALLOWED_NODES):
            raise NodeFailure(
                ErrorCode.NODE_ERROR,
                f"disallowed Python syntax in Code node: {type(node).__name__}",
            )
        super().generic_visit(node)

    def visit_Name(self, node: ast.Name) -> None:
        if node.id.startswith("__") and node.id != "__flowbridge_fn__":
            raise NodeFailure(ErrorCode.NODE_ERROR, f"disallowed identifier '{node.id}' in Code node")
        self.generic_visit(node)

    def visit_Attribute(self, node: ast.Attribute) -> None:
        if node.attr.startswith("_") or node.attr in _FORBIDDEN_ATTRS:
            raise NodeFailure(ErrorCode.NODE_ERROR, f"disallowed attribute access '.{node.attr}' in Code node")
        self.generic_visit(node)

    def visit_Delete(self, node: ast.Delete) -> None:
        for target in node.targets:
            if not isinstance(target, ast.Subscript):
                raise NodeFailure(ErrorCode.NODE_ERROR, "del is only permitted on dict/list subscripts")
        self.generic_visit(node)


class _LoopGuardTransformer(ast.NodeTransformer):
    def _tick_stmt(self) -> ast.Expr:
        return ast.Expr(value=ast.Call(func=ast.Name(id="__tick__", ctx=ast.Load()), args=[], keywords=[]))

    def visit_For(self, node: ast.For) -> ast.AST:
        self.generic_visit(node)
        node.body.insert(0, self._tick_stmt())
        return node

    def visit_While(self, node: ast.While) -> ast.AST:
        self.generic_visit(node)
        node.body.insert(0, self._tick_stmt())
        return node


def run_sandboxed_code(
    code: str,
    *,
    items: list[dict[str, Any]],
    item: dict[str, Any],
    trigger: dict[str, Any],
) -> list[dict[str, Any]]:
    body = textwrap.indent(code.strip() or "return items", "    ")
    source = f"def __flowbridge_fn__(items, item, trigger):\n{body}\n"
    try:
        tree = ast.parse(source, mode="exec")
    except SyntaxError as exc:
        raise NodeFailure(ErrorCode.VALIDATION_ERROR, f"Python syntax error in Code node: {exc.msg}") from exc

    _SandboxValidator().visit(tree)
    tree = _LoopGuardTransformer().visit(tree)
    ast.fix_missing_locations(tree)

    steps = 0

    def __tick__() -> None:
        nonlocal steps
        steps += 1
        if steps > MAX_SANDBOX_STEPS:
            raise NodeFailure(ErrorCode.NODE_ERROR, f"Code node exceeded {MAX_SANDBOX_STEPS} loop iterations")

    safe_builtins: dict[str, Any] = {
        "abs": abs,
        "all": all,
        "any": any,
        "bool": bool,
        "dict": dict,
        "enumerate": enumerate,
        "filter": filter,
        "float": float,
        "int": int,
        "isinstance": isinstance,
        "len": len,
        "list": list,
        "map": map,
        "max": max,
        "min": min,
        "range": _safe_range,
        "round": round,
        "set": set,
        "sorted": sorted,
        "str": str,
        "sum": sum,
        "tuple": tuple,
        "zip": zip,
        "ValueError": ValueError,
        "KeyError": KeyError,
        "TypeError": TypeError,
    }
    env: dict[str, Any] = {
        "__builtins__": safe_builtins,
        "__tick__": __tick__,
        "json": _SafeNamespace(loads=json.loads, dumps=json.dumps),
        "math": _SafeNamespace(floor=math.floor, ceil=math.ceil, sqrt=math.sqrt, fabs=math.fabs),
        "re": _SafeNamespace(match=re.match, search=re.search, findall=re.findall, sub=re.sub),
    }

    compiled = compile(tree, "<flowbridge-code>", "exec")
    exec(compiled, env, env)  # noqa: S102 — AST-validated, restricted builtins, loop-bounded
    fn = env["__flowbridge_fn__"]
    try:
        output = fn(items, item, trigger)
    except NodeFailure:
        raise
    except Exception as exc:
        raise NodeFailure(ErrorCode.NODE_ERROR, f"Code node raised {type(exc).__name__}: {exc}") from exc

    if isinstance(output, dict):
        normalized = [output]
    elif isinstance(output, list) and all(isinstance(row, dict) for row in output):
        normalized = output
    else:
        raise NodeFailure(
            ErrorCode.NODE_ERROR,
            "Code node must return a dict or a list of dicts",
        )

    try:
        return json.loads(json.dumps(normalized))
    except TypeError as exc:
        raise NodeFailure(ErrorCode.NODE_ERROR, f"Code node returned non-JSON value: {exc}") from exc

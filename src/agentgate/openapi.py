"""Turn an OpenAPI 3.x document into agent-callable tool definitions.

Each operation becomes one tool. Its input schema is a flat JSON object: path, query and
header parameters are top-level properties, and a JSON request body goes under ``body``.
Flat inputs are easier for models to fill in correctly than a nested
``{"path": ..., "query": ...}`` envelope.
"""

from __future__ import annotations

import copy
import json
import re
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any

import yaml

HTTP_METHODS = ("get", "put", "post", "delete", "patch", "head", "options")

# Headers the gateway owns. They are never exposed to the agent as tool inputs.
RESERVED_HEADERS = {"authorization", "cookie", "x-api-key", "proxy-authorization"}


class Risk(StrEnum):
    """How much damage a call can do. Policy decisions key off this."""

    READ = "read"
    WRITE = "write"
    DESTRUCTIVE = "destructive"

    @classmethod
    def for_method(cls, method: str) -> Risk:
        method = method.lower()
        if method in ("get", "head", "options"):
            return cls.READ
        if method == "delete":
            return cls.DESTRUCTIVE
        return cls.WRITE


IDEMPOTENT_METHODS = frozenset({"get", "head", "options", "put", "delete"})


@dataclass(frozen=True)
class Param:
    name: str
    location: str  # "path" | "query" | "header"
    required: bool
    schema: dict[str, Any]


@dataclass(frozen=True)
class Operation:
    """One OpenAPI operation, ready to be exposed as a tool."""

    name: str
    method: str
    path: str
    description: str
    risk: Risk
    params: tuple[Param, ...] = ()
    body_schema: dict[str, Any] | None = None
    body_required: bool = False
    input_schema: dict[str, Any] = field(default_factory=dict)

    @property
    def idempotent(self) -> bool:
        return self.method in IDEMPOTENT_METHODS


class SpecError(ValueError):
    pass


def load_spec(source: str | Path) -> dict[str, Any]:
    """Load an OpenAPI document from a JSON or YAML file."""
    text = Path(source).read_text(encoding="utf-8")
    try:
        doc = json.loads(text)
    except json.JSONDecodeError:
        doc = yaml.safe_load(text)
    if not isinstance(doc, dict) or "paths" not in doc:
        raise SpecError(f"{source} is not an OpenAPI document (no 'paths')")
    if not str(doc.get("openapi", "")).startswith("3"):
        raise SpecError("only OpenAPI 3.x documents are supported")
    return doc


def _resolve(doc: dict[str, Any], node: Any, seen: frozenset[str] = frozenset()) -> Any:
    """Inline local ``$ref``s. Recursive references are cut off rather than expanded forever."""
    if isinstance(node, dict):
        ref = node.get("$ref")
        if isinstance(ref, str):
            if not ref.startswith("#/"):
                raise SpecError(f"only local $refs are supported, got {ref!r}")
            if ref in seen:
                return {"type": "object", "description": f"(recursive reference to {ref})"}
            target: Any = doc
            for part in ref[2:].split("/"):
                part = part.replace("~1", "/").replace("~0", "~")
                try:
                    target = target[part]
                except (KeyError, TypeError) as exc:
                    raise SpecError(f"unresolvable $ref {ref!r}") from exc
            return _resolve(doc, copy.deepcopy(target), seen | {ref})
        return {k: _resolve(doc, v, seen) for k, v in node.items()}
    if isinstance(node, list):
        return [_resolve(doc, v, seen) for v in node]
    return node


def _snake(text: str) -> str:
    text = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", text)
    text = re.sub(r"[^0-9a-zA-Z]+", "_", text)
    return text.strip("_").lower()


def tool_name(method: str, path: str, operation_id: str | None) -> str:
    if operation_id:
        return _snake(operation_id)
    return _snake(f"{method}_{path.replace('{', '').replace('}', '')}")


def _param_schema(param: dict[str, Any]) -> dict[str, Any]:
    schema = dict(param.get("schema") or {"type": "string"})
    if param.get("description") and "description" not in schema:
        schema["description"] = param["description"]
    return schema


def parse_operations(doc: dict[str, Any]) -> list[Operation]:
    """Parse every operation in ``doc``. Tool names are guaranteed unique."""
    ops: list[Operation] = []
    names: set[str] = set()
    for path, item in (doc.get("paths") or {}).items():
        item = _resolve(doc, item)
        shared = item.get("parameters", [])
        for method in HTTP_METHODS:
            raw = item.get(method)
            if raw is None:
                continue
            op = _build_operation(doc, path, method, raw, shared)
            if op.name in names:
                raise SpecError(f"duplicate tool name {op.name!r}; set unique operationIds")
            names.add(op.name)
            ops.append(op)
    return ops


def _build_operation(
    doc: dict[str, Any], path: str, method: str, raw: dict[str, Any], shared: list[Any]
) -> Operation:
    raw = _resolve(doc, raw)
    # Operation-level parameters override path-level ones with the same (name, in).
    merged: dict[tuple[str, str], dict[str, Any]] = {}
    for p in [*shared, *raw.get("parameters", [])]:
        merged[(p["name"], p["in"])] = p

    params: list[Param] = []
    properties: dict[str, Any] = {}
    required: list[str] = []
    for (name, location), p in merged.items():
        if location == "cookie":
            continue
        if location == "header" and name.lower() in RESERVED_HEADERS:
            continue
        is_required = bool(p.get("required")) or location == "path"
        params.append(Param(name, location, is_required, _param_schema(p)))
        properties[name] = _param_schema(p)
        if is_required:
            required.append(name)

    body_schema = None
    body_required = False
    body = raw.get("requestBody")
    if body:
        content = body.get("content", {})
        media = content.get("application/json") or next(iter(content.values()), None)
        if media is not None:
            body_schema = media.get("schema") or {"type": "object"}
            body_required = bool(body.get("required"))
            if "body" in properties:
                raise SpecError(f"{method.upper()} {path}: a parameter is named 'body'")
            properties["body"] = body_schema
            if body_required:
                required.append("body")

    risk_override = raw.get("x-agentgate-risk")
    risk = Risk(risk_override) if risk_override else Risk.for_method(method)

    summary = raw.get("summary") or ""
    details = raw.get("description") or ""
    description = (
        f"{summary}\n\n{details}".strip() if details and details != summary else summary
    ) or f"{method.upper()} {path}"

    input_schema: dict[str, Any] = {
        "type": "object",
        "properties": properties,
        "additionalProperties": False,
    }
    if required:
        input_schema["required"] = required

    return Operation(
        name=tool_name(method, path, raw.get("operationId")),
        method=method,
        path=path,
        description=description,
        risk=risk,
        params=tuple(params),
        body_schema=body_schema,
        body_required=body_required,
        input_schema=input_schema,
    )

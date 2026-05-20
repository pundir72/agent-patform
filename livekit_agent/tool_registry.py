"""
Production tool execution primitives.

This module is dependency-free and reusable across voice, IVR, chat, and future
agent runtimes. It validates payloads, derives idempotency keys, and tracks
in-session execution state before any external side effect is attempted.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json
from typing import Any


@dataclass
class ToolSpec:
    name: str
    required: list[str] = field(default_factory=list)
    idempotency_fields: list[str] = field(default_factory=list)


@dataclass
class ToolCheck:
    allowed: bool
    idempotency_key: str
    reason: str = ""
    missing: list[str] = field(default_factory=list)


def required_fields_from_schema(schema: dict | None) -> list[str]:
    if not isinstance(schema, dict):
        return []
    required = schema.get("required")
    if isinstance(required, list):
        return [str(item).strip() for item in required if str(item or "").strip()]
    return []


def make_tool_spec(name: str, parameters_schema: dict | None, idempotency_fields: list[str] | None = None) -> ToolSpec:
    required = required_fields_from_schema(parameters_schema)
    return ToolSpec(
        name=str(name or "").strip(),
        required=required,
        idempotency_fields=[str(f).strip() for f in (idempotency_fields or []) if str(f or "").strip()],
    )


def validate_payload(spec: ToolSpec, payload: dict[str, Any]) -> list[str]:
    missing: list[str] = []
    for key in spec.required:
        value = payload.get(key)
        if value is None or value == "":
            missing.append(key)
    return missing


def _stable_payload_subset(payload: dict[str, Any], keys: list[str]) -> dict[str, Any]:
    if keys:
        return {key: payload.get(key) for key in keys if key in payload}
    ignored = {"room_name", "tool_name"}
    return {key: payload.get(key) for key in sorted(payload.keys()) if key not in ignored}


def make_idempotency_key(call_id: str, spec: ToolSpec, payload: dict[str, Any]) -> str:
    subset = _stable_payload_subset(payload, spec.idempotency_fields)
    serialized = json.dumps(subset, sort_keys=True, ensure_ascii=False, default=str)
    digest = hashlib.sha256(serialized.encode("utf-8")).hexdigest()[:16]
    return ":".join(part for part in (str(call_id or "unknown"), spec.name, digest) if part)


def check_tool_execution(
    *,
    spec: ToolSpec,
    payload: dict[str, Any],
    call_id: str,
    executed_keys: set[str],
) -> ToolCheck:
    missing = validate_payload(spec, payload)
    key = make_idempotency_key(call_id, spec, payload)
    if missing:
        return ToolCheck(False, key, reason="missing_payload_fields:" + ",".join(missing), missing=missing)
    if key in executed_keys:
        return ToolCheck(False, key, reason="duplicate_idempotency_key")
    return ToolCheck(True, key)


def mark_tool_executed(executed_keys: set[str], idempotency_key: str) -> None:
    if idempotency_key:
        executed_keys.add(idempotency_key)


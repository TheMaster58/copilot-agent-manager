"""Strict JSON Schema for structured output.

Model providers behind Copilot accept a response schema only in "strict" form: every
object sets ``additionalProperties: false`` and lists all its properties in
``required``. Optional properties therefore become required-but-nullable, and
:func:`strip_optional_nulls` removes those nulls again before validation against the
original schema.
"""

from __future__ import annotations

import copy
from typing import Any

UNSUPPORTED_KEYS = ("default", "examples", "format", "pattern", "minLength", "maxLength", "minimum", "maximum",
                    "exclusiveMinimum", "exclusiveMaximum", "multipleOf", "minItems", "maxItems", "uniqueItems")  # fmt: skip


def _nullable(prop: dict[str, Any]) -> dict[str, Any]:
    if "$ref" in prop:
        return {"anyOf": [prop, {"type": "null"}]}
    if "anyOf" in prop:
        if not any(p.get("type") == "null" for p in prop["anyOf"] if isinstance(p, dict)):
            return {**prop, "anyOf": [*prop["anyOf"], {"type": "null"}]}
        return prop
    t = prop.get("type")
    if isinstance(t, list):
        return prop if "null" in t else {**prop, "type": [*t, "null"]}
    if isinstance(t, str):
        return prop if t == "null" else {**prop, "type": [t, "null"]}
    return {"anyOf": [prop, {"type": "null"}]}


def _strict(node: Any) -> Any:
    if isinstance(node, list):
        return [_strict(n) for n in node]
    if not isinstance(node, dict):
        return node
    out = {k: _strict(v) for k, v in node.items() if k not in UNSUPPORTED_KEYS}
    is_object = out.get("type") == "object" or (isinstance(out.get("type"), list) and "object" in out["type"])
    if is_object or "properties" in out:
        props: dict[str, Any] = out.get("properties", {})
        required = set(node.get("required", []))
        out["properties"] = {k: (v if k in required else _nullable(v)) for k, v in props.items()}
        out["required"] = list(props)
        out["additionalProperties"] = False
    return out


def to_strict_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """Return a strict copy of ``schema`` (the input is not changed)."""
    strict = _strict(copy.deepcopy(schema))
    assert isinstance(strict, dict)
    if "type" not in strict and "properties" not in strict and "$ref" not in strict and "anyOf" not in strict:
        strict = {"type": "object", **strict, "additionalProperties": False}
    return strict


def _resolve(node: dict[str, Any], root: dict[str, Any]) -> dict[str, Any]:
    ref = node.get("$ref")
    if isinstance(ref, str) and ref.startswith("#/"):
        target: Any = root
        for part in ref[2:].split("/"):
            target = target.get(part, {}) if isinstance(target, dict) else {}
        return target if isinstance(target, dict) else {}
    return node


def strip_optional_nulls(data: Any, schema: dict[str, Any], root: dict[str, Any] | None = None) -> Any:
    """Drop ``null`` values of properties the original schema did not require."""
    root = root or schema
    node = _resolve(schema, root)
    if isinstance(data, dict):
        props = node.get("properties", {})
        required = set(node.get("required", []))
        out = {}
        for k, v in data.items():
            if v is None and k in props and k not in required:
                continue
            sub = props.get(k)
            out[k] = strip_optional_nulls(v, sub, root) if isinstance(sub, dict) else v
        return out
    if isinstance(data, list):
        items = node.get("items")
        return [strip_optional_nulls(v, items, root) if isinstance(items, dict) else v for v in data]
    for key in ("anyOf", "oneOf"):
        for option in node.get(key, []) if isinstance(node.get(key), list) else []:
            if isinstance(option, dict) and option.get("type") != "null" and data is not None:
                return strip_optional_nulls(data, option, root)
    return data

"""OpenAPI document tuned for generated frontend clients.

- Every operation gets a stable ``operationId`` of ``<tag>_<function name>`` (for example
  ``health_readiness``), so generated client method names do not change when a path does.
- FastAPI documents request validation failures as ``HTTPValidationError``; cam returns a
  problem+json body instead, so those 422 responses are rewritten to the ``Problem`` schema.
"""

from __future__ import annotations

from typing import Any

from fastapi import FastAPI
from fastapi.openapi.utils import get_openapi
from fastapi.routing import APIRoute

from cam_server.problems import PROBLEM_MEDIA_TYPE, Problem

PROBLEM_REF = {"$ref": "#/components/schemas/Problem"}


def operation_id(route: APIRoute) -> str:
    return f"{route.tags[0]}_{route.name}" if route.tags else route.name


def problem_responses(*statuses: int) -> dict[int | str, dict[str, Any]]:
    """``responses=`` entries for routes that can fail with these statuses."""
    return {s: {"model": Problem, "content": {PROBLEM_MEDIA_TYPE: {}}} for s in statuses}


def _rewrite_problem_responses(schema: dict[str, Any]) -> None:
    for path_item in schema.get("paths", {}).values():
        for op in path_item.values():
            if not isinstance(op, dict):
                continue
            for code, resp in op.get("responses", {}).items():
                content = resp.get("content", {})
                if code == "422":
                    resp["description"] = "Invalid request"
                    resp["content"] = {PROBLEM_MEDIA_TYPE: {"schema": PROBLEM_REF}}
                elif PROBLEM_MEDIA_TYPE in content:
                    # FastAPI files a response model under application/json; problems are problem+json only.
                    resp["content"] = {PROBLEM_MEDIA_TYPE: {"schema": PROBLEM_REF}}
    comps = schema.get("components", {}).get("schemas", {})
    text = repr(schema.get("paths", {}))
    for name in ("HTTPValidationError", "ValidationError"):
        if name in comps and f"#/components/schemas/{name}" not in text:
            del comps[name]


def install_openapi(app: FastAPI) -> None:
    def build() -> dict[str, Any]:
        if app.openapi_schema is not None:
            return app.openapi_schema
        schema = get_openapi(
            title=app.title,
            version=app.version,
            description=app.description,
            routes=app.routes,
            tags=app.openapi_tags,
        )
        comps = schema.setdefault("components", {}).setdefault("schemas", {})
        problem = Problem.model_json_schema(ref_template="#/components/schemas/{model}")
        for name, sub in problem.pop("$defs", {}).items():
            comps.setdefault(name, sub)
        comps["Problem"] = problem
        _rewrite_problem_responses(schema)
        app.openapi_schema = schema
        return schema

    app.openapi = build  # type: ignore[method-assign]

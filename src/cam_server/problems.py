"""Errors as RFC 9457 problem details (``application/problem+json``).

Every error the API returns has the same shape, so a frontend can handle them in one place:
``type`` says what went wrong (switch on it), ``title`` is a short summary, ``detail`` explains
this occurrence, and ``request_id`` matches the ``X-Request-ID`` response header and the logs.

cam's own exceptions map to fixed ``type`` values (``urn:cam:problem:<code>``); plain HTTP
errors such as an unknown path use ``about:blank``.
"""

from __future__ import annotations

import logging
from http import HTTPStatus
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from starlette.exceptions import HTTPException as StarletteHTTPException

from cam.errors import (
    AlreadyExistsError,
    CamError,
    CredentialError,
    DiscoveryError,
    ImmutableVersionError,
    InvalidRefError,
    NotAuthorizedError,
    NotFoundError,
    SchemaOutOfDateError,
    ValidationFailedError,
)
from cam.pipeline.engine import LeaseLostError, RunBusyError

log = logging.getLogger("cam_server")

PROBLEM_MEDIA_TYPE = "application/problem+json"
TYPE_PREFIX = "urn:cam:problem:"


class ProblemError(BaseModel):
    """One reason a request was refused."""

    message: str
    loc: list[str | int] | None = Field(
        default=None, description="Where in the request, e.g. ['body', 'name'] or ['query', 'limit']"
    )
    type: str | None = Field(default=None, description="Machine-readable reason, e.g. 'missing'")


class Problem(BaseModel):
    """An RFC 9457 problem details object."""

    model_config = ConfigDict(extra="allow")

    type: str = Field(default="about:blank", description="Identifies the kind of problem; switch on this")
    title: str
    status: int
    detail: str | None = None
    instance: str | None = Field(default=None, description="The request path")
    request_id: str | None = None
    errors: list[ProblemError] | None = None


class ProblemResponse(JSONResponse):
    media_type = PROBLEM_MEDIA_TYPE


# First match wins, so subclasses come before CamError.
CAM_ERROR_MAP: list[tuple[type[CamError], HTTPStatus, str, str]] = [
    (NotFoundError, HTTPStatus.NOT_FOUND, "not-found", "Not found"),
    (AlreadyExistsError, HTTPStatus.CONFLICT, "already-exists", "Already exists"),
    (ImmutableVersionError, HTTPStatus.CONFLICT, "immutable-version", "Version can no longer change"),
    (ValidationFailedError, HTTPStatus.UNPROCESSABLE_ENTITY, "validation-failed", "Validation failed"),
    (InvalidRefError, HTTPStatus.BAD_REQUEST, "invalid-reference", "Invalid reference"),
    (NotAuthorizedError, HTTPStatus.FORBIDDEN, "forbidden", "Not allowed"),
    (CredentialError, HTTPStatus.UNPROCESSABLE_ENTITY, "credential-error", "Credential problem"),
    (DiscoveryError, HTTPStatus.BAD_GATEWAY, "mcp-discovery-failed", "MCP server could not be reached"),
    (RunBusyError, HTTPStatus.CONFLICT, "run-busy", "Run is busy"),
    (LeaseLostError, HTTPStatus.CONFLICT, "lease-lost", "Run was taken over"),
    (
        SchemaOutOfDateError,
        HTTPStatus.SERVICE_UNAVAILABLE,
        "schema-out-of-date",
        "Database schema out of date",
    ),
    (CamError, HTTPStatus.BAD_REQUEST, "bad-request", "Request could not be processed"),
]


def request_id_of(request: Request) -> str | None:
    rid = getattr(request.state, "request_id", None)
    return rid if isinstance(rid, str) else None


def problem_response(
    request: Request,
    status: int,
    *,
    title: str | None = None,
    type_: str = "about:blank",
    detail: str | None = None,
    errors: list[ProblemError] | None = None,
    headers: dict[str, str] | None = None,
) -> ProblemResponse:
    problem = Problem(
        type=type_,
        title=title or HTTPStatus(status).phrase,
        status=status,
        detail=detail,
        instance=request.url.path,
        request_id=request_id_of(request),
        errors=errors,
    )
    return ProblemResponse(problem.model_dump(exclude_none=True), status_code=status, headers=headers)


def _cam_error_parts(exc: CamError) -> tuple[HTTPStatus, str, str]:
    for cls, status, code, title in CAM_ERROR_MAP:
        if isinstance(exc, cls):
            return status, code, title
    return HTTPStatus.BAD_REQUEST, "bad-request", "Request could not be processed"  # pragma: no cover


async def _cam_error(request: Request, exc: Exception) -> ProblemResponse:
    assert isinstance(exc, CamError)
    status, code, title = _cam_error_parts(exc)
    errors = None
    detail = str(exc)
    if isinstance(exc, ValidationFailedError):
        detail = f"{exc.subject} failed validation"
        errors = [ProblemError(message=p) for p in exc.problems]
    return problem_response(
        request, status, title=title, type_=TYPE_PREFIX + code, detail=detail, errors=errors
    )


async def _validation_error(request: Request, exc: Exception) -> ProblemResponse:
    assert isinstance(exc, RequestValidationError)
    errors = [
        ProblemError(
            message=str(e.get("msg", "invalid value")),
            loc=[p if isinstance(p, int) else str(p) for p in e.get("loc", ())],
            type=str(e["type"]) if "type" in e else None,
        )
        for e in exc.errors()
    ]
    return problem_response(
        request,
        HTTPStatus.UNPROCESSABLE_ENTITY,
        title="Invalid request",
        type_=TYPE_PREFIX + "invalid-request",
        detail="The request did not match what this endpoint expects.",
        errors=errors,
    )


async def _http_error(request: Request, exc: Exception) -> ProblemResponse:
    assert isinstance(exc, StarletteHTTPException)
    phrase = HTTPStatus(exc.status_code).phrase
    detail = exc.detail if isinstance(exc.detail, str) and exc.detail != phrase else None
    return problem_response(request, exc.status_code, detail=detail, headers=dict(exc.headers or {}))


def _unhandled(header: str) -> Any:
    async def handler(request: Request, exc: Exception) -> ProblemResponse:
        rid = request_id_of(request)
        log.exception("unhandled error on %s %s (request %s)", request.method, request.url.path, rid)
        # This response bypasses the request-id middleware, so set the header here.
        return problem_response(
            request,
            HTTPStatus.INTERNAL_SERVER_ERROR,
            detail="Something went wrong on the server. Quote the request id when reporting it.",
            headers={header: rid} if rid else None,
        )

    return handler


def install_problem_handlers(app: FastAPI, *, request_id_header: str) -> None:
    app.add_exception_handler(CamError, _cam_error)
    app.add_exception_handler(RequestValidationError, _validation_error)
    app.add_exception_handler(StarletteHTTPException, _http_error)
    app.add_exception_handler(Exception, _unhandled(request_id_header))

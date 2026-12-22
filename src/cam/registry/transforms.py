"""In-process registry of transform functions for pipeline ``transform`` steps.

    @cam.transform("write_files")
    async def write_files(ctx: TransformContext) -> dict:
        for item in ctx.steps["generate"]:
            ...
        return {"files": [...]}

A transform receives a :class:`TransformContext` and returns a JSON-serialisable value
(or a pydantic model). It may be sync or async. Use ``ctx.step_run_id`` as an
idempotency key for side effects, since a step can be retried.
"""

from __future__ import annotations

import inspect
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, TypeVar

from cam.errors import CamError

F = TypeVar("F", bound=Callable[..., Any])


class TransformNotRegisteredError(CamError):
    pass


@dataclass(frozen=True, slots=True)
class TransformContext:
    pipeline_run_id: uuid.UUID
    step_run_id: uuid.UUID
    step_key: str
    application: str
    input: Any
    steps: dict[str, Any]
    """Output of every finished step, by key (None for skipped steps)."""
    config: dict[str, Any] = field(default_factory=dict)
    """The step's ``config`` without ``fn``."""
    tenant_id: str | None = None
    actor: str | None = None


class TransformRegistry:
    def __init__(self) -> None:
        self._fns: dict[str, Callable[[TransformContext], Any]] = {}

    def register(self, name: str, fn: Callable[[TransformContext], Any]) -> None:
        if name in self._fns and self._fns[name] is not fn:
            raise CamError(f"transform {name!r} is already registered")
        self._fns[name] = fn

    def transform(self, name: str | None = None) -> Callable[[F], F]:
        def wrap(fn: F) -> F:
            self.register(name or fn.__name__, fn)
            return fn

        return wrap

    def __contains__(self, name: object) -> bool:
        return name in self._fns

    def keys(self) -> list[str]:
        return sorted(self._fns)

    async def call(self, name: str, ctx: TransformContext) -> Any:
        fn = self._fns.get(name)
        if fn is None:
            raise TransformNotRegisteredError(f"transform {name!r} is not registered in this process")
        out = fn(ctx)
        if inspect.isawaitable(out):
            out = await out
        dump = getattr(out, "model_dump", None)
        return dump(mode="json") if callable(dump) else out


default_transforms = TransformRegistry()


def transform(name: str | None = None) -> Callable[[F], F]:
    """Register a function in the default transform registry."""
    return default_transforms.transform(name)

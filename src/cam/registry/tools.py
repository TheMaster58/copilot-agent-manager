"""In-process registry of Python tool functions.

Tool code never goes into the database: an application registers its functions
here, and ``ToolService.sync_registry`` stores their name, description and JSON
Schema so agents can bind to them.
"""

from __future__ import annotations

import inspect
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Literal, TypeVar, get_type_hints

from pydantic import BaseModel

from cam.errors import CamError
from cam.specs import ToolSpec

F = TypeVar("F", bound=Callable[..., Awaitable[Any]])


class ToolNotRegisteredError(CamError):
    pass


@dataclass(frozen=True, slots=True)
class ToolContext:
    """Passed to every tool function as its second argument."""

    agent_run_id: Any
    application: str
    agent_name: str
    tenant_id: str | None
    tool_call_id: str | None
    actor: str | None = None


@dataclass(frozen=True, slots=True)
class RegisteredTool:
    name: str
    description: str
    fn: Callable[..., Awaitable[Any]]
    params_model: type[BaseModel] | None
    skip_permission: bool
    overrides_built_in: bool
    defer: Literal["auto", "never"]

    @property
    def parameters_schema(self) -> dict[str, Any]:
        if self.params_model is None:
            return {"type": "object", "properties": {}}
        return self.params_model.model_json_schema()

    def spec(self) -> ToolSpec:
        return ToolSpec(
            name=self.name,
            kind="custom",
            description=self.description,
            parameters_schema=self.parameters_schema,
            registry_key=self.name,
            skip_permission=self.skip_permission,
            overrides_built_in=self.overrides_built_in,
            defer=self.defer,
        )


def _params_model(fn: Callable[..., Any]) -> type[BaseModel] | None:
    params = list(inspect.signature(fn).parameters.values())
    if not params:
        return None
    first = params[0].annotation
    if isinstance(first, str):
        try:
            first = get_type_hints(fn).get(params[0].name)
        except NameError as exc:
            raise TypeError(
                f"tool {fn.__name__!r}: cannot resolve the type of {params[0].name!r} ({exc}); "
                "define the params model at module level"
            ) from exc
    if isinstance(first, type) and issubclass(first, BaseModel):
        return first
    raise TypeError(f"tool {fn.__name__!r}: first parameter must be a pydantic BaseModel subclass")


class ToolRegistry:
    def __init__(self) -> None:
        self._tools: dict[str, RegisteredTool] = {}

    def tool(
        self,
        *,
        description: str,
        name: str | None = None,
        skip_permission: bool = False,
        overrides_built_in: bool = False,
        defer: Literal["auto", "never"] = "auto",
    ) -> Callable[[F], F]:
        """Decorator: ``@registry.tool(description="...")`` on an ``async def fn(params, ctx)``."""

        def wrap(fn: F) -> F:
            self.register(
                fn,
                description=description,
                name=name,
                skip_permission=skip_permission,
                overrides_built_in=overrides_built_in,
                defer=defer,
            )
            return fn

        return wrap

    def register(
        self,
        fn: Callable[..., Awaitable[Any]],
        *,
        description: str,
        name: str | None = None,
        skip_permission: bool = False,
        overrides_built_in: bool = False,
        defer: Literal["auto", "never"] = "auto",
    ) -> RegisteredTool:
        if not inspect.iscoroutinefunction(fn):
            raise TypeError(f"tool {fn.__name__!r} must be an async function")
        tool_name = name or fn.__name__
        ToolSpec(name=tool_name, kind="custom", registry_key=tool_name)  # validates the name
        if tool_name in self._tools and self._tools[tool_name].fn is not fn:
            raise ValueError(f"a different tool is already registered as {tool_name!r}")
        rt = RegisteredTool(
            name=tool_name,
            description=description,
            fn=fn,
            params_model=_params_model(fn),
            skip_permission=skip_permission,
            overrides_built_in=overrides_built_in,
            defer=defer,
        )
        self._tools[tool_name] = rt
        return rt

    def get(self, key: str) -> RegisteredTool:
        try:
            return self._tools[key]
        except KeyError:
            raise ToolNotRegisteredError(f"no tool registered under {key!r}") from None

    def __contains__(self, key: object) -> bool:
        return key in self._tools

    def keys(self) -> list[str]:
        return sorted(self._tools)

    def specs(self) -> list[ToolSpec]:
        return [self._tools[k].spec() for k in self.keys()]


default_registry = ToolRegistry()
tool = default_registry.tool

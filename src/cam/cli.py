"""``cam`` command-line interface. Install with ``pip install copilot-agent-manager[cli]``."""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Any, TypeVar

try:
    import typer
    from rich.console import Console
    from rich.table import Table
except ImportError as exc:  # pragma: no cover
    raise SystemExit("the cam CLI needs extras: pip install 'copilot-agent-manager[cli]'") from exc

from cam.apply import apply_definitions
from cam.db import migrate
from cam.errors import CamError
from cam.manager import AgentManager
from cam.registry.tools import ToolRegistry
from cam.settings import CamSettings

T = TypeVar("T")

app = typer.Typer(no_args_is_help=True, help="Manage Copilot SDK agents stored in Postgres.")
db_app = typer.Typer(no_args_is_help=True, help="Database schema.")
apps_app = typer.Typer(no_args_is_help=True, help="Applications.")
agents_app = typer.Typer(no_args_is_help=True, help="Agents and their versions.")
prompts_app = typer.Typer(no_args_is_help=True, help="Prompts and their versions.")
skills_app = typer.Typer(no_args_is_help=True, help="Skills.")
tools_app = typer.Typer(no_args_is_help=True, help="Tools.")
for sub, name in [(db_app, "db"), (apps_app, "apps"), (agents_app, "agents"), (prompts_app, "prompts"),
                  (skills_app, "skills"), (tools_app, "tools")]:  # fmt: skip
    app.add_typer(sub, name=name)

console = Console()

DsnOpt = Annotated[str | None, typer.Option("--dsn", help="Postgres DSN (default: $CAM_DSN)")]
AppOpt = Annotated[str | None, typer.Option("--app", "-a", help="Application (default: $CAM_APPLICATION)")]
ActorOpt = Annotated[str | None, typer.Option("--actor", help="Who is making the change (for audit)")]


def _settings(dsn: str | None) -> CamSettings:
    value = dsn or os.environ.get("CAM_DSN")
    if not value:
        raise typer.BadParameter("set CAM_DSN or pass --dsn")
    return CamSettings(dsn=value)


def _run(coro_fn: Callable[[], Awaitable[T]]) -> T:
    try:
        return asyncio.run(coro_fn())  # type: ignore[arg-type]
    except CamError as exc:
        console.print(f"[red]error:[/red] {exc}")
        raise typer.Exit(1) from exc


@asynccontextmanager
async def _manager(dsn: str | None, application: str | None) -> AsyncIterator[AgentManager]:
    async with AgentManager.from_settings(
        _settings(dsn), application=application, registry=ToolRegistry()
    ) as am:
        yield am


def _table(title: str, columns: list[str], rows: list[list[Any]]) -> None:
    t = Table(title=title, title_justify="left")
    for c in columns:
        t.add_column(c)
    for r in rows:
        t.add_row(*["" if v is None else str(v) for v in r])
    console.print(t)


# db --------------------------------------------------------------------------
@db_app.command("upgrade")
def db_upgrade(dsn: DsnOpt = None, target: str = "head") -> None:
    """Apply cam's migrations."""
    url = _settings(dsn).dsn
    _run(lambda: migrate.upgrade(url, target))
    console.print(f"schema at {_run(lambda: migrate.current(url))}")


@db_app.command("current")
def db_current(dsn: DsnOpt = None) -> None:
    """Show the schema revision and the one this package needs."""
    url = _settings(dsn).dsn
    console.print(f"database: {_run(lambda: migrate.current(url))}  package head: {migrate.head_revision()}")


# apply -----------------------------------------------------------------------
@app.command("apply")
def apply_cmd(path: Path, dsn: DsnOpt = None, actor: ActorOpt = None) -> None:
    """Apply a cam.yaml file (or a folder containing one)."""
    settings = _settings(dsn)
    report = _run(lambda: apply_definitions(path, settings=settings, actor=actor))
    _table(
        f"cam apply: {report.application}",
        ["kind", "name", "action", "version", "detail"],
        [[c.kind, c.name, c.action, c.version, c.detail] for c in report.changes],
    )
    if not report.changed:
        console.print("nothing changed")


# apps ------------------------------------------------------------------------
@apps_app.command("list")
def apps_list(dsn: DsnOpt = None) -> None:
    async def go() -> list[Any]:
        from cam.db.engine import Database
        from cam.services.applications import ApplicationService

        db = Database(_settings(dsn).dsn)
        try:
            return await ApplicationService(db).list()
        finally:
            await db.dispose()

    _table(
        "applications",
        ["name", "display name", "created"],
        [[a.name, a.display_name, a.created_at] for a in _run(go)],
    )


@apps_app.command("create")
def apps_create(name: str, dsn: DsnOpt = None, display_name: str | None = None) -> None:
    from cam.specs import ApplicationSpec

    async def go() -> Any:
        from cam.db.engine import Database
        from cam.services.applications import ApplicationService

        db = Database(_settings(dsn).dsn)
        try:
            return await ApplicationService(db).create(ApplicationSpec(name=name, display_name=display_name))
        finally:
            await db.dispose()

    console.print(f"created application {_run(go).name}")


# agents ----------------------------------------------------------------------
@agents_app.command("list")
def agents_list(app_: AppOpt = None, dsn: DsnOpt = None) -> None:
    async def go() -> list[Any]:
        async with _manager(dsn, app_) as am:
            return await am.agents.list()

    rows = [
        [
            a.name,
            a.latest_version,
            a.latest_status,
            ", ".join(f"{k}=v{v}" for k, v in sorted(a.labels.items())),
        ]
        for a in _run(go)
    ]
    _table("agents", ["name", "latest", "status", "labels"], rows)


@agents_app.command("show")
def agents_show(ref: str, app_: AppOpt = None, dsn: DsnOpt = None) -> None:
    """Show one version: NAME (prod label), NAME@LABEL or NAME:VERSION."""

    async def go() -> Any:
        async with _manager(dsn, app_) as am:
            return await am.agents.get(ref)

    v = _run(go)
    _table(
        f"{v.agent} v{v.version} ({v.status})",
        ["field", "value"],
        [
            ["description", v.description],
            ["model", v.model],
            ["prompt", f"{v.prompt} v{v.prompt_version} (from {v.prompt_ref})"],
            ["tools", ", ".join(v.tools)],
            ["skills", ", ".join(f"{n} v{ver}" for n, ver in v.skills)],
            [
                "sub-agents",
                ", ".join(
                    s.agent + (f":{s.pinned_version}" if s.pinned_version else f"@{s.label}")
                    for s in v.subagents
                ),
            ],
            ["labels", ", ".join(v.labels)],
            ["content hash", (v.content_hash or "")[:16]],
            ["published", v.published_at],
        ],
    )


@agents_app.command("versions")
def agents_versions(name: str, app_: AppOpt = None, dsn: DsnOpt = None) -> None:
    async def go() -> list[Any]:
        async with _manager(dsn, app_) as am:
            return await am.agents.versions(name)

    _table(
        f"{name} versions",
        ["version", "status", "model", "prompt", "labels", "published"],
        [
            [
                v.version,
                v.status,
                v.model,
                f"{v.prompt} v{v.prompt_version}",
                ", ".join(v.labels),
                v.published_at,
            ]
            for v in _run(go)
        ],
    )


@agents_app.command("publish")
def agents_publish(
    name: str,
    version: int | None = None,
    label: str | None = None,
    app_: AppOpt = None,
    dsn: DsnOpt = None,
    actor: ActorOpt = None,
) -> None:
    """Publish the draft (or --version) and optionally move --label to it."""

    async def go() -> Any:
        async with _manager(dsn, app_) as am:
            return await am.agents.publish(name, version=version, label=label, actor=actor)

    v = _run(go)
    note = " (identical to an existing version; reused)" if v.reused else ""
    console.print(f"{v.agent} v{v.version} is {v.status}{note}; labels: {', '.join(v.labels) or '-'}")


@agents_app.command("label")
def agents_label(
    name: str,
    label: str,
    version: Annotated[int, typer.Option("--version", "-v")],
    reason: str | None = None,
    app_: AppOpt = None,
    dsn: DsnOpt = None,
    actor: ActorOpt = None,
) -> None:
    """Point LABEL at VERSION (this is how you roll back)."""

    async def go() -> Any:
        async with _manager(dsn, app_) as am:
            return await am.agents.set_label(name, label, version=version, actor=actor, reason=reason)

    v = _run(go)
    console.print(f"{label} -> {v.agent} v{v.version}")


@agents_app.command("history")
def agents_history(name: str, app_: AppOpt = None, dsn: DsnOpt = None) -> None:
    async def go() -> list[dict[str, Any]]:
        async with _manager(dsn, app_) as am:
            return await am.agents.label_history(name)

    _table(
        f"{name} label history",
        ["when", "label", "from", "to", "by", "reason"],
        [
            [h["moved_at"], h["label"], h["from_version"], h["to_version"], h["moved_by"], h["reason"]]
            for h in _run(go)
        ],
    )


@agents_app.command("diff")
def agents_diff(name: str, a: int, b: int, app_: AppOpt = None, dsn: DsnOpt = None) -> None:
    async def go() -> dict[str, tuple[Any, Any]]:
        async with _manager(dsn, app_) as am:
            return await am.agents.diff(name, a, b)

    d = _run(go)
    _table(f"{name}: v{a} vs v{b}", ["field", f"v{a}", f"v{b}"], [[k, x, y] for k, (x, y) in d.items()])


# prompts / skills / tools ---------------------------------------------------------
@prompts_app.command("versions")
def prompts_versions(name: str, app_: AppOpt = None, dsn: DsnOpt = None) -> None:
    async def go() -> list[Any]:
        async with _manager(dsn, app_) as am:
            return await am.prompts.versions(name)

    _table(
        f"prompt {name}",
        ["version", "labels", "template (start)"],
        [[v.version, ", ".join(v.labels), v.template[:60].replace("\n", " ")] for v in _run(go)],
    )


@prompts_app.command("list")
def prompts_list(app_: AppOpt = None, dsn: DsnOpt = None) -> None:
    async def go() -> list[str]:
        async with _manager(dsn, app_) as am:
            return await am.prompts.list()

    for n in _run(go):
        console.print(n)


@skills_app.command("push")
def skills_push(folder: Path, label: str | None = None, app_: AppOpt = None, dsn: DsnOpt = None) -> None:
    """Store a skill folder (SKILL.md + files) as a new version if it changed."""

    async def go() -> Any:
        async with _manager(dsn, app_) as am:
            info = await am.skills.new_version_from_dir(folder)
            if label:
                await am.skills.set_label(info.skill, label, version=info.version)
            return info

    info = _run(go)
    console.print(f"{info.skill} v{info.version} ({'new' if info.created else 'unchanged'})")


@tools_app.command("list")
def tools_list(app_: AppOpt = None, dsn: DsnOpt = None) -> None:
    async def go() -> list[Any]:
        async with _manager(dsn, app_) as am:
            return await am.tools.list()

    _table(
        "tools",
        ["name", "kind", "enabled", "description"],
        [[t.name, t.kind, t.enabled, t.description] for t in _run(go)],
    )


def main() -> None:
    app()


if __name__ == "__main__":  # pragma: no cover
    main()

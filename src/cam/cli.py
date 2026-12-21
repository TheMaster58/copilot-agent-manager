"""``cam`` command-line interface. Install with ``pip install copilot-agent-manager[cli]``."""

from __future__ import annotations

import asyncio
import json
import os
import uuid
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
from cam.manager import AgentManager, open_admin
from cam.registry.tools import ToolRegistry
from cam.services.admin import AdminFacade
from cam.settings import CamSettings

T = TypeVar("T")

app = typer.Typer(no_args_is_help=True, help="Manage Copilot SDK agents stored in Postgres.")
db_app = typer.Typer(no_args_is_help=True, help="Database schema.")
apps_app = typer.Typer(no_args_is_help=True, help="Applications.")
agents_app = typer.Typer(no_args_is_help=True, help="Agents and their versions.")
prompts_app = typer.Typer(no_args_is_help=True, help="Prompts and their versions.")
skills_app = typer.Typer(no_args_is_help=True, help="Skills.")
tools_app = typer.Typer(no_args_is_help=True, help="Tools.")
mcp_app = typer.Typer(no_args_is_help=True, help="MCP servers, discovery and tool catalogs.")
mcp_auth_app = typer.Typer(no_args_is_help=True, help="Bind encrypted credentials to MCP servers.")
secrets_app = typer.Typer(
    no_args_is_help=True, help="Encrypted credentials (values are read from prompts or stdin)."
)
admin_app = typer.Typer(no_args_is_help=True, help="Roles.")
runs_app = typer.Typer(no_args_is_help=True, help="Agent runs and their events.")
pipelines_app = typer.Typer(no_args_is_help=True, help="Pipelines of agents, their versions and runs.")
mcp_app.add_typer(mcp_auth_app, name="auth")
for sub, name in [(db_app, "db"), (apps_app, "apps"), (agents_app, "agents"), (prompts_app, "prompts"),
                  (skills_app, "skills"), (tools_app, "tools"), (mcp_app, "mcp"), (secrets_app, "secrets"),
                  (admin_app, "admin"), (runs_app, "runs"), (pipelines_app, "pipelines")]:  # fmt: skip
    app.add_typer(sub, name=name)

console = Console()

DsnOpt = Annotated[str | None, typer.Option("--dsn", help="Postgres DSN (default: $CAM_DSN)")]
AppOpt = Annotated[str | None, typer.Option("--app", "-a", help="Application (default: $CAM_APPLICATION)")]
ActorOpt = Annotated[
    str | None,
    typer.Option("--actor", envvar="CAM_ACTOR", help="Who is acting (role checks, audit); $CAM_ACTOR"),
]


def _settings(dsn: str | None) -> CamSettings:
    value = dsn or os.environ.get("CAM_DSN")
    if not value:
        raise typer.BadParameter("set CAM_DSN or pass --dsn")
    return CamSettings(dsn=value)


@asynccontextmanager
async def _admin(dsn: str | None, actor: str | None) -> AsyncIterator[AdminFacade]:
    async with open_admin(_settings(dsn), actor=actor) as admin:
        yield admin


def _pairs(values: list[str] | None, what: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for v in values or []:
        key, sep, val = v.partition("=")
        if not sep or not key:
            raise typer.BadParameter(f"{what} must look like NAME=VALUE, got {v!r}")
        out[key] = val
    return out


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
        t.add_row(*[_cell(v) for v in r])
    console.print(t)


def _cell(v: Any) -> str:
    from datetime import datetime

    if v is None:
        return ""
    if isinstance(v, datetime):
        return v.strftime("%Y-%m-%d %H:%M")
    return str(v)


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


@db_app.command("maintain")
def db_maintain(
    retention_days: Annotated[float | None, typer.Option(help="delete finished runs older than this")] = None,
    months_ahead: Annotated[int, typer.Option(help="run_events partitions to create ahead")] = 2,
    app_: AppOpt = None,
    dry_run: bool = False,
    dsn: DsnOpt = None,
) -> None:
    """Create run_events partitions ahead of time and, with --retention-days, prune old runs. Run it daily."""
    from cam.db.engine import Database
    from cam.services.maintenance import MaintenanceService

    settings = _settings(dsn)

    async def go() -> Any:
        db = Database(settings.admin_dsn or settings.dsn)
        try:
            svc = MaintenanceService(db)
            parts = await svc.ensure_partitions(months_ahead) if not dry_run else None
            pruned = (
                await svc.prune(retention_days, application=app_, dry_run=dry_run) if retention_days else None
            )
            return parts, pruned
        finally:
            await db.dispose()

    parts, pruned = _run(go)
    if parts is not None:
        console.print(f"partitions created: {', '.join(parts.created) or '-'}; "
                      f"existing: {', '.join(parts.existing) or '-'}")  # fmt: skip
        for name, why in parts.skipped.items():
            console.print(f"[yellow]skipped {name}:[/yellow] {why}")
    if pruned is not None:
        verb = "would delete" if pruned.dry_run else "deleted"
        console.print(f"{verb} {pruned.pipeline_runs} pipeline runs, {pruned.agent_runs} agent runs and "
                      f"{pruned.run_events} events finished before {pruned.cutoff:%Y-%m-%d %H:%M} UTC; "
                      f"dropped partitions: {', '.join(pruned.partitions_dropped) or '-'}")  # fmt: skip


@db_app.command("partitions")
def db_partitions(dsn: DsnOpt = None) -> None:
    """run_events partitions and their estimated row counts."""
    from cam.db.engine import Database
    from cam.services.maintenance import MaintenanceService

    settings = _settings(dsn)

    async def go() -> Any:
        db = Database(settings.admin_dsn or settings.dsn)
        try:
            return await MaintenanceService(db).partitions()
        finally:
            await db.dispose()

    _table("run_events partitions", ["partition", "from", "to", "rows (estimate)"],
           [[p.name, p.lower or "default", p.upper or "", p.rows] for p in _run(go)])  # fmt: skip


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


# mcp -------------------------------------------------------------------------------
@mcp_app.command("add")
def mcp_add(
    name: str,
    transport: Annotated[str, typer.Option(help="local or http")] = "local",
    command: str | None = None,
    arg: Annotated[list[str] | None, typer.Option("--arg", help="repeat for each argument")] = None,
    env: Annotated[list[str] | None, typer.Option("--env", help="NAME=VALUE, non-secret only")] = None,
    url: str | None = None,
    header: Annotated[list[str] | None, typer.Option("--header", help="NAME=VALUE, non-secret only")] = None,
    description: str | None = None,
    no_auth: Annotated[bool, typer.Option("--no-auth", help="the server needs no credential")] = False,
    timeout_ms: int = 30_000,
    discover: bool = False,
    dsn: DsnOpt = None,
    actor: ActorOpt = None,
) -> None:
    """Register or update a shared MCP server (platform admin)."""
    from cam.specs import McpServerSpec

    spec = McpServerSpec(
        name=name, transport=transport, command=command, args=arg or [], env=_pairs(env, "--env"), url=url,
        headers=_pairs(header, "--header"), description=description, requires_auth=not no_auth, timeout_ms=timeout_ms,
    )  # fmt: skip

    async def go() -> Any:
        async with _admin(dsn, actor) as admin:
            return await admin.upsert_server(spec, discover=discover)

    info = _run(go)
    console.print(f"MCP server {info.name} saved ({info.active_tools} tools in catalog)")


@mcp_app.command("discover")
def mcp_discover(
    name: str,
    app_: Annotated[str | None, typer.Option("--app", help="use this application's credential")] = None,
    tenant: str | None = None,
    dsn: DsnOpt = None,
    actor: ActorOpt = None,
) -> None:
    """Connect to the server, list every tool and update the catalog."""

    async def go() -> Any:
        async with _admin(dsn, actor) as admin:
            return await admin.discover(name, application=app_, tenant_id=tenant)

    r = _run(go)
    console.print(f"{r.server}: {r.total_active} tools; added {list(r.added) or '-'}, "
                  f"changed {list(r.changed) or '-'}, removed {list(r.removed) or '-'}")  # fmt: skip


@mcp_app.command("sync")
def mcp_sync(dsn: DsnOpt = None, actor: ActorOpt = None) -> None:
    """Run discovery on every enabled server (schedule this, e.g. every 6 hours)."""

    async def go() -> Any:
        async with _admin(dsn, actor) as admin:
            return await admin.sync_all()

    for name, result in _run(go).items():
        console.print(f"{name}: {result if isinstance(result, str) else f'{result.total_active} tools'}")


@mcp_app.command("list")
def mcp_list(dsn: DsnOpt = None) -> None:
    async def go() -> list[Any]:
        from cam.db.engine import Database
        from cam.services.mcp import McpService

        db = Database(_settings(dsn).dsn)
        try:
            return await McpService(db).list()
        finally:
            await db.dispose()

    _table("MCP servers", ["name", "transport", "target", "tools", "auth", "last discovered", "last error"],
           [[s.name, s.transport, s.url or s.command, s.active_tools, "yes" if s.requires_auth else "no",
             s.last_discovered_at, (s.last_discovery_error or {}).get("error")] for s in _run(go)])  # fmt: skip


@mcp_app.command("tools")
def mcp_tools(
    server: Annotated[str | None, typer.Argument()] = None,
    app_: AppOpt = None,
    include_removed: bool = False,
    dsn: DsnOpt = None,
) -> None:
    """Every tool a server exposes, with the application's status and the agents using it."""

    async def go() -> list[Any]:
        async with _manager(dsn, app_) as am:
            return await am.mcp.list_tools(server, include_removed=include_removed)

    def flag(v: bool | None) -> str:
        return "yes" if v else ("no" if v is False else "?")

    _table("MCP tools", ["server", "tool", "read-only", "destructive", "app status", "used by"],
           [[t.server, t.name, flag(t.read_only), flag(t.destructive), t.status_text, ", ".join(t.used_by)]
            for t in _run(go)])  # fmt: skip


@mcp_app.command("history")
def mcp_history(name: str, dsn: DsnOpt = None) -> None:
    async def go() -> list[dict[str, Any]]:
        from cam.db.engine import Database
        from cam.services.mcp import McpService

        db = Database(_settings(dsn).dsn)
        try:
            return await McpService(db).discovery_history(name)
        finally:
            await db.dispose()

    _table(f"{name} discovery runs", ["when", "status", "added", "changed", "removed", "by", "error"],
           [[h["at"], h["status"], ", ".join(h["added"]), ", ".join(h["changed"]), ", ".join(h["removed"]),
             h["actor"], h["error"]] for h in _run(go)])  # fmt: skip


@mcp_auth_app.command("bind")
def mcp_auth_bind(
    server: str,
    credential: str,
    env: Annotated[list[str] | None, typer.Option("--env", help="VAR={{ secret.field }}")] = None,
    header: Annotated[
        list[str] | None, typer.Option("--header", help="Name=Bearer {{ secret.token }}")
    ] = None,
    app_: Annotated[str | None, typer.Option("--app", help="bind for this application only")] = None,
    tenant: str | None = None,
    dsn: DsnOpt = None,
    actor: ActorOpt = None,
) -> None:
    """Tell cam how to send CREDENTIAL to SERVER (as env vars or headers)."""
    from cam.specs import McpAuthBinding

    injection: dict[str, dict[str, str]] = {}
    if env:
        injection["env"] = _pairs(env, "--env")
    if header:
        injection["headers"] = _pairs(header, "--header")
    binding = McpAuthBinding(server=server, credential=credential, injection=injection, application=app_,
                             tenant_id=tenant)  # fmt: skip

    async def go() -> Any:
        async with _admin(dsn, actor) as admin:
            return await admin.bind_auth(binding)

    b = _run(go)
    console.print(
        f"bound {b.credential} to {b.server} ({', '.join(f'{k}: {v}' for k, v in b.targets.items())})"
    )


@mcp_auth_app.command("list")
def mcp_auth_list(server: str | None = None, dsn: DsnOpt = None, actor: ActorOpt = None) -> None:
    async def go() -> list[Any]:
        async with _admin(dsn, actor) as admin:
            return await admin.auth_bindings(server)

    _table("credential bindings", ["id", "server", "application", "tenant", "credential", "sent as"],
           [[b.id, b.server, b.application_id or "(default)", b.tenant_id, b.credential,
             "; ".join(f"{k}: {', '.join(v)}" for k, v in b.targets.items())] for b in _run(go)])  # fmt: skip


# secrets -----------------------------------------------------------------------------
@secrets_app.command("new-key")
def secrets_new_key(name: str = "v1") -> None:
    """Print a new random master key entry for CAM_MASTER_KEYS (keep it out of Git)."""
    from cam.crypto.keys import generate_key

    console.print(f"{name}:{generate_key()}")


@secrets_app.command("put")
def secrets_put(
    name: str,
    kind: Annotated[
        str, typer.Option(help="bearer, api_key, basic, env, oauth2_client_credentials, oauth2_refresh_token")
    ],
    field: Annotated[
        list[str] | None, typer.Option("--field", help="secret field to prompt for (repeat)")
    ] = None,
    meta: Annotated[list[str] | None, typer.Option("--meta", help="non-secret NAME=VALUE (repeat)")] = None,
    stdin_json: Annotated[
        bool, typer.Option("--stdin-json", help="read the secret fields as JSON from stdin")
    ] = False,
    owner_app: Annotated[
        str | None, typer.Option("--owner-app", help="credential belongs to this application")
    ] = None,
    dsn: DsnOpt = None,
    actor: ActorOpt = None,
) -> None:
    """Encrypt and store a credential. Values are never taken from command-line arguments."""
    from cam.specs import CredentialSpec

    secret = _read_secret(kind, field, stdin_json)
    spec = CredentialSpec(name=name, kind=kind, secret=secret, public_meta=_pairs(meta, "--meta"))

    async def go() -> Any:
        async with _admin(dsn, actor) as admin:
            return await admin.put_credential(spec, owner_application=owner_app)

    info = _run(go)
    console.print(
        f"stored {info.name} ({info.kind}) encrypted with {info.kek_id}; fingerprint {info.fingerprint}"
    )


@secrets_app.command("rotate")
def secrets_rotate(
    name: str,
    field: Annotated[list[str] | None, typer.Option("--field")] = None,
    stdin_json: Annotated[bool, typer.Option("--stdin-json")] = False,
    kind: Annotated[
        str, typer.Option(help="kind of the credential, to know which fields to ask for")
    ] = "bearer",
    dsn: DsnOpt = None,
    actor: ActorOpt = None,
) -> None:
    secret = {k: v.get_secret_value() for k, v in _read_secret(kind, field, stdin_json).items()}

    async def go() -> Any:
        async with _admin(dsn, actor) as admin:
            return await admin.rotate_credential(name, secret)

    info = _run(go)
    console.print(f"rotated {info.name}: version {info.version}, fingerprint {info.fingerprint}")


@secrets_app.command("revoke")
def secrets_revoke(name: str, dsn: DsnOpt = None, actor: ActorOpt = None) -> None:
    async def go() -> Any:
        async with _admin(dsn, actor) as admin:
            return await admin.revoke_credential(name)

    console.print(f"revoked {_run(go).name}")


@secrets_app.command("list")
def secrets_list(owner_app: str | None = None, dsn: DsnOpt = None, actor: ActorOpt = None) -> None:
    async def go() -> list[Any]:
        async with _admin(dsn, actor) as admin:
            return await admin.credentials(owner_application=owner_app)

    _table("credentials (no secret values are ever shown)", ["name", "kind", "version", "key", "fingerprint",
           "expires", "revoked"], [[c.name, c.kind, c.version, c.kek_id, c.fingerprint, c.expires_at, c.revoked_at]
                                   for c in _run(go)])  # fmt: skip


@secrets_app.command("rekey")
def secrets_rekey(to: str | None = None, dsn: DsnOpt = None, actor: ActorOpt = None) -> None:
    """Re-wrap every data key under the current key-encryption key (or --to KEK-ID). Safe under traffic."""

    async def go() -> Any:
        async with _admin(dsn, actor) as admin:
            return await admin.rekey(to_kek_id=to)

    r = _run(go)
    console.print(f"re-wrapped {r.moved} credentials under {r.kek_id}")
    if r.failed:
        console.print(f"[yellow]could not unwrap (old key missing?):[/yellow] {', '.join(r.failed)}")


@secrets_app.command("copilot-bind")
def secrets_copilot_bind(
    credential: str,
    app_: AppOpt = None,
    tenant: str | None = None,
    dsn: DsnOpt = None,
    actor: ActorOpt = None,
) -> None:
    """Use a stored 'bearer' credential as the Copilot token of an application (or one --tenant of it)."""
    if not app_:
        raise typer.BadParameter("--app is required")

    async def go() -> Any:
        async with _admin(dsn, actor) as admin:
            return await admin.bind_copilot_token(app_, credential, tenant_id=tenant)

    b = _run(go)
    console.print(
        f"{b.application}{'/' + b.tenant_id if b.tenant_id else ''} now uses {b.credential} for Copilot"
    )


@secrets_app.command("copilot-unbind")
def secrets_copilot_unbind(app_: AppOpt = None, tenant: str | None = None, dsn: DsnOpt = None,
                           actor: ActorOpt = None) -> None:  # fmt: skip
    """Stop using a stored Copilot token (the process's COPILOT_GITHUB_TOKEN applies again)."""
    if not app_:
        raise typer.BadParameter("--app is required")

    async def go() -> Any:
        async with _admin(dsn, actor) as admin:
            return await admin.unbind_copilot_token(app_, tenant_id=tenant)

    console.print("removed" if _run(go) else "nothing was bound")


@secrets_app.command("copilot-list")
def secrets_copilot_list(app_: AppOpt = None, dsn: DsnOpt = None, actor: ActorOpt = None) -> None:
    """Which Copilot token each application and tenant uses."""

    async def go() -> Any:
        async with _admin(dsn, actor) as admin:
            return await admin.copilot_tokens(app_)

    _table("Copilot tokens", ["application", "tenant", "credential", "bound by", "at"],
           [[b.application, b.tenant_id or "(all)", b.credential, b.created_by, b.created_at]
            for b in _run(go)])  # fmt: skip


def _read_secret(kind: str, fields: list[str] | None, stdin_json: bool) -> dict[str, Any]:
    import json
    import sys

    from pydantic import SecretStr

    from cam.crypto.bundle import REQUIRED_SECRET

    if stdin_json:
        data = json.loads(sys.stdin.read())
        if not isinstance(data, dict):
            raise typer.BadParameter("stdin must hold a JSON object of secret fields")
        return {str(k): SecretStr(str(v)) for k, v in data.items()}
    names = fields or sorted(REQUIRED_SECRET.get(kind, ()))
    if not names:
        raise typer.BadParameter("name the secret fields with --field (or use --stdin-json)")
    return {n: SecretStr(typer.prompt(n, hide_input=True)) for n in names}


# apps: grants ----------------------------------------------------------------------------
@apps_app.command("make-available")
def apps_make_available(
    application: str,
    server: str,
    ceiling: Annotated[
        str, typer.Option(help="what the owner may enable: all, read_only (read-only tools), explicit (none)")
    ] = "explicit",
    mode: str = "explicit",
    owner_can_bind: Annotated[bool, typer.Option(help="app owners may bind their own credentials")] = False,
    new_tools: Annotated[
        str,
        typer.Option(help="auto: the mode decides for new tools; review: hold every new tool for approval"),
    ] = "auto",
    dsn: DsnOpt = None,
    actor: ActorOpt = None,
) -> None:
    """Let APPLICATION use SERVER (platform admin)."""

    async def go() -> None:
        async with _admin(dsn, actor) as admin:
            await admin.make_available(application, server, ceiling_mode=ceiling, mode=mode,  # type: ignore[arg-type]
                                       owner_can_bind_credentials=owner_can_bind,
                                       new_tools=new_tools)  # type: ignore[arg-type]  # fmt: skip

    _run(go)
    console.print(
        f"{server} is available to {application} (mode {mode}, ceiling {ceiling}, new tools {new_tools})"
    )


@apps_app.command("new-tools")
def apps_new_tools(
    application: str, server: str, value: str, dsn: DsnOpt = None, actor: ActorOpt = None
) -> None:
    """review: hold every newly discovered tool until approved; auto: let the mode decide (admin only to loosen)."""
    if value not in ("auto", "review"):
        raise typer.BadParameter("use auto or review")

    async def go() -> None:
        async with _admin(dsn, actor) as admin:
            await admin.set_new_tools(application, server, value)  # type: ignore[arg-type]

    _run(go)
    console.print(f"{application} / {server}: new tools {value}")


@apps_app.command("mode")
def apps_mode(application: str, server: str, mode: str, dsn: DsnOpt = None, actor: ActorOpt = None) -> None:
    """explicit: only listed tools; read_only: plus tools marked read-only; all: every tool."""

    async def go() -> None:
        async with _admin(dsn, actor) as admin:
            await admin.set_mode(application, server, mode)  # type: ignore[arg-type]

    _run(go)
    console.print(f"{application} / {server}: mode {mode}")


def _tool_cmd(verb: str) -> Callable[..., None]:
    def cmd(
        application: str, server: str, tools: list[str], note: str | None = None, dsn: DsnOpt = None,
        actor: ActorOpt = None,
    ) -> None:  # fmt: skip
        async def go() -> None:
            async with _admin(dsn, actor) as admin:
                if verb == "allow":
                    await admin.allow_tools(application, server, tools, note=note)
                elif verb == "deny":
                    await admin.deny_tools(application, server, tools, note=note)
                elif verb == "approve":
                    await admin.approve_schema(application, server, tools)
                else:
                    await admin.clear_tools(application, server, tools)

        _run(go)
        console.print(f"{verb}: {', '.join(tools)} on {server} for {application}")

    cmd.__doc__ = {
        "allow": "Allow tools (records the schema you approved).",
        "deny": "Deny tools, whatever the mode says.",
        "approve": "Approve tools as they are now: new tools held for review, or changed schemas.",
        "clear": "Remove allow/deny rules so the mode decides.",
    }[verb]
    return cmd


for _verb in ("allow", "deny", "approve", "clear"):
    apps_app.command(_verb)(_tool_cmd(_verb))


@apps_app.command("grants")
def apps_grants(application: str, dsn: DsnOpt = None, actor: ActorOpt = None) -> None:
    async def go() -> list[Any]:
        async with _admin(dsn, actor) as admin:
            return await admin.grants(application)

    _table(f"{application}: MCP grants",
           ["server", "mode", "ceiling", "new tools", "owner binds creds", "allowed", "denied", "admin rules"],
           [[g.server, g.mode, g.ceiling_mode, g.new_tools, g.owner_can_bind_credentials, ", ".join(g.allowed),
             ", ".join(g.denied), ", ".join(g.admin_rules)] for g in _run(go)])  # fmt: skip


@apps_app.command("grant-history")
def apps_grant_history(application: str, dsn: DsnOpt = None, actor: ActorOpt = None) -> None:
    async def go() -> list[dict[str, Any]]:
        async with _admin(dsn, actor) as admin:
            return await admin.grant_history(application)

    _table(f"{application}: grant history", ["when", "server", "tool", "change", "by"],
           [[h["at"], h["server"], h["tool"], h["change"], h["by"]] for h in _run(go)])  # fmt: skip


# admin: roles --------------------------------------------------------------------------------
@admin_app.command("bootstrap")
def admin_bootstrap(principal: str, dsn: DsnOpt = None) -> None:
    """Make PRINCIPAL the first platform admin. Works only while no roles exist."""

    async def go() -> bool:
        async with _admin(dsn, principal) as admin:
            return await admin.bootstrap(principal)

    console.print(
        f"{principal} is now a platform admin" if _run(go) else "roles already exist; nothing changed"
    )


@admin_app.command("grant-role")
def admin_grant_role(
    principal: str, role: str, app_: AppOpt = None, dsn: DsnOpt = None, actor: ActorOpt = None
) -> None:
    """ROLE is platform_admin or app_owner (app_owner needs --app)."""

    async def go() -> None:
        async with _admin(dsn, actor) as admin:
            await admin.grant_role(principal, role, app_)

    _run(go)
    console.print(f"{principal}: {role}{f' of {app_}' if app_ else ''}")


@admin_app.command("roles")
def admin_roles(dsn: DsnOpt = None, actor: ActorOpt = None) -> None:
    async def go() -> list[Any]:
        async with _admin(dsn, actor) as admin:
            return await admin.roles()

    _table("roles", ["principal", "role", "application"], [list(r) for r in _run(go)])


@agents_app.command("mcp-access")
def agents_mcp_access(ref: str, app_: AppOpt = None, dsn: DsnOpt = None) -> None:
    """The MCP tools an agent version pins, and whether each is allowed right now."""

    async def go() -> dict[str, dict[str, str]]:
        async with _manager(dsn, app_) as am:
            return await am.agents.mcp_access(ref)

    _table(f"{ref}: MCP access", ["server", "tool", "status"],
           [[srv, t, st] for srv, tools in _run(go).items() for t, st in tools.items()])  # fmt: skip


@agents_app.command("run")
def agents_run(
    ref: str,
    prompt: str,
    var: Annotated[
        list[str] | None, typer.Option("--var", help="prompt variable NAME=VALUE (repeat)")
    ] = None,
    tenant: str | None = None,
    timeout_s: float | None = None,
    app_: AppOpt = None,
    dsn: DsnOpt = None,
    actor: ActorOpt = None,
) -> None:
    """Run an agent once through the Copilot SDK (needs COPILOT_GITHUB_TOKEN; uses premium requests)."""

    async def go() -> Any:
        async with AgentManager.from_settings(_settings(dsn), application=app_, actor=actor,
                                              registry=ToolRegistry()) as am:  # fmt: skip
            return await am.run_agent(
                ref, prompt, vars=_pairs(var, "--var"), tenant_id=tenant, timeout_s=timeout_s
            )

    r = _run(go)
    console.print(f"run {r.run_id}: {r.status} in {r.duration_ms} ms, tokens {r.input_tokens}+{r.output_tokens}, "
                  f"tool calls {r.tool_calls}, sub-agents {', '.join(r.subagents_used) or '-'}")  # fmt: skip
    console.print(r.text or r.error or "")
    if not r.ok:
        raise typer.Exit(1)


@runs_app.command("list")
def runs_list(agent: str | None = None, limit: int = 20, app_: AppOpt = None, dsn: DsnOpt = None) -> None:
    async def go() -> list[Any]:
        async with _manager(dsn, app_) as am:
            return await am.runs.list(agent=agent, limit=limit)

    _table("runs", ["id", "agent", "version", "status", "tokens in/out", "tool calls", "sub-agents", "ms", "started"],
           [[r.id, r.agent, r.version, r.status, f"{r.input_tokens}/{r.output_tokens}", r.tool_calls, r.subagent_runs,
             r.duration_ms, r.started_at] for r in _run(go)])  # fmt: skip


async def _run_id(am: AgentManager, run_id: str) -> Any:
    import uuid as _uuid

    if run_id == "latest":
        runs = await am.runs.list(limit=1)
        if not runs:
            raise typer.BadParameter("no runs yet")
        return runs[0].id
    return _uuid.UUID(run_id)


@runs_app.command("show")
def runs_show(
    run_id: Annotated[str, typer.Argument(help="run id or 'latest'")], app_: AppOpt = None, dsn: DsnOpt = None
) -> None:
    async def go() -> Any:
        async with _manager(dsn, app_) as am:
            return await am.runs.get(await _run_id(am, run_id))

    r = _run(go)
    _table(f"run {r.id}", ["field", "value"], [
        ["agent", f"{r.agent} v{r.version}"], ["status", r.status], ["input", r.input[:200]],
        ["output", (r.output_text or "")[:400]], ["error", r.error],
        ["tokens in/out", f"{r.input_tokens}/{r.output_tokens}"],
        ["tool calls", r.tool_calls], ["sub-agent runs", r.subagent_runs], ["duration ms", r.duration_ms],
        ["MCP tools", "; ".join(f"{k}: {', '.join(v['tools'])}" for k, v in r.resolved_spec.get("mcp", {}).items())],
        ["credentials", ", ".join(f"{k} ({v})" for k, v in r.resolved_spec.get("credentials", {}).items())],
    ])  # fmt: skip


@runs_app.command("events")
def runs_events(
    run_id: Annotated[str, typer.Argument(help="run id or 'latest'")],
    all_: Annotated[bool, typer.Option("--all")] = False,
    app_: AppOpt = None,
    dsn: DsnOpt = None,
) -> None:
    """Key events of a run (tool calls, sub-agents, errors); --all for everything stored."""

    key = ["subagent.started", "subagent.completed", "subagent.failed", "tool.execution_start", "session.error",
           "cam.mcp_scope_denied", "mcp.tool_unavailable", "cam.output_repair", "assistant.usage"]  # fmt: skip

    async def go() -> list[dict[str, Any]]:
        async with _manager(dsn, app_) as am:
            return await am.runs.events(await _run_id(am, run_id), types=None if all_ else key)

    def summary(e: dict[str, Any]) -> str:
        d = e["data"]
        if e["type"] == "tool.execution_start":
            return f"{d.get('tool_name')} {json.dumps(d.get('arguments'))[:80]}"
        if e["type"] == "assistant.usage":
            return f"{d.get('model')} in={d.get('input_tokens')} out={d.get('output_tokens')}"
        return json.dumps(d)[:100]

    _table(f"run {run_id} events", ["#", "type", "agent", "detail"],
           [[e["seq"], e["type"], e["agent"], summary(e)] for e in _run(go)])  # fmt: skip


# pipelines -------------------------------------------------------------------
@pipelines_app.command("list")
def pipelines_list(app_: AppOpt = None, dsn: DsnOpt = None) -> None:
    async def go() -> list[Any]:
        async with _manager(dsn, app_) as am:
            return await am.pipelines.list()

    _table("pipelines", ["name", "latest", "status", "labels"],
           [[p.name, p.latest_version, p.latest_status, ", ".join(f"{k}=v{v}" for k, v in sorted(p.labels.items()))]
            for p in _run(go)])  # fmt: skip


@pipelines_app.command("show")
def pipelines_show(ref: str, app_: AppOpt = None, dsn: DsnOpt = None) -> None:
    """Steps of one version: NAME (prod label), NAME@LABEL or NAME:VERSION."""

    async def go() -> Any:
        async with _manager(dsn, app_) as am:
            return await am.pipelines.get(ref)

    v = _run(go)
    console.print(f"[bold]{v.pipeline} v{v.version}[/bold] ({v.status}); labels: {', '.join(v.labels) or '-'}; "
                  f"max concurrency {v.max_concurrency}")  # fmt: skip
    _table("steps", ["key", "type", "agent / fn", "after", "when", "retry", "detail"], [
        [st.key, st.type, st.agent or st.config.get("fn"), ", ".join(st.depends_on), st.when,
         f"{st.retry.get('max_attempts', 1)}x" if st.retry.get("max_attempts", 1) > 1 else "",
         f"over {st.config['over']}" if st.type == "parallel" else ("schema" if st.output_schema else "")]
        for st in v.steps
    ])  # fmt: skip


@pipelines_app.command("versions")
def pipelines_versions(name: str, app_: AppOpt = None, dsn: DsnOpt = None) -> None:
    async def go() -> list[Any]:
        async with _manager(dsn, app_) as am:
            return await am.pipelines.versions(name)

    _table(f"{name} versions", ["version", "status", "steps", "labels", "published"],
           [[v.version, v.status, len(v.steps), ", ".join(v.labels), v.published_at] for v in _run(go)])  # fmt: skip


@pipelines_app.command("publish")
def pipelines_publish(
    name: str, version: int | None = None, label: str | None = None, app_: AppOpt = None, dsn: DsnOpt = None,
    actor: ActorOpt = None,
) -> None:  # fmt: skip
    """Publish the draft (or --version) and optionally move --label to it."""

    async def go() -> Any:
        async with AgentManager.from_settings(_settings(dsn), application=app_, actor=actor,
                                              registry=ToolRegistry()) as am:  # fmt: skip
            return await am.pipelines.publish(name, version=version, label=label)

    v = _run(go)
    note = " (identical to an existing version; reused)" if v.reused else ""
    console.print(f"{v.pipeline} v{v.version} is {v.status}{note}; labels: {', '.join(v.labels) or '-'}")


@pipelines_app.command("label")
def pipelines_label(
    name: str, label: str, version: Annotated[int, typer.Option("--version", "-v")], reason: str | None = None,
    app_: AppOpt = None, dsn: DsnOpt = None, actor: ActorOpt = None,
) -> None:  # fmt: skip
    """Point LABEL at VERSION (this is how you roll back)."""

    async def go() -> Any:
        async with AgentManager.from_settings(_settings(dsn), application=app_, actor=actor,
                                              registry=ToolRegistry()) as am:  # fmt: skip
            return await am.pipelines.set_label(name, label, version=version, reason=reason)

    v = _run(go)
    console.print(f"{label} -> {v.pipeline} v{v.version}")


@pipelines_app.command("history")
def pipelines_history(name: str, app_: AppOpt = None, dsn: DsnOpt = None) -> None:
    async def go() -> list[Any]:
        async with _manager(dsn, app_) as am:
            return await am.pipelines.label_history(name)

    _table(f"{name} label moves", ["label", "from", "to", "by", "reason", "at"],
           [[h.label, h.from_version, h.to_version, h.moved_by, h.reason, h.moved_at] for h in _run(go)])  # fmt: skip


ImportOpt = Annotated[
    list[str] | None,
    typer.Option("--import", help="Python module that registers transforms and tools (repeat)"),
]
InputOpt = Annotated[str, typer.Option("--input", "-i", help="run input as JSON, or @file.json")]


def _imports(modules: list[str] | None) -> None:
    import importlib

    for mod in modules or []:
        importlib.import_module(mod)


def _payload(input_json: str) -> Any:
    from pathlib import Path

    raw = Path(input_json[1:]).read_text("utf-8") if input_json.startswith("@") else input_json
    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        raise typer.BadParameter(f"--input is not valid JSON: {exc}") from exc


def _show_result(r: Any) -> None:
    console.print(f"pipeline run {r.run_id}: {r.status} in {r.duration_ms} ms, "
                  f"tokens {r.input_tokens}+{r.output_tokens}")  # fmt: skip
    _table("steps", ["step", "status", "attempts", "sessions", "ms", "error"],
           [[k, s.status, s.attempts, len(s.agent_run_ids), s.duration_ms, (s.error or "")[:120]]
            for k, s in r.steps.items()])  # fmt: skip
    if r.status == "waiting":
        console.print(f"waiting for: {', '.join(r.waiting_for)}; decide with "
                      f"`cam pipelines approve {r.run_id} STEP` (or reject), then `cam pipelines resume` "
                      "or let a worker continue it")  # fmt: skip
    elif r.ok:
        console.print(json.dumps(r.output, indent=2)[:4000])
    else:
        console.print(f"[red]{r.error}[/red]")


def _manager_with(dsn: str | None, app_: str | None, actor: str | None) -> AgentManager:
    from cam.registry.tools import default_registry

    return AgentManager.from_settings(
        _settings(dsn), application=app_, actor=actor, registry=default_registry
    )


@pipelines_app.command("run")
def pipelines_run(
    ref: str, input_json: InputOpt = "{}", import_: ImportOpt = None, tenant: str | None = None,
    app_: AppOpt = None, dsn: DsnOpt = None, actor: ActorOpt = None,
) -> None:  # fmt: skip
    """Run a pipeline here until it finishes or waits for an approval (needs COPILOT_GITHUB_TOKEN)."""
    _imports(import_)
    payload = _payload(input_json)

    async def go() -> Any:
        async with _manager_with(dsn, app_, actor) as am:
            return await am.pipelines.run(ref, payload, tenant_id=tenant)

    r = _run(go)
    _show_result(r)
    if r.status in ("failed", "cancelled"):
        raise typer.Exit(1)


@pipelines_app.command("start")
def pipelines_start(
    ref: str, input_json: InputOpt = "{}", tenant: str | None = None, app_: AppOpt = None, dsn: DsnOpt = None,
    actor: ActorOpt = None,
) -> None:  # fmt: skip
    """Queue a run for `cam worker` and print its id."""
    payload = _payload(input_json)

    async def go() -> Any:
        async with _manager(dsn, app_) as am:
            am.actor = actor
            return await am.pipelines.start(ref, payload, tenant_id=tenant)

    console.print(str(_run(go)))


@pipelines_app.command("resume")
def pipelines_resume(
    run_id: str, import_: ImportOpt = None, app_: AppOpt = None, dsn: DsnOpt = None, actor: ActorOpt = None
) -> None:
    """Execute a queued, approved or abandoned run here (needs COPILOT_GITHUB_TOKEN for agent steps)."""
    _imports(import_)

    async def go() -> Any:
        async with _manager_with(dsn, app_, actor) as am:
            return await am.pipelines.execute(uuid.UUID(run_id))

    r = _run(go)
    _show_result(r)
    if r.status in ("failed", "cancelled"):
        raise typer.Exit(1)


def _decide(run_id: str, step: str, approved: bool, note: str | None, app_: str | None, dsn: str | None,
            actor: str | None) -> None:  # fmt: skip
    if not actor:
        raise typer.BadParameter("--actor is required: it is recorded as the decision maker")

    async def go() -> Any:
        async with _manager(dsn, app_) as am:
            am.actor = actor
            return await am.pipelines.approve(uuid.UUID(run_id), step, approved=approved, note=note)

    status = _run(go)
    console.print(f"{step}: {status}; the run is queued again")


@pipelines_app.command("approve")
def pipelines_approve(
    run_id: str, step: str, note: str | None = None, app_: AppOpt = None, dsn: DsnOpt = None,
    actor: ActorOpt = None,
) -> None:  # fmt: skip
    """Approve a waiting approval step (as --actor)."""
    _decide(run_id, step, True, note, app_, dsn, actor)


@pipelines_app.command("reject")
def pipelines_reject(
    run_id: str, step: str, note: str | None = None, app_: AppOpt = None, dsn: DsnOpt = None,
    actor: ActorOpt = None,
) -> None:  # fmt: skip
    """Reject a waiting approval step (as --actor)."""
    _decide(run_id, step, False, note, app_, dsn, actor)


@pipelines_app.command("cancel")
def pipelines_cancel(run_id: str, app_: AppOpt = None, dsn: DsnOpt = None, actor: ActorOpt = None) -> None:
    """Stop a run. A running one stops within a third of its lease."""

    async def go() -> Any:
        async with _manager(dsn, app_) as am:
            return await am.pipelines.cancel(uuid.UUID(run_id), by=actor or "cli")

    console.print(f"run {run_id}: {_run(go)}")


@app.command("worker")
def worker_cmd(
    app_: AppOpt = None,
    dsn: DsnOpt = None,
    concurrency: Annotated[int, typer.Option(min=1, max=256)] = 4,
    import_: ImportOpt = None,
    poll_s: float = 1.0,
    grace_s: float = 30.0,
) -> None:
    """Claim and execute this application's queued pipeline runs until stopped (Ctrl-C or SIGTERM)."""
    import logging
    import signal

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    _imports(import_)

    async def go() -> int:
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, stop.set)
        async with _manager_with(dsn, app_, None) as am:
            worker = am.pipelines.worker(concurrency=concurrency, poll_s=poll_s, grace_s=grace_s)
            console.print(f"worker {worker.owner} for {am.application_name}: concurrency {concurrency}")
            return await worker.run(stop=stop)

    console.print(f"executed {_run(go)} runs")


@pipelines_app.command("runs")
def pipelines_runs(
    pipeline: str | None = None, limit: int = 20, app_: AppOpt = None, dsn: DsnOpt = None
) -> None:
    async def go() -> list[Any]:
        async with _manager(dsn, app_) as am:
            return await am.pipelines.runs.list(pipeline, limit=limit)

    _table("pipeline runs", ["id", "pipeline", "version", "status", "tenant", "started", "finished"],
           [[r.id, r.pipeline, r.version, r.status, r.tenant_id, r.started_at, r.finished_at]
            for r in _run(go)])  # fmt: skip


@pipelines_app.command("run-show")
def pipelines_run_show(
    run_id: Annotated[str, typer.Argument(help="pipeline run id or 'latest'")], app_: AppOpt = None,
    dsn: DsnOpt = None,
) -> None:  # fmt: skip
    """A run's step attempts and the agent sessions under each."""

    async def go() -> Any:
        async with _manager(dsn, app_) as am:
            return await am.pipelines.runs.get(run_id)

    r = _run(go)
    console.print(f"[bold]{r.pipeline} v{r.version}[/bold] run {r.id}: {r.status}; "
                  f"tokens {r.input_tokens}+{r.output_tokens}")  # fmt: skip
    if r.error:
        console.print(f"[red]{r.error.get('error')}[/red]")
    rows: list[list[Any]] = []
    for st in r.steps:
        err = (st.error or {}).get("error")
        note = ""
        if isinstance(st.input, dict) and "approvers" in st.input:  # an approval step
            decided = st.output or {}
            note = (
                f"asks: {st.input.get('message')}"
                if st.status == "waiting"
                else f"decided by {decided.get('by')}: {'approved' if decided.get('approved') else 'rejected'}"
            )
        rows.append([st.key, st.attempt, st.status, note[:100], st.duration_ms, (err or "")[:100]])
        for a in st.agent_runs:
            item = f"[{a.item}] " if a.item is not None else ""
            rows.append(["", "", a.status, f"{item}{a.agent} v{a.version} {a.input_tokens}+{a.output_tokens} tok, "
                         f"{a.tool_calls} tools", a.duration_ms, (a.error or "")[:100]])  # fmt: skip
    _table("steps", ["step", "attempt", "status", "agent session", "ms", "error"], rows)
    if r.output is not None:
        console.print(json.dumps(r.output, indent=2)[:3000])


def main() -> None:
    app()


if __name__ == "__main__":  # pragma: no cover
    main()

"""Programmatic access to cam's migrations (used by the CLI and AgentManager)."""

from __future__ import annotations

import asyncio
from pathlib import Path

from alembic import command
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import Connection, inspect
from sqlalchemy.ext.asyncio import create_async_engine

from cam.settings import SCHEMA, normalise_dsn

MIGRATIONS_DIR = Path(__file__).parent / "migrations"
VERSION_TABLE = "cam_alembic_version"


def alembic_config(dsn: str) -> Config:
    cfg = Config()
    cfg.set_main_option("script_location", str(MIGRATIONS_DIR))
    cfg.set_main_option("sqlalchemy.url", normalise_dsn(dsn).replace("%", "%%"))
    return cfg


def head_revision() -> str:
    head = ScriptDirectory.from_config(alembic_config("postgresql://x")).get_current_head()
    if head is None:  # pragma: no cover
        raise RuntimeError("no migrations found")
    return head


def _upgrade(dsn: str, target: str) -> None:
    command.upgrade(alembic_config(dsn), target)


def _downgrade(dsn: str, target: str) -> None:
    command.downgrade(alembic_config(dsn), target)


async def upgrade(dsn: str, target: str = "head") -> None:
    """Apply migrations up to ``target``. Runs Alembic in a worker thread."""
    await asyncio.to_thread(_upgrade, dsn, target)


async def downgrade(dsn: str, target: str) -> None:
    await asyncio.to_thread(_downgrade, dsn, target)


def _current_from_conn(conn: Connection) -> str | None:
    if not inspect(conn).has_table(VERSION_TABLE, schema=SCHEMA):
        return None
    ctx = MigrationContext.configure(
        conn, opts={"version_table": VERSION_TABLE, "version_table_schema": SCHEMA}
    )
    return ctx.get_current_revision()


def current_revision(conn: Connection) -> str | None:
    """Revision on an open (sync) connection; use with ``AsyncConnection.run_sync``."""
    return _current_from_conn(conn)


async def current(dsn: str) -> str | None:
    """Revision the database is at, or ``None`` when cam was never installed."""
    engine = create_async_engine(normalise_dsn(dsn))
    try:
        async with engine.connect() as conn:
            return await conn.run_sync(_current_from_conn)
    finally:
        await engine.dispose()

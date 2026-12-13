"""Run a multi-statement SQL script inside an Alembic migration.

SQLAlchemy's asyncpg dialect uses prepared statements, which accept one command
only. Migration scripts hold many statements and PL/pgSQL bodies, so they are
sent through asyncpg's simple-query protocol on the same connection and
transaction Alembic is using.
"""

from __future__ import annotations

from alembic import op
from sqlalchemy.util import await_only


def run_script(sql: str) -> None:
    driver_conn = op.get_bind().connection.driver_connection
    if driver_conn is None:  # pragma: no cover - only with a detached connection
        raise RuntimeError("migration connection has no driver connection")
    await_only(driver_conn.execute(sql))

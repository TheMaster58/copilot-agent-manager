"""Test fixtures.

Tests run against a real Postgres. Set ``CAM_TEST_DSN`` to an admin DSN (CI uses a
Postgres service container); otherwise an embedded Postgres is started with
``pgserver`` (``pip install -e .[local-pg]``). Each test session gets a fresh
database, and each test gets its own application so tests never share data.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import AsyncIterator, Iterator

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from cam import AgentManager, CamSettings, LocalKeyring, ToolRegistry, generate_key
from cam.db import migrate
from cam.settings import normalise_dsn


def _with_database(dsn: str, dbname: str) -> str:
    from sqlalchemy.engine import make_url

    return make_url(normalise_dsn(dsn)).set(database=dbname).render_as_string(hide_password=False)


@pytest.fixture(scope="session")
def admin_dsn() -> Iterator[str]:
    env = os.environ.get("CAM_TEST_DSN")
    if env:
        yield normalise_dsn(env)
        return
    try:
        import pgserver
    except ImportError:  # pragma: no cover
        pytest.skip("set CAM_TEST_DSN or install the local-pg extra")
    data_dir = os.environ.get("CAM_PGSERVER_DIR", os.path.join(os.getcwd(), ".pgdata"))
    srv = pgserver.get_server(data_dir, cleanup_mode=None)
    yield f"postgresql+asyncpg://postgres@/postgres?host={data_dir}"
    del srv


async def _create_db(admin: str, name: str) -> str:
    engine = create_async_engine(admin, isolation_level="AUTOCOMMIT")
    async with engine.connect() as conn:
        await conn.execute(text(f'DROP DATABASE IF EXISTS "{name}"'))
        await conn.execute(text(f'CREATE DATABASE "{name}"'))
    await engine.dispose()
    return _with_database(admin, name)


@pytest.fixture(scope="session")
async def dsn(admin_dsn: str) -> AsyncIterator[str]:
    url = await _create_db(admin_dsn, f"cam_test_{uuid.uuid4().hex[:8]}")
    await migrate.upgrade(url)
    yield url


@pytest.fixture(scope="session")
async def fresh_db(admin_dsn: str) -> str:
    """An empty database (no migrations) for migration tests."""
    return await _create_db(admin_dsn, f"cam_mig_{uuid.uuid4().hex[:8]}")


@pytest.fixture
def registry() -> ToolRegistry:
    return ToolRegistry()


@pytest.fixture
async def am(dsn: str, registry: ToolRegistry) -> AsyncIterator[AgentManager]:
    app = f"test-{uuid.uuid4().hex[:10]}"
    async with AgentManager(
        CamSettings(dsn=dsn), application=app, registry=registry, create_application=True
    ) as manager:
        yield manager


@pytest.fixture
def keys() -> LocalKeyring:
    return LocalKeyring.from_string(f"v1:{generate_key()}")


@pytest.fixture
async def admin_am(dsn: str, registry: ToolRegistry, keys: LocalKeyring) -> AsyncIterator[AgentManager]:
    """A manager whose actor is a platform admin, with a fresh application."""
    app = f"test-{uuid.uuid4().hex[:10]}"
    actor = f"admin-{uuid.uuid4().hex[:6]}@example.com"
    async with AgentManager(
        CamSettings(dsn=dsn), application=app, registry=registry, create_application=True, actor=actor,
        key_provider=keys,
    ) as manager:  # fmt: skip
        await manager._roles.grant(actor, "platform_admin", None, actor="test")
        yield manager

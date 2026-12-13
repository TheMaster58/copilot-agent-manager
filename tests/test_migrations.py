from __future__ import annotations

import pytest

from cam import AgentManager, CamSettings, SchemaOutOfDateError
from cam.db import migrate


async def test_upgrade_downgrade_upgrade(fresh_db: str) -> None:
    assert await migrate.current(fresh_db) is None
    await migrate.upgrade(fresh_db)
    assert await migrate.current(fresh_db) == migrate.head_revision()
    await migrate.downgrade(fresh_db, "base")
    assert await migrate.current(fresh_db) is None
    await migrate.upgrade(fresh_db)
    assert await migrate.current(fresh_db) == migrate.head_revision()


async def test_manager_refuses_out_of_date_schema(admin_dsn: str) -> None:
    from tests.conftest import _create_db

    url = await _create_db(admin_dsn, "cam_test_empty_schema")
    with pytest.raises(SchemaOutOfDateError):
        async with AgentManager(CamSettings(dsn=url), application="x", create_application=True):
            pass


async def test_manager_auto_migrates(admin_dsn: str) -> None:
    from tests.conftest import _create_db

    url = await _create_db(admin_dsn, "cam_test_auto_migrate")
    async with AgentManager(
        CamSettings(dsn=url, auto_migrate=True), application="auto", create_application=True
    ) as am:
        assert am.application.name == "auto"
    assert await migrate.current(url) == migrate.head_revision()

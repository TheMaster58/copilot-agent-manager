"""Async engine and session factory."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from cam.settings import SCHEMA, normalise_dsn


class Database:
    """Owns the engine. ``transaction()`` yields a session inside one transaction."""

    def __init__(self, dsn: str, *, pool_size: int = 5, echo: bool = False) -> None:
        self.dsn = normalise_dsn(dsn)
        self.engine: AsyncEngine = create_async_engine(
            self.dsn,
            pool_size=pool_size,
            echo=echo,
            pool_pre_ping=True,
            connect_args={"server_settings": {"search_path": f"{SCHEMA},public"}},
        )
        self._sessions = async_sessionmaker(self.engine, expire_on_commit=False)

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[AsyncSession]:
        async with self._sessions() as session, session.begin():
            yield session

    async def dispose(self) -> None:
        await self.engine.dispose()

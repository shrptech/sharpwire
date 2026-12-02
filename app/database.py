import logging
from collections.abc import Mapping
from functools import lru_cache
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase

from app.config import get_settings

logger = logging.getLogger(__name__)

# timestamptz storage is already UTC, but expressions like date_trunc('day', ...) use the session TimeZone.
UTC_CONNECT_ARGS = {"server_settings": {"timezone": "UTC"}}


class Base(DeclarativeBase):
    pass


@lru_cache
def get_engine() -> AsyncEngine:
    # Created on first use rather than at import, so importing models (alembic, tests) needs no database.
    settings = get_settings()
    return create_async_engine(
        settings.database_url,
        pool_pre_ping=True,
        pool_size=settings.db_pool_size,
        max_overflow=settings.db_max_overflow,
        connect_args=UTC_CONNECT_ARGS,
    )


@lru_cache
def get_session_factory() -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(get_engine(), expire_on_commit=False)


async def release_lock(connection: AsyncConnection, unlock: str, params: Mapping[str, Any]) -> None:
    """Give up a session-level advisory lock with the `unlock` statement, and never raise.

    If unlocking fails, the connection is closed for good instead of going back to the pool, where it would keep the
    lock for whoever gets it next. Closing it releases every lock it holds.
    """
    try:
        await connection.execute(text(unlock), params)
        await connection.commit()
    except Exception:
        logger.warning("Releasing an advisory lock failed: dropping its connection", exc_info=True)
        try:
            await connection.invalidate()
        except Exception:
            logger.warning("Dropping the lock's connection failed", exc_info=True)

import asyncio
import os

from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from alembic import command


async def _execute(statement: str) -> int:
    engine = create_async_engine(os.environ["DATABASE_URL"])
    try:
        async with engine.begin() as connection:
            return int((await connection.execute(text(statement))).scalar() or 0)
    finally:
        await engine.dispose()


def test_binding_logins_to_their_browser_migrates_a_database_with_logins_under_way(migrated: None) -> None:
    config = Config("alembic.ini")
    command.downgrade(config, "c02e57d23e5f")
    try:
        asyncio.run(
            _execute("INSERT INTO login_states (state, code_verifier, nonce) VALUES ('s', 'v', 'n') RETURNING 1")
        )
        # The new column takes no NULL: the login under way is dropped, and starts again.
        command.upgrade(config, "593ee0749c67")
        assert asyncio.run(_execute("SELECT count(*) FROM login_states")) == 0
    finally:
        command.upgrade(config, "head")

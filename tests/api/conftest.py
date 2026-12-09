"""Fixtures the API tests share."""

from collections.abc import AsyncIterator

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.api._deps import get_http, get_session
from app.main import create_app
from app.services import oidc, sessions
from tests.api.kanidm import FakeKanidm


@pytest.fixture
async def api(session_factory: async_sessionmaker[AsyncSession]) -> AsyncIterator[httpx.AsyncClient]:
    app = create_app()

    async def session() -> AsyncIterator[AsyncSession]:
        async with session_factory() as s:
            yield s

    app.dependency_overrides[get_session] = session
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        yield client


@pytest.fixture(autouse=True)
def fresh_discovery() -> None:
    oidc._DISCOVERY.clear()
    oidc._JWKS_CACHE.clear()
    # Every test's browser comes from the same address: each starts with no logins counted against it.
    sessions._LOGIN_STARTS.clear()


@pytest.fixture
def kanidm() -> FakeKanidm:
    return FakeKanidm()


def browser_app(session_factory: async_sessionmaker[AsyncSession], kanidm: FakeKanidm) -> FastAPI:
    """The app on the test database, with the fake Kanidm behind it."""
    app = create_app()

    async def session() -> AsyncIterator[AsyncSession]:
        async with session_factory() as s:
            yield s

    async def http() -> AsyncIterator[httpx.AsyncClient]:
        async with httpx.AsyncClient(transport=httpx.MockTransport(kanidm.handle)) as c:
            yield c

    app.dependency_overrides[get_session] = session
    app.dependency_overrides[get_http] = http
    return app


@pytest.fixture
async def browser(
    session_factory: async_sessionmaker[AsyncSession], kanidm: FakeKanidm
) -> AsyncIterator[httpx.AsyncClient]:
    # https, so the Secure cookie is sent back.
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=browser_app(session_factory, kanidm)),
        base_url="https://sharpwire.test.invalid",
    ) as c:
        yield c

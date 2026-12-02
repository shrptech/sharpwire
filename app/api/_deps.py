"""Dependencies two or more route modules share."""

import hmac
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Annotated

import httpx
from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings, get_settings
from app.database import get_session_factory
from app.errors import AppHTTPException
from app.models.session import UserSession
from app.services import sessions


async def get_session() -> AsyncIterator[AsyncSession]:
    async with get_session_factory()() as session:
        yield session


Session = Annotated[AsyncSession, Depends(get_session)]
SettingsDep = Annotated[Settings, Depends(get_settings)]

_bearer = HTTPBearer(auto_error=False)


async def get_http() -> AsyncIterator[httpx.AsyncClient]:
    """An HTTP client for calls to Kanidm. Tests replace it with one that answers as Kanidm would."""
    async with httpx.AsyncClient(timeout=10) as client:
        yield client


Http = Annotated[httpx.AsyncClient, Depends(get_http)]

SESSION_COOKIE = "sharpwire_session"
_SAFE_METHODS = ("GET", "HEAD", "OPTIONS")


@dataclass(frozen=True)
class Person:
    """A person logged in through Kanidm, in the `sharpwire` group (docs/07-security-and-observability.md#users)."""

    name: str
    session_id: uuid.UUID | None = None
    csrf_token: str = ""
    # The person's id at Kanidm, for the audit log.
    subject: str = ""


def person_from(row: UserSession) -> Person:
    return Person(name=row.name, session_id=row.id, csrf_token=row.csrf_token, subject=row.subject)


async def require_person(request: Request, session: Session) -> Person:
    """The person behind the session cookie. Every change needs one; the API token never approves or applies.

    A change (anything but GET) must also carry the session's CSRF token, in the X-CSRF-Token header or a form's
    `csrf_token` field: the cookie alone would let another site's form act for the person.
    """
    row = await sessions.find(session, request.cookies.get(SESSION_COOKIE))
    if row is None:
        raise AppHTTPException(401, "Log in to sharpwire first.", error_code="login_required")
    if request.method not in _SAFE_METHODS:
        sent = request.headers.get("x-csrf-token")
        if sent is None and request.headers.get("content-type", "").startswith("application/x-www-form-urlencoded"):
            value = (await request.form()).get("csrf_token")
            sent = value if isinstance(value, str) else None
        if not sent or not hmac.compare_digest(sent.encode(), row.csrf_token.encode()):
            raise AppHTTPException(403, "The page was out of date. Reload it and try again.", error_code="csrf_failed")
    return person_from(row)


PersonDep = Annotated[Person, Depends(require_person)]


async def require_token(
    settings: SettingsDep, credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)]
) -> None:
    """The JSON API's bearer token (API_TOKEN). It only reads."""
    token = settings.api_token.get_secret_value()
    if credentials is None or not hmac.compare_digest(credentials.credentials.encode(), token.encode()):
        raise AppHTTPException(
            401,
            "Send the API token as a Bearer token.",
            error_code="unauthorized",
            headers={"WWW-Authenticate": "Bearer"},
        )

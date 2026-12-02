"""Dependencies two or more route modules share."""

import hmac
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Annotated

from fastapi import Depends
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings, get_settings
from app.database import get_session_factory
from app.errors import AppHTTPException


async def get_session() -> AsyncIterator[AsyncSession]:
    async with get_session_factory()() as session:
        yield session


Session = Annotated[AsyncSession, Depends(get_session)]
SettingsDep = Annotated[Settings, Depends(get_settings)]

_bearer = HTTPBearer(auto_error=False)


@dataclass(frozen=True)
class Person:
    """A person logged in through Kanidm, in the `sharpwire` group (docs/07-security-and-observability.md#users)."""

    name: str
    session_id: uuid.UUID | None = None


async def require_person() -> Person:
    """Every change needs a person; the API token never approves or applies anything.

    Login is step 5d. Until it exists nobody is logged in, so every change is refused.
    """
    raise AppHTTPException(401, "Log in to sharpwire first.", error_code="login_required")


PersonDep = Annotated[Person, Depends(require_person)]


async def require_token(
    settings: SettingsDep, credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)]
) -> None:
    """The read-only API's bearer token (API_TOKEN), until the operator UI's Kanidm login (step 5)."""
    if credentials is None or not hmac.compare_digest(credentials.credentials.encode(), settings.api_token.encode()):
        raise AppHTTPException(
            401,
            "Send the API token as a Bearer token.",
            error_code="unauthorized",
            headers={"WWW-Authenticate": "Bearer"},
        )

"""Login state across the redirect, and server-side sessions (app/models/session.py)."""

import hashlib
import secrets
from datetime import UTC, datetime, timedelta

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.session import LoginState, UserSession

# A login that hasn't come back from Kanidm in this long is dropped.
LOGIN_STATE_TTL = timedelta(minutes=10)
USER_AGENT_MAX_LENGTH = 512


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def safe_next(path: str | None) -> str:
    """A path on sharpwire to return to after login. Anything else (another host, `//evil`, a scheme) is `/`."""
    if not path or not path.startswith("/") or path.startswith("//") or "\\" in path:
        return "/"
    return path


async def start_login(session: AsyncSession, code_verifier: str, nonce: str, next_path: str | None) -> str:
    """Record a login in flight and return its state, for the authorization URL."""
    state = secrets.token_urlsafe(32)
    session.add(LoginState(state=state, code_verifier=code_verifier, nonce=nonce, next_path=safe_next(next_path)))
    await session.flush()
    return state


async def take_login(session: AsyncSession, state: str) -> LoginState | None:
    """The login with this state, once: it's deleted as it's read. None when unknown or too old."""
    login = await session.get(LoginState, state, with_for_update=True)
    if login is None:
        return None
    await session.delete(login)
    await session.flush()
    if login.created_at < datetime.now(UTC) - LOGIN_STATE_TTL:
        return None
    return login


async def create(
    session: AsyncSession,
    *,
    name: str,
    subject: str,
    hours: int,
    ip_address: str | None,
    user_agent: str | None,
) -> tuple[str, UserSession]:
    """A new session and the token for its cookie. The token is never stored."""
    token = secrets.token_urlsafe(32)
    row = UserSession(
        token_hash=_hash(token),
        csrf_token=secrets.token_urlsafe(32),
        name=name,
        subject=subject,
        expires_at=datetime.now(UTC) + timedelta(hours=hours),
        ip_address=ip_address,
        user_agent=(user_agent or "")[:USER_AGENT_MAX_LENGTH] or None,
    )
    session.add(row)
    await session.flush()
    return token, row


async def find(session: AsyncSession, token: str | None) -> UserSession | None:
    """The live session for a cookie's token, or None."""
    if not token:
        return None
    row = await session.scalar(select(UserSession).where(UserSession.token_hash == _hash(token)))
    if row is None or row.expires_at <= datetime.now(UTC):
        return None
    return row


async def end(session: AsyncSession, row: UserSession) -> None:
    await session.delete(row)
    await session.flush()


async def clean_up(session: AsyncSession) -> None:
    """Drop expired sessions and stale logins."""
    now = datetime.now(UTC)
    await session.execute(delete(UserSession).where(UserSession.expires_at <= now))
    await session.execute(delete(LoginState).where(LoginState.created_at < now - LOGIN_STATE_TTL))

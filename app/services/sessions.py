"""Login state across the redirect, and server-side sessions (app/models/session.py)."""

import hashlib
import hmac
import secrets
import time
from collections import deque
from datetime import UTC, datetime, timedelta
from ipaddress import ip_address, ip_network

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.session import LoginState, UserSession

# A login that hasn't come back from Kanidm in this long is dropped.
LOGIN_STATE_TTL = timedelta(minutes=10)
# Logins in flight at once. /login is open to anyone, so its rows are capped (and cleaned up every worker tick).
MAX_LOGINS_IN_FLIGHT = 1000
# Logins one client may start within LOGIN_STATE_TTL, far below the cap above: one address can't use it up and lock
# everyone else out. Counted in this process (there is one controller); a restart forgets the counts.
MAX_LOGINS_PER_CLIENT = 20
# Clients remembered at once. Past it the oldest is forgotten, so the table can't be grown without bound.
_MAX_CLIENTS = 10_000
# Client -> when it started its recent logins (monotonic seconds), oldest client first.
_LOGIN_STARTS: dict[str, deque[float]] = {}


class TooManyLogins(Exception):
    """More logins are in flight than any real team starts in ten minutes."""


def _client_key(address: str | None) -> str:
    """What the limit counts by: an IPv4 address, or an IPv6 /64 (one customer line has a whole one)."""
    try:
        ip = ip_address(address or "")
    except ValueError:
        return "unknown"
    return str(ip) if ip.version == 4 else str(ip_network(f"{ip}/64", strict=False).network_address)


def allow_login(address: str | None) -> bool:
    """Count a login this client starts. False once it has started MAX_LOGINS_PER_CLIENT within LOGIN_STATE_TTL."""
    now, key = time.monotonic(), _client_key(address)
    starts = _LOGIN_STARTS.pop(key, deque())
    while starts and starts[0] <= now - LOGIN_STATE_TTL.total_seconds():
        starts.popleft()
    allowed = len(starts) < MAX_LOGINS_PER_CLIENT
    if allowed:
        starts.append(now)
    if starts:
        _LOGIN_STARTS[key] = starts
    while len(_LOGIN_STARTS) > _MAX_CLIENTS:
        del _LOGIN_STARTS[next(iter(_LOGIN_STARTS))]
    return allowed


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def safe_next(path: str | None) -> str:
    """A path on sharpwire to return to after login. Anything else (another host, `//evil`, a scheme) is `/`."""
    if not path or not path.startswith("/") or path.startswith("//") or "\\" in path:
        return "/"
    return path


async def start_login(session: AsyncSession, code_verifier: str, nonce: str, next_path: str | None) -> tuple[str, str]:
    """Record a login in flight. Returns its state, for the authorization URL, and a value for the browser's login
    cookie: the callback is accepted only from the browser that started the login."""
    # Only those still usable: a stale row waiting for the worker's clean-up holds no place.
    fresh = LoginState.created_at >= datetime.now(UTC) - LOGIN_STATE_TTL
    live = await session.scalar(select(func.count()).select_from(LoginState).where(fresh))
    if (live or 0) >= MAX_LOGINS_IN_FLIGHT:
        raise TooManyLogins()
    state, browser = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    session.add(
        LoginState(
            state=state,
            code_verifier=code_verifier,
            nonce=nonce,
            next_path=safe_next(next_path),
            browser_hash=_hash(browser),
        )
    )
    await session.flush()
    return state, browser


async def take_login(session: AsyncSession, state: str, browser: str | None) -> LoginState | None:
    """The login with this state, once: it's deleted as it's read. None when unknown, too old, or the callback came
    from another browser than the one that started it."""
    login = await session.get(LoginState, state, with_for_update=True)
    if login is None:
        return None
    await session.delete(login)
    await session.flush()
    if login.created_at < datetime.now(UTC) - LOGIN_STATE_TTL:
        return None
    if not browser or not hmac.compare_digest(_hash(browser), login.browser_hash):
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
        user_agent=user_agent,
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

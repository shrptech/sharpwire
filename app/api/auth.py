"""Staff login through Kanidm OIDC with PKCE (docs/07-security-and-observability.md#users).

/login sends the browser to Kanidm with a fresh state, nonce and PKCE challenge, kept in login_states. Kanidm sends
it back to /auth/callback, which takes the login state once, exchanges the code, verifies the ID token and requires
the `sharpwire` group, then opens a server-side session in an HttpOnly cookie. Every login and logout is audited.
"""

import logging
import secrets
from typing import Annotated

from fastapi import APIRouter, Query, Request
from fastapi.responses import RedirectResponse

from app.api._audit import client
from app.api._deps import SESSION_COOKIE, Http, Person, PersonDep, Session, SettingsDep
from app.errors import AppHTTPException
from app.models.session import UserSession
from app.services import audit, oidc, sessions

logger = logging.getLogger(__name__)

router = APIRouter(tags=["auth"])


def _redirect_uri(public_url: str) -> str:
    return public_url.rstrip("/") + "/auth/callback"


@router.get("/login")
async def login(
    session: Session, settings: SettingsDep, http: Http, next: Annotated[str | None, Query()] = None
) -> RedirectResponse:
    try:
        ep = await oidc.endpoints(http, settings.oidc_issuer)
    except oidc.OidcError as exc:
        raise AppHTTPException(
            502, "Kanidm can't be reached. Try again in a minute.", error_code="idp_unreachable"
        ) from exc
    verifier, challenge = oidc.pkce_pair()
    nonce = secrets.token_urlsafe(32)
    state = await sessions.start_login(session, verifier, nonce, next)
    await session.commit()
    url = oidc.authorization_url(
        ep,
        client_id=settings.oidc_client_id,
        redirect_uri=_redirect_uri(settings.public_url),
        state=state,
        nonce=nonce,
        challenge=challenge,
    )
    return RedirectResponse(url, status_code=303)


@router.get("/auth/callback")
async def callback(
    request: Request,
    session: Session,
    settings: SettingsDep,
    http: Http,
    state: str = "",
    code: str = "",
    error: str = "",
) -> RedirectResponse:
    login = await sessions.take_login(session, state) if state else None
    await session.commit()
    if error or not code:
        raise AppHTTPException(400, "Kanidm didn't log you in. Try again.", error_code="login_failed")
    if login is None:
        raise AppHTTPException(
            400, "That login took too long or was already used. Log in again.", error_code="login_expired"
        )
    try:
        ep = await oidc.endpoints(http, settings.oidc_issuer)
        id_token = await oidc.exchange_code(
            http,
            ep,
            code=code,
            code_verifier=login.code_verifier,
            redirect_uri=_redirect_uri(settings.public_url),
            client_id=settings.oidc_client_id,
            client_secret=settings.oidc_client_secret,
        )
        claims = await oidc.verify_id_token(http, ep, id_token, audience=settings.oidc_client_id, nonce=login.nonce)
    except oidc.OidcError as exc:
        # The reason goes to the log, never to the browser.
        logger.warning("Login failed", exc_info=True)
        raise AppHTTPException(400, "The login couldn't be verified. Try again.", error_code="login_failed") from exc
    name = oidc.person_name(claims)
    if not oidc.in_group(claims, settings.oidc_group):
        raise AppHTTPException(
            403,
            f"{name} isn't in the Kanidm group {settings.oidc_group}. Ask an admin to add you.",
            error_code="not_in_group",
        )
    token, row = await sessions.create(
        session,
        name=name,
        subject=str(claims.get("sub", "")),
        hours=settings.session_hours,
        ip_address=request.headers.get("x-real-ip") or (request.client.host if request.client else None),
        user_agent=request.headers.get("user-agent"),
    )
    await audit.record(session, client(request, Person(name=name, session_id=row.id)), "login", "session", row.id)
    await session.commit()
    response = RedirectResponse(login.next_path, status_code=303)
    response.set_cookie(
        SESSION_COOKIE,
        token,
        max_age=settings.session_hours * 3600,
        httponly=True,
        secure=settings.public_url.startswith("https://"),
        samesite="lax",
        path="/",
    )
    return response


@router.post("/logout")
async def logout(request: Request, session: Session, person: PersonDep) -> RedirectResponse:
    row = await session.get(UserSession, person.session_id)
    if row is not None:
        await sessions.end(session, row)
    if person.session_id is not None:
        await audit.record(session, client(request, person), "logout", "session", person.session_id)
    await session.commit()
    response = RedirectResponse("/", status_code=303)
    response.delete_cookie(SESSION_COOKIE, path="/")
    return response


@router.get("/me")
async def me(person: PersonDep) -> dict[str, str]:
    """Who's logged in, and the CSRF token their changes must carry."""
    return {"name": person.name, "csrf_token": person.csrf_token}

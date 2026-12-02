"""Login through Kanidm OIDC, against a fake Kanidm that signs ES256 ID tokens and checks PKCE (app/api/auth.py)."""

import base64
import hashlib
import hmac
import html
import json
import logging
import time
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric import ec
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import get_settings
from app.models.audit import AuditLog
from app.models.session import LoginState, UserSession
from app.services import oidc, sessions
from tests.api.kanidm import KID, FakeKanidm, log_in
from tests.api.test_api import TOKEN
from tests.api.test_approvals import drift

UNVERIFIED = "The login couldn't be verified. Try again."
EXPIRED = "That login took too long or was already used. Log in again."


def hs256(claims: dict[str, object], key: bytes) -> str:
    """An HS256 token by hand: PyJWT won't sign with a key that looks like a public one."""

    def b64(data: bytes) -> str:
        return base64.urlsafe_b64encode(data).rstrip(b"=").decode()

    signed = (
        f"{b64(json.dumps({'alg': 'HS256', 'typ': 'JWT', 'kid': KID}).encode())}.{b64(json.dumps(claims).encode())}"
    )
    return f"{signed}.{b64(hmac.new(key, signed.encode(), hashlib.sha256).digest())}"


def refused(response: httpx.Response, status_code: int, message: str) -> bool:
    """A login failure is a small page that says what to do, with a way to try again: never the API's JSON."""
    page = html.unescape(response.text)
    return (
        response.status_code == status_code
        and response.headers["content-type"].startswith("text/html")
        and message in page
        and 'href="/login"' in page
    )


async def test_a_member_of_the_group_logs_in_and_can_approve(
    browser: httpx.AsyncClient, kanidm: FakeKanidm, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    plan_id = await drift(session_factory)

    back = await log_in(browser, kanidm, "/plans")

    assert back.status_code == 303 and back.headers["location"] == "/plans"
    cookie = back.headers["set-cookie"].lower()
    assert "httponly" in cookie and "secure" in cookie and "samesite=lax" in cookie
    me = (await browser.get("/me")).json()
    assert me["name"] == "ada"
    approved = await browser.post(f"/api/plans/{plan_id}/approve", headers={"X-CSRF-Token": me["csrf_token"]})
    assert approved.status_code == 200 and approved.json()["decided_by"] == "ada"
    async with session_factory() as s:
        entries = [(a.action, a.actor) for a in await s.scalars(select(AuditLog).order_by(AuditLog.occurred_at))]
        stored = await s.scalar(select(UserSession))
    assert entries == [("login", "ada"), ("approve", "ada")]
    # Only the token's hash is stored.
    assert stored is not None and stored.token_hash not in back.headers["set-cookie"]


async def test_a_change_without_the_csrf_token_is_refused(
    browser: httpx.AsyncClient, kanidm: FakeKanidm, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    plan_id = await drift(session_factory)
    await log_in(browser, kanidm)
    for headers in ({}, {"X-CSRF-Token": "wrong"}):
        response = await browser.post(f"/api/plans/{plan_id}/approve", headers=headers)
        assert response.status_code == 403 and response.json()["error_code"] == "csrf_failed"
    # A form's csrf_token field works as well as the header.
    me = (await browser.get("/me")).json()
    form = await browser.post(f"/api/plans/{plan_id}/approve", data={"csrf_token": me["csrf_token"]})
    assert form.status_code == 200


async def test_someone_outside_the_group_is_refused(
    browser: httpx.AsyncClient, kanidm: FakeKanidm, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    kanidm.claims["groups"] = ["idm_all_persons@idm.test.invalid"]
    response = await log_in(browser, kanidm)
    assert refused(response, 403, "ada isn't in the Kanidm group sharpwire. Ask an admin to add you.")
    async with session_factory() as s:
        assert await s.scalar(select(UserSession)) is None


@pytest.mark.parametrize(
    ("tamper", "logged"),
    [
        ("nonce", "minted for another login"),
        ("signature", "Signature verification failed"),
        ("audience", "Audience doesn't match"),
        ("issuer", "Invalid issuer"),
        ("expired", "Signature has expired"),
        ("no kid", "header has no kid"),
        ("unknown kid", "No signing key with kid"),
        ("hs256", "The specified alg value is not allowed"),
        ("no sub", 'missing the "sub" claim'),
        ("nobody", "names nobody"),
    ],
)
async def test_a_token_that_doesnt_verify_is_refused(
    browser: httpx.AsyncClient, kanidm: FakeKanidm, caplog: pytest.LogCaptureFixture, tamper: str, logged: str
) -> None:
    if tamper == "nonce":
        kanidm.nonce_override = "a-nonce-from-another-login"
    elif tamper == "signature":
        kanidm.sign_with = ec.generate_private_key(ec.SECP256R1())  # same kid, another key
    elif tamper == "audience":
        kanidm.claims["aud"] = "another-client"
    elif tamper == "issuer":
        kanidm.claims["iss"] = "https://idm.elsewhere.invalid/oauth2/openid/sharpwire"
    elif tamper == "expired":
        kanidm.claims["exp"] = int(time.time()) - 3600
    elif tamper == "no kid":
        kanidm.kid = None
    elif tamper == "unknown kid":
        kanidm.kid = "another-key"
    elif tamper == "hs256":
        # The classic forgery: HS256, keyed with the public key anyone can read from the JWKS.
        kanidm.mint = lambda claims: hs256(claims, json.dumps(kanidm.jwk()).encode())
    elif tamper == "no sub":
        kanidm.claims["sub"] = None
    else:
        kanidm.claims["preferred_username"] = "  "
    with caplog.at_level(logging.WARNING, logger="app.api.auth"):
        response = await log_in(browser, kanidm)
    # The page says the same for each; why is in the log only.
    assert refused(response, 400, UNVERIFIED)
    assert logged in caplog.text and logged not in response.text
    assert (await browser.get("/me")).status_code == 401


async def test_a_login_state_is_used_once_and_expires(
    browser: httpx.AsyncClient, kanidm: FakeKanidm, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    start = await browser.get("/login")
    back = kanidm.authorize(start.headers["location"])
    assert (await browser.get(back)).status_code == 303
    again = await browser.get(back)
    assert refused(again, 400, EXPIRED)

    start = await browser.get("/login")
    back = kanidm.authorize(start.headers["location"])
    async with session_factory.begin() as s:
        await s.execute(update(LoginState).values(created_at=datetime.now(UTC) - timedelta(minutes=11)))
    late = await browser.get(back)
    assert refused(late, 400, EXPIRED)


@pytest.mark.parametrize("next_path", ["//evil.example/x", "https://evil.example", "/\\evil.example", ""])
async def test_login_only_returns_to_sharpwire(browser: httpx.AsyncClient, kanidm: FakeKanidm, next_path: str) -> None:
    back = await log_in(browser, kanidm, next_path)
    assert back.headers["location"] == "/"


async def test_an_expired_session_and_a_logged_out_one_are_refused(
    browser: httpx.AsyncClient, kanidm: FakeKanidm, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    await log_in(browser, kanidm)
    csrf = (await browser.get("/me")).json()["csrf_token"]
    out = await browser.post("/logout", headers={"X-CSRF-Token": csrf})
    assert out.status_code == 303 and out.headers["location"] == "/"
    assert 'sharpwire_session=""' in out.headers["set-cookie"]
    assert (await browser.get("/me")).status_code == 401

    await log_in(browser, kanidm)
    async with session_factory.begin() as s:
        await s.execute(update(UserSession).values(expires_at=datetime.now(UTC) - timedelta(seconds=1)))
    assert (await browser.get("/me")).json()["error_code"] == "login_required"
    async with session_factory() as s:
        actions = list(await s.scalars(select(AuditLog.action).order_by(AuditLog.occurred_at)))
    assert actions == ["login", "logout", "login"]


async def test_kanidm_unreachable_is_a_502_and_logged(
    browser: httpx.AsyncClient, kanidm: FakeKanidm, caplog: pytest.LogCaptureFixture
) -> None:
    kanidm.down = True
    with caplog.at_level(logging.WARNING, logger="app.api.auth"):
        response = await browser.get("/login")
    assert refused(response, 502, "Kanidm can't be reached. Try again in a minute.")
    assert "Kanidm's discovery document couldn't be read" in caplog.text
    # The cause is logged with it, not only that it failed.
    assert "ConnectError" in caplog.text


@pytest.mark.parametrize("document", [["not", "an", "object"], "text", 7])
async def test_a_discovery_document_that_isnt_an_object_is_a_502_not_a_500(
    browser: httpx.AsyncClient, kanidm: FakeKanidm, document: object
) -> None:
    kanidm.discovery = document
    response = await browser.get("/login")
    assert refused(response, 502, "Kanidm can't be reached.")


async def test_a_jwks_that_isnt_an_object_is_an_oidc_error() -> None:
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, json=[]))) as http:
        with pytest.raises(oidc.OidcError, match="isn't a JSON object"):
            await oidc._jwk(http, "https://idm.example/jwks", "kid")


@pytest.mark.parametrize("query", ["error=access_denied", "code=", ""])
async def test_a_callback_with_an_error_or_no_code_fails_and_uses_up_the_login(
    browser: httpx.AsyncClient, kanidm: FakeKanidm, session_factory: async_sessionmaker[AsyncSession], query: str
) -> None:
    start = await browser.get("/login")
    back = kanidm.authorize(start.headers["location"])
    state = back.split("state=")[1].split("&")[0]

    response = await browser.get(f"/auth/callback?state={state}&{query}")

    assert refused(response, 400, "Kanidm didn't log you in. Try again.")
    async with session_factory() as s:
        assert await s.scalar(select(LoginState)) is None and await s.scalar(select(UserSession)) is None
    # The state is spent: the real callback can't be replayed after it.
    assert refused(await browser.get(back), 400, EXPIRED)


async def test_a_callback_with_no_state_is_refused(browser: httpx.AsyncClient) -> None:
    assert refused(await browser.get("/auth/callback?code=abc"), 400, EXPIRED)
    assert refused(await browser.get("/auth/callback"), 400, "Kanidm didn't log you in.")


async def test_logout_without_the_csrf_token_keeps_the_session(
    browser: httpx.AsyncClient, kanidm: FakeKanidm, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    await log_in(browser, kanidm)
    for headers in ({}, {"X-CSRF-Token": "wrong"}):
        out = await browser.post("/logout", headers=headers)
        assert out.status_code == 303 and out.headers["location"] == "/?error=csrf_failed"
        assert "set-cookie" not in out.headers
    assert (await browser.get("/me")).status_code == 200
    assert "The page was out of date" in (await browser.get("/?error=csrf_failed")).text
    async with session_factory() as s:
        assert list(await s.scalars(select(AuditLog.action))) == ["login"]


async def test_logout_without_a_session_clears_the_cookie_and_goes_home(
    browser: httpx.AsyncClient, kanidm: FakeKanidm, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    # Never logged in, and a session that expired while the page was open: neither is an error page.
    out = await browser.post("/logout")
    assert out.status_code == 303 and out.headers["location"] == "/"
    await log_in(browser, kanidm)
    async with session_factory.begin() as s:
        await s.execute(update(UserSession).values(expires_at=datetime.now(UTC) - timedelta(seconds=1)))
    out = await browser.post("/logout", data={"csrf_token": "whatever the stale page had"})
    assert out.status_code == 303 and out.headers["location"] == "/"
    assert 'sharpwire_session=""' in out.headers["set-cookie"]
    async with session_factory() as s:
        assert list(await s.scalars(select(AuditLog.action))) == ["login"]


async def test_the_api_token_is_no_login(browser: httpx.AsyncClient) -> None:
    assert (await browser.get("/me", headers=TOKEN)).status_code == 401


def test_group_membership_reads_kanidm_spns() -> None:
    assert oidc.in_group({"groups": ["sharpwire@idm.example.org"]}, "sharpwire")
    assert oidc.in_group({"groups": ["sharpwire"]}, "sharpwire")
    assert not oidc.in_group({"groups": ["sharpwire-readers@idm.example.org"]}, "sharpwire")
    assert not oidc.in_group({"groups": "sharpwire"}, "sharpwire")
    assert not oidc.in_group({}, "sharpwire")


async def test_a_discovery_document_naming_another_issuer_is_refused() -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "issuer": "https://other.example",
                "authorization_endpoint": "https://x/a",
                "token_endpoint": "https://x/t",
                "jwks_uri": "https://x/j",
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        with pytest.raises(oidc.OidcError, match="names the issuer"):
            await oidc.endpoints(http, "https://idm.example/oauth2/openid/sw")
        with pytest.raises(oidc.OidcError, match="must be HTTPS"):
            await oidc.endpoints(http, "http://idm.example/oauth2/openid/sw")


# --- What the security review found --------------------------------------------------------------------------------


async def test_a_callback_from_another_browser_is_refused(
    browser: httpx.AsyncClient, kanidm: FakeKanidm, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    start = await browser.get("/login")
    back = kanidm.authorize(start.headers["location"])
    async with httpx.AsyncClient(transport=browser._transport, base_url=str(browser.base_url)) as other:
        response = await other.get(back)
    assert refused(response, 400, EXPIRED)
    async with session_factory() as s:
        assert await s.scalar(select(UserSession)) is None


async def test_logins_in_flight_are_capped(
    browser: httpx.AsyncClient, session_factory: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sessions, "MAX_LOGINS_IN_FLIGHT", 2)
    assert (await browser.get("/login")).status_code == 303
    assert (await browser.get("/login")).status_code == 303
    third = await browser.get("/login")
    assert refused(third, 429, "Too many logins are in progress. Try again in a few minutes.")

    # Logins nobody finished in time hold no place, even before the worker has deleted them.
    async with session_factory.begin() as s:
        await s.execute(update(LoginState).values(created_at=datetime.now(UTC) - timedelta(minutes=11)))
    assert (await browser.get("/login")).status_code == 303


async def test_one_client_cant_use_up_the_logins_in_flight(
    session_factory: async_sessionmaker[AsyncSession], kanidm: FakeKanidm, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.api.conftest import browser_app

    monkeypatch.setattr(sessions, "MAX_LOGINS_PER_CLIENT", 3)
    app = browser_app(session_factory, kanidm)

    def client(address: str, **headers: str) -> httpx.AsyncClient:
        transport = httpx.ASGITransport(app=app, client=(address, 4000))
        return httpx.AsyncClient(transport=transport, base_url="https://sharpwire.test.invalid", headers=headers)

    async with client("198.51.100.9") as flooder, client("203.0.113.5") as ada:
        assert [(await flooder.get("/login")).status_code for _ in range(5)] == [303, 303, 303, 429, 429]
        assert refused(await flooder.get("/login"), 429, "Too many logins are in progress.")
        # A header anyone can send doesn't get the flooder a fresh count.
        assert (await flooder.get("/login", headers={"X-Real-IP": "192.0.2.1"})).status_code == 429
        # Everyone else still logs in.
        assert (await ada.get("/login")).status_code == 303
    async with session_factory() as s:
        assert len(list(await s.scalars(select(LoginState)))) == 4

    # Behind the proxy every request has its address: the limit counts by X-Real-IP, which only it is believed for.
    async with client("127.0.0.1") as proxy:
        for _ in range(3):
            assert (await proxy.get("/login", headers={"X-Real-IP": "192.0.2.1"})).status_code == 303
        assert (await proxy.get("/login", headers={"X-Real-IP": "192.0.2.1"})).status_code == 429
        assert (await proxy.get("/login", headers={"X-Real-IP": "192.0.2.2"})).status_code == 303


def test_the_login_limit_counts_an_ipv6_64_as_one_client_and_forgets_after_the_ttl(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sessions, "MAX_LOGINS_PER_CLIENT", 2)
    now = [1000.0]
    monkeypatch.setattr(sessions.time, "monotonic", lambda: now[0])

    assert sessions.allow_login("2001:db8:1:2::1") and sessions.allow_login("2001:db8:1:2:ffff::9")
    assert not sessions.allow_login("2001:db8:1:2::3")
    assert sessions.allow_login("2001:db8:1:3::1")
    assert sessions.allow_login(None) and sessions.allow_login("not an address") and not sessions.allow_login(None)

    now[0] += sessions.LOGIN_STATE_TTL.total_seconds() + 1
    assert sessions.allow_login("2001:db8:1:2::3")
    # Clients with nothing recent are dropped, and the table never outgrows its bound.
    monkeypatch.setattr(sessions, "_MAX_CLIENTS", 3)
    for n in range(10):
        sessions.allow_login(f"192.0.2.{n}")
    assert list(sessions._LOGIN_STARTS) == ["192.0.2.7", "192.0.2.8", "192.0.2.9"]


async def test_the_audit_log_records_kanidms_subject_and_refused_logins(
    browser: httpx.AsyncClient, kanidm: FakeKanidm, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    kanidm.claims["groups"] = []
    await log_in(browser, kanidm)
    kanidm.claims["groups"] = ["sharpwire@idm.test.invalid"]
    await log_in(browser, kanidm)
    async with session_factory() as s:
        entries = [
            (a.action, a.actor, a.actor_subject)
            for a in await s.scalars(select(AuditLog).order_by(AuditLog.occurred_at))
        ]
    subject = "00000000-aaaa-bbbb-cccc-000000000001"
    assert entries == [("login_refused", "ada", subject), ("login", "ada", subject)]
    # The API serves the subject too: it's what tells two people apart after a rename.
    served = (await browser.get("/api/audit", headers=TOKEN)).json()["items"]
    assert [(e["action"], e["actor_subject"]) for e in served] == [("login", subject), ("login_refused", subject)]


async def test_a_new_login_ends_the_session_it_replaces(
    browser: httpx.AsyncClient, kanidm: FakeKanidm, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    await log_in(browser, kanidm)
    first = browser.cookies.get("sharpwire_session")
    await log_in(browser, kanidm)
    async with session_factory() as s:
        assert len(list(await s.scalars(select(UserSession)))) == 1
    browser.cookies.set("sharpwire_session", first or "", domain="sharpwire.test.invalid")
    assert (await browser.get("/me")).status_code == 401


async def test_pages_arent_cached_and_https_is_strict(browser: httpx.AsyncClient, kanidm: FakeKanidm) -> None:
    await log_in(browser, kanidm)
    me = await browser.get("/me")
    assert me.headers["cache-control"] == "no-store" and "max-age" in me.headers["strict-transport-security"]
    css = await browser.get("/static/app.css")
    assert "cache-control" not in css.headers or css.headers["cache-control"] != "no-store"


def test_x_real_ip_is_believed_only_from_a_trusted_proxy() -> None:
    from starlette.requests import Request

    from app.api._audit import client_ip

    def request(peer: str, header: str | None) -> Request:
        headers = [(b"x-real-ip", header.encode())] if header else []
        return Request({"type": "http", "headers": headers, "client": (peer, 1234)})

    assert client_ip(request("127.0.0.1", "192.0.2.7")) == "192.0.2.7"
    assert client_ip(request("198.51.100.9", "192.0.2.7")) == "198.51.100.9"
    assert client_ip(request("127.0.0.1", "10.0.0.1 <b>forged</b>")) == "127.0.0.1"


def test_public_url_must_be_https_off_localhost() -> None:
    from pydantic import ValidationError

    from app.config import Settings

    with pytest.raises(ValidationError, match="PUBLIC_URL must be https"):
        Settings(public_url="http://sharpwire.example.org")
    local = Settings(public_url="http://localhost:8000")
    assert local.public_url == "http://localhost:8000" and not local.secure_cookies
    assert Settings(public_url="https://sharpwire.example.org").secure_cookies


async def test_a_local_http_issuer_still_needs_local_endpoints() -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "issuer": "http://localhost:8443/oauth2/openid/sw",
                "authorization_endpoint": "http://localhost:8443/a",
                "token_endpoint": "http://elsewhere.example/token",
                "jwks_uri": "http://localhost:8443/j",
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        with pytest.raises(oidc.OidcError, match="token_endpoint that isn't HTTPS"):
            await oidc.endpoints(http, "http://localhost:8443/oauth2/openid/sw")


async def test_the_worker_tick_cleans_up_old_logins_and_sessions(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    from app.jobs import worker

    async with session_factory.begin() as s:
        s.add(
            LoginState(
                state="old",
                code_verifier="v",
                nonce="n",
                browser_hash="h",
                created_at=datetime.now(UTC) - timedelta(hours=1),
            )
        )
        s.add(
            UserSession(
                token_hash="t",
                csrf_token="c",
                name="ada",
                subject="x",
                expires_at=datetime.now(UTC) - timedelta(seconds=1),
            )
        )
    await worker.tick(session_factory, get_settings())
    async with session_factory() as s:
        assert await s.scalar(select(LoginState)) is None and await s.scalar(select(UserSession)) is None

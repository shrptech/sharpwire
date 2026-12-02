"""Login through Kanidm OIDC, against a fake Kanidm that signs ES256 ID tokens and checks PKCE (app/api/auth.py)."""

from datetime import UTC, datetime, timedelta

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric import ec
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import get_settings
from app.models.audit import AuditLog
from app.models.session import LoginState, UserSession
from app.services import oidc
from tests.api.kanidm import FakeKanidm, log_in
from tests.api.test_api import TOKEN
from tests.api.test_approvals import drift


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
    assert response.status_code == 403
    assert response.json() == {
        "detail": "ada isn't in the Kanidm group sharpwire. Ask an admin to add you.",
        "error_code": "not_in_group",
    }
    async with session_factory() as s:
        assert await s.scalar(select(UserSession)) is None


@pytest.mark.parametrize(
    "tamper",
    ["nonce", "signature", "audience"],
)
async def test_a_token_that_doesnt_verify_is_refused(
    browser: httpx.AsyncClient, kanidm: FakeKanidm, tamper: str
) -> None:
    if tamper == "nonce":
        kanidm.nonce_override = "a-nonce-from-another-login"
    elif tamper == "signature":
        kanidm.sign_with = ec.generate_private_key(ec.SECP256R1())  # same kid, another key
    else:
        kanidm.claims["aud"] = "another-client"
    response = await log_in(browser, kanidm)
    assert response.status_code == 400 and response.json()["error_code"] == "login_failed"
    assert (await browser.get("/me")).status_code == 401


async def test_a_login_state_is_used_once_and_expires(
    browser: httpx.AsyncClient, kanidm: FakeKanidm, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    start = await browser.get("/login")
    back = kanidm.authorize(start.headers["location"])
    assert (await browser.get(back)).status_code == 303
    again = await browser.get(back)
    assert again.status_code == 400 and again.json()["error_code"] == "login_expired"

    start = await browser.get("/login")
    back = kanidm.authorize(start.headers["location"])
    async with session_factory.begin() as s:
        await s.execute(update(LoginState).values(created_at=datetime.now(UTC) - timedelta(minutes=11)))
    late = await browser.get(back)
    assert late.status_code == 400 and late.json()["error_code"] == "login_expired"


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
    assert out.status_code == 303
    assert (await browser.get("/me")).status_code == 401

    await log_in(browser, kanidm)
    async with session_factory.begin() as s:
        await s.execute(update(UserSession).values(expires_at=datetime.now(UTC) - timedelta(seconds=1)))
    assert (await browser.get("/me")).json()["error_code"] == "login_required"
    async with session_factory() as s:
        actions = list(await s.scalars(select(AuditLog.action).order_by(AuditLog.occurred_at)))
    assert actions == ["login", "logout", "login"]


async def test_kanidm_unreachable_is_a_502(browser: httpx.AsyncClient, kanidm: FakeKanidm) -> None:
    kanidm.down = True
    response = await browser.get("/login")
    assert response.status_code == 502 and response.json()["error_code"] == "idp_unreachable"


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
    assert response.status_code == 400 and response.json()["error_code"] == "login_expired"
    async with session_factory() as s:
        assert await s.scalar(select(UserSession)) is None


async def test_logins_in_flight_are_capped(
    browser: httpx.AsyncClient, session_factory: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.services import sessions

    monkeypatch.setattr(sessions, "MAX_LOGINS_IN_FLIGHT", 2)
    assert (await browser.get("/login")).status_code == 303
    assert (await browser.get("/login")).status_code == 303
    third = await browser.get("/login")
    assert third.status_code == 429 and third.json()["error_code"] == "too_many_logins"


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
    assert Settings(public_url="http://localhost:8000").public_url == "http://localhost:8000"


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

"""Login through Kanidm OIDC, against a fake Kanidm that signs ES256 ID tokens and checks PKCE (app/api/auth.py)."""

import base64
import hashlib
import time
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import ec
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.api._deps import get_http, get_session
from app.config import get_settings
from app.main import create_app
from app.models.audit import AuditLog
from app.models.session import LoginState, UserSession
from app.services import oidc
from tests.api.test_api import TOKEN
from tests.api.test_approvals import drift

ISSUER = get_settings().oidc_issuer
KID = "kanidm-1"


class FakeKanidm:
    """Discovery, JWKS and the token endpoint, as Kanidm answers them."""

    def __init__(self) -> None:
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.codes: dict[str, dict[str, Any]] = {}
        self.claims: dict[str, Any] = {"preferred_username": "ada", "groups": ["sharpwire@idm.test.invalid"]}
        self.sign_with: Any = self.key
        self.nonce_override: str | None = None
        self.down = False

    def jwk(self) -> dict[str, Any]:
        numbers = self.key.public_key().public_numbers()

        def b64(n: int) -> str:
            return base64.urlsafe_b64encode(n.to_bytes(32, "big")).rstrip(b"=").decode()

        return {"kty": "EC", "crv": "P-256", "kid": KID, "x": b64(numbers.x), "y": b64(numbers.y), "use": "sig"}

    def authorize(self, url: str) -> str:
        """What the browser does at Kanidm: log in, come back with a code bound to the challenge and nonce."""
        query = {k: v[0] for k, v in parse_qs(urlparse(url).query).items()}
        assert query["code_challenge_method"] == "S256" and query["scope"] == "openid profile groups"
        code = uuid.uuid4().hex
        self.codes[code] = {"challenge": query["code_challenge"], "nonce": query["nonce"]}
        return f"/auth/callback?state={query['state']}&code={code}"

    def handle(self, request: httpx.Request) -> httpx.Response:
        if self.down:
            raise httpx.ConnectError("down")
        path = request.url.path
        if path.endswith("/.well-known/openid-configuration"):
            base = ISSUER.rstrip("/")
            return httpx.Response(
                200,
                json={
                    "issuer": ISSUER,
                    "authorization_endpoint": f"{base}/authorize",
                    "token_endpoint": f"{base}/token",
                    "jwks_uri": f"{base}/jwks",
                },
            )
        if path.endswith("/jwks"):
            return httpx.Response(200, json={"keys": [self.jwk()]})
        if path.endswith("/token"):
            form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
            issued = self.codes.pop(form["code"], None)
            digest = hashlib.sha256(form["code_verifier"].encode()).digest()
            challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
            if (
                issued is None
                or issued["challenge"] != challenge
                or form["client_secret"] != get_settings().oidc_client_secret
            ):
                return httpx.Response(400, json={"error": "invalid_grant"})
            now = int(time.time())
            claims = {
                "iss": ISSUER,
                "aud": get_settings().oidc_client_id,
                "sub": "00000000-aaaa-bbbb-cccc-000000000001",
                "iat": now,
                "exp": now + 300,
                "nonce": self.nonce_override or issued["nonce"],
                **self.claims,
            }
            token = jwt.encode(claims, self.sign_with, algorithm="ES256", headers={"kid": KID})
            return httpx.Response(200, json={"id_token": token, "access_token": "unused", "token_type": "Bearer"})
        return httpx.Response(404)


@pytest.fixture(autouse=True)
def fresh_discovery() -> None:
    oidc._DISCOVERY.clear()
    oidc._JWKS_CACHE.clear()


@pytest.fixture
def kanidm() -> FakeKanidm:
    return FakeKanidm()


@pytest.fixture
async def browser(
    session_factory: async_sessionmaker[AsyncSession], kanidm: FakeKanidm
) -> AsyncIterator[httpx.AsyncClient]:
    app = create_app()

    async def session() -> AsyncIterator[AsyncSession]:
        async with session_factory() as s:
            yield s

    async def http() -> AsyncIterator[httpx.AsyncClient]:
        async with httpx.AsyncClient(transport=httpx.MockTransport(kanidm.handle)) as c:
            yield c

    app.dependency_overrides[get_session] = session
    app.dependency_overrides[get_http] = http
    # https, so the Secure cookie is sent back.
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://sharpwire.test.invalid"
    ) as c:
        yield c


async def log_in(browser: httpx.AsyncClient, kanidm: FakeKanidm, next_path: str = "/") -> httpx.Response:
    start = await browser.get("/login", params={"next": next_path})
    assert start.status_code == 303
    return await browser.get(kanidm.authorize(start.headers["location"]))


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

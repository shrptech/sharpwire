"""A fake Kanidm for the login and UI tests: discovery, JWKS and a token endpoint that signs ES256 and checks PKCE."""

import base64
import hashlib
import time
import uuid
from collections.abc import Callable
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx
import jwt
from cryptography.hazmat.primitives.asymmetric import ec

from app.config import get_settings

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
        # For forged tokens: the header's kid (None leaves it out), and another way to mint the token from its claims.
        self.kid: str | None = KID
        self.mint: Callable[[dict[str, Any]], str] | None = None
        # Answers the discovery request with this instead, when set.
        self.discovery: Any = None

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
            if self.discovery is not None:
                return httpx.Response(200, json=self.discovery)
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
                or form["client_secret"] != get_settings().oidc_client_secret.get_secret_value()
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
            # A claim set to None is left out of the token.
            claims = {k: v for k, v in claims.items() if v is not None}
            if self.mint is not None:
                token = self.mint(claims)
            else:
                headers = {"kid": self.kid} if self.kid else {}
                token = jwt.encode(claims, self.sign_with, algorithm="ES256", headers=headers)
            return httpx.Response(200, json={"id_token": token, "access_token": "unused", "token_type": "Bearer"})
        return httpx.Response(404)


async def log_in(browser: httpx.AsyncClient, kanidm: FakeKanidm, next_path: str = "/") -> httpx.Response:
    start = await browser.get("/login", params={"next": next_path})
    assert start.status_code == 303
    return await browser.get(kanidm.authorize(start.headers["location"]))

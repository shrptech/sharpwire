"""Kanidm OIDC for staff login: discovery, JWKS, ID token verification and PKCE (docs/07-security-and-observability.md).

Ported from sharpstack's app/services/oidc.py, for one issuer from settings instead of one per tenant. It handles
ES256, Kanidm's default, and RS256. The discovery document is read once per process and its endpoints pinned: the
browser is sent to its authorization endpoint, the client secret goes to its token endpoint, keys come from its JWKS.
Every HTTP call goes through the client the caller passes, so tests can stand in for Kanidm.
"""

import base64
import hashlib
import secrets
from dataclasses import dataclass
from datetime import timedelta
from typing import Any
from urllib.parse import urlencode, urlsplit

import httpx
import jwt

# Keyed by jwks_uri; refetched once on an unknown kid (key rotation) instead of on a TTL.
_JWKS_CACHE: dict[str, dict[str, Any]] = {}
# Keyed by issuer: the pinned endpoints, read once.
_DISCOVERY: dict[str, Endpoints] = {}

_LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}
# kty -> allowed alg: derived from the JWK itself, never the token header (a forged token could otherwise pick HS256
# keyed with an asymmetric public key).
_ALG_BY_KTY = {"RSA": "RS256", "EC": "ES256"}
# An IdP whose clock runs ahead of ours would otherwise fail every login on iat/nbf alone.
_CLOCK_SKEW_LEEWAY = timedelta(seconds=30)
SCOPES = "openid profile groups"


class OidcError(ValueError):
    """Any OIDC failure. The message is for the log; the person sees a plain "login failed"."""


@dataclass(frozen=True)
class Endpoints:
    issuer: str
    authorization_endpoint: str
    token_endpoint: str
    jwks_uri: str


def _schemes(issuer: str) -> set[str]:
    """HTTPS, or also plain HTTP for an issuer on this machine (a local test IdP): the token endpoint receives the
    client secret, so anything reachable over a network must be encrypted."""
    parts = urlsplit(issuer)
    return {"https", "http"} if parts.scheme == "http" and parts.hostname in _LOCAL_HOSTS else {"https"}


async def _get_json(http: httpx.AsyncClient, url: str, what: str) -> dict[str, Any]:
    try:
        response = await http.get(url)
        response.raise_for_status()
        document = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise OidcError(f"Couldn't read the {what} at {url}.") from exc
    if not isinstance(document, dict):
        raise OidcError(f"The {what} at {url} isn't a JSON object.")
    return document


async def endpoints(http: httpx.AsyncClient, issuer: str) -> Endpoints:
    """The issuer's endpoints from its discovery document, read once and pinned. The document must name this issuer
    (trailing slash aside), and every endpoint must be HTTPS."""
    if issuer in _DISCOVERY:
        return _DISCOVERY[issuer]
    schemes = _schemes(issuer)
    if urlsplit(issuer).scheme not in schemes:
        raise OidcError("OIDC_ISSUER must be HTTPS. Plain HTTP is only allowed for an issuer on this machine.")
    url = issuer.rstrip("/") + "/.well-known/openid-configuration"
    document = await _get_json(http, url, "OIDC discovery document")
    for name in ("issuer", "authorization_endpoint", "token_endpoint", "jwks_uri"):
        if not document.get(name):
            raise OidcError(f"The OIDC discovery document at {url} has no {name}.")
    if str(document["issuer"]).rstrip("/") != issuer.rstrip("/"):
        raise OidcError(f"The OIDC discovery document at {url} names the issuer {document['issuer']}.")
    for name in ("authorization_endpoint", "token_endpoint", "jwks_uri"):
        parts = urlsplit(str(document[name]))
        # Plain HTTP only to this machine, whatever the issuer: the token endpoint gets the client secret.
        local = parts.scheme == "https" or parts.hostname in _LOCAL_HOSTS
        if parts.scheme not in schemes or not parts.netloc or not local:
            raise OidcError(f"The OIDC discovery document at {url} gives a {name} that isn't HTTPS.")
    pinned = Endpoints(
        issuer=str(document["issuer"]),
        authorization_endpoint=str(document["authorization_endpoint"]),
        token_endpoint=str(document["token_endpoint"]),
        jwks_uri=str(document["jwks_uri"]),
    )
    _DISCOVERY[issuer] = pinned
    return pinned


def authorization_url(
    ep: Endpoints, *, client_id: str, redirect_uri: str, state: str, nonce: str, challenge: str
) -> str:
    query = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "scope": SCOPES,
        "state": state,
        "nonce": nonce,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    }
    return f"{ep.authorization_endpoint}?{urlencode(query)}"


def pkce_pair() -> tuple[str, str]:
    """(code_verifier, code_challenge) for PKCE's S256 method."""
    verifier = secrets.token_urlsafe(64)
    digest = hashlib.sha256(verifier.encode()).digest()
    return verifier, base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


async def exchange_code(
    http: httpx.AsyncClient,
    ep: Endpoints,
    *,
    code: str,
    code_verifier: str,
    redirect_uri: str,
    client_id: str,
    client_secret: str,
) -> str:
    """The raw id_token for an authorization code. The IdP's access and refresh tokens are discarded."""
    try:
        response = await http.post(
            ep.token_endpoint,
            data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": redirect_uri,
                "client_id": client_id,
                "client_secret": client_secret,
                "code_verifier": code_verifier,
            },
            headers={"Accept": "application/json"},
        )
        response.raise_for_status()
        body = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise OidcError("The token exchange failed.") from exc
    id_token = body.get("id_token") if isinstance(body, dict) else None
    if not id_token:
        raise OidcError("The token endpoint's answer has no id_token.")
    return str(id_token)


async def _jwk(http: httpx.AsyncClient, jwks_uri: str, kid: str) -> dict[str, Any]:
    def find(jwks: dict[str, Any] | None) -> dict[str, Any] | None:
        return next((k for k in (jwks or {}).get("keys", []) if k.get("kid") == kid), None)

    key = find(_JWKS_CACHE.get(jwks_uri))
    if key is None:
        # Not cached yet, or an unknown kid (likely key rotation): refetch once.
        _JWKS_CACHE[jwks_uri] = await _get_json(http, jwks_uri, "JWKS")
        key = find(_JWKS_CACHE[jwks_uri])
    if key is None:
        raise OidcError(f"No signing key with kid {kid} at {jwks_uri}.")
    return key


async def verify_id_token(
    http: httpx.AsyncClient, ep: Endpoints, id_token: str, *, audience: str, nonce: str
) -> dict[str, Any]:
    """The ID token's claims, once its signature, iss, aud, exp and nonce check out."""
    try:
        header = jwt.get_unverified_header(id_token)
    except jwt.PyJWTError as exc:
        raise OidcError("The ID token is malformed.") from exc
    kid = header.get("kid")
    if not kid:
        raise OidcError("The ID token's header has no kid.")
    jwk = await _jwk(http, ep.jwks_uri, kid)
    alg = _ALG_BY_KTY.get(str(jwk.get("kty")))
    if alg is None:
        raise OidcError(f"Unsupported JWK key type {jwk.get('kty')!r}.")
    try:
        key = jwt.PyJWK.from_dict(jwk, algorithm=alg)
        claims: dict[str, Any] = jwt.decode(
            id_token,
            key,
            algorithms=[alg],
            audience=audience,
            issuer=ep.issuer,
            leeway=_CLOCK_SKEW_LEEWAY,
            options={"require": ["exp", "iat", "sub"]},
        )
    # A JWKS with a non-string member raises TypeError, and one with private RSA members builds a key with no
    # verify(): neither is a PyJWTError, and both would otherwise fail the callback with a 500.
    except (jwt.PyJWTError, TypeError, AttributeError) as exc:
        raise OidcError(f"The ID token didn't verify: {exc}") from exc
    got = claims.get("nonce")
    if not isinstance(got, str) or not nonce or not secrets.compare_digest(got, nonce):
        raise OidcError("The ID token was minted for another login (nonce).")
    return claims


def in_group(claims: dict[str, Any], group: str) -> bool:
    """Whether the groups claim names the group. Kanidm gives SPNs (`sharpwire@idm.example.org`); a bare name counts."""
    groups = claims.get("groups")
    if not isinstance(groups, list):
        return False
    return any(isinstance(g, str) and (g == group or g.startswith(f"{group}@")) for g in groups)


def person_name(claims: dict[str, Any]) -> str:
    """Kanidm's preferred_username (a short name or an SPN), else the subject. Never empty."""
    name = claims.get("preferred_username") or claims.get("sub")
    if not isinstance(name, str) or not name.strip():
        raise OidcError("The ID token names nobody.")
    return name

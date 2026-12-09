"""The audit client of a request: who, from where, in which session (app/services/audit.py)."""

from ipaddress import ip_address, ip_network

from fastapi import Request

from app.api._deps import Person
from app.config import get_settings
from app.services.audit import Client

# Long enough for any real browser or CLI string; the header is client-supplied and otherwise unbounded.
USER_AGENT_MAX_LENGTH = 512


def client_ip(request: Request) -> str | None:
    """The caller's address. X-Real-IP is believed only from a trusted proxy (TRUSTED_PROXIES), and only when it's an
    address; anything else is recorded as the socket's address."""
    peer = request.client.host if request.client else None
    header = request.headers.get("x-real-ip")
    if peer is None or header is None:
        return peer
    try:
        trusted = any(
            ip_address(peer) in ip_network(n.strip(), strict=False)
            for n in get_settings().trusted_proxies.split(",")
            if n.strip()
        )
        return str(ip_address(header.strip())) if trusted else peer
    except ValueError:
        return peer


def user_agent(request: Request) -> str | None:
    """The caller's User-Agent, cut to what the audit log and a session keep."""
    return request.headers.get("user-agent", "")[:USER_AGENT_MAX_LENGTH] or None


def client(request: Request, person: Person) -> Client:
    return Client(
        actor=person.name,
        subject=person.subject or None,
        ip_address=client_ip(request),
        user_agent=user_agent(request),
        session_id=person.session_id,
    )

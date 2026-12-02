"""The audit client of a request: who, from where, in which session (app/services/audit.py)."""

from fastapi import Request

from app.api._deps import Person
from app.services.audit import Client


def client(request: Request, person: Person) -> Client:
    """X-Real-IP from the reverse proxy in front, else the socket's address, as in sharpstack."""
    ip = request.headers.get("x-real-ip") or (request.client.host if request.client else None)
    return Client(
        actor=person.name,
        ip_address=ip,
        user_agent=request.headers.get("user-agent"),
        session_id=person.session_id,
    )

"""The audit log (docs/07-security-and-observability.md#audit-log), after sharpstack's.

Written by the API layer with the client it saw (app/api/_audit.py builds `Client` from the request), so a service
here never needs FastAPI. Entries are never updated or deleted.
"""

import uuid
from dataclasses import dataclass
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.audit import AuditLog
from app.models.plan import Plan

# Long enough for any real browser or CLI string; the header is client-supplied and otherwise unbounded.
USER_AGENT_MAX_LENGTH = 512


@dataclass(frozen=True)
class Client:
    """Who asked: the person's name, and the request's address, user agent and login session."""

    actor: str
    subject: str | None = None
    ip_address: str | None = None
    user_agent: str | None = None
    session_id: uuid.UUID | None = None


def plan_snapshot(plan: Plan) -> dict[str, Any]:
    """What a person decided on: the plan as it was shown, with its warnings."""
    return {
        "target_id": str(plan.target_id),
        "hash": plan.hash,
        "diff": plan.diff,
        "warnings": [w.get("code") for w in plan.warnings],
        "guard_violations": list(plan.guard_violations),
    }


async def record(
    session: AsyncSession,
    client: Client,
    action: str,
    resource_type: str,
    resource_id: uuid.UUID,
    metadata: dict[str, Any] | None = None,
) -> AuditLog:
    entry = AuditLog(
        actor=client.actor,
        actor_subject=client.subject,
        action=action,
        resource_type=resource_type,
        resource_id=resource_id,
        metadata_=metadata or {},
        ip_address=client.ip_address,
        user_agent=(client.user_agent or "")[:USER_AGENT_MAX_LENGTH] or None,
        session_id=client.session_id,
    )
    session.add(entry)
    await session.flush()
    return entry

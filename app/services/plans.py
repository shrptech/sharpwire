"""Storing drivers' plans: one open plan per target (docs/03-pipeline-and-validation.md#plan-lifecycle)."""

import hashlib
import json
from datetime import UTC, datetime

from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.plan import Plan
from app.models.target import Target
from app.schemas.plan import PlanDraft


def plan_hash(target: str, draft: PlanDraft) -> str:
    """Equal for equal plans: the same target, ops and live state."""
    body = {"target": target, "fingerprint": draft.fingerprint, "ops": [op.model_dump() for op in draft.ops]}
    return hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()


# A target's current plan: open, or approved and waiting to be applied.
CURRENT = ("open", "approved")


async def open_plan(session: AsyncSession, target: Target) -> Plan | None:
    """The target's current plan, open or approved."""
    return await session.scalar(
        select(Plan).where(Plan.target_id == target.id, Plan.status.in_(CURRENT)).with_for_update()
    )


async def record(session: AsyncSession, target: Target, draft: PlanDraft, netbox_change_id: int | None) -> Plan | None:
    """Store `draft` as the target's open plan, and return it; an empty draft closes the open plan and returns None.

    A draft equal to the current plan (by hash) keeps that plan, so the same drift seen every 5 minutes is one plan,
    and an approved plan stays approved. A different draft supersedes it: an approval is for exactly one plan. A
    draft equal to a plan rejected since the target was last seen in any other state returns that plan, and nothing
    new is stored.
    """
    # Serialise per target: two reconciles at once must not both supersede and both insert.
    await session.execute(
        text("SELECT pg_advisory_xact_lock(hashtext('plan:' || :target))"), {"target": str(target.id)}
    )
    now = datetime.now(UTC)
    current = await open_plan(session, target)
    digest = plan_hash(target.name, draft)
    if current is not None and current.hash == digest:
        current.last_seen_at = now
        # The same ops on the same device, but what the guards and warnings see may have moved (NetBox's addresses
        # in use, the BGP connections, which core is master): the plan shows what's true now.
        violations = list(draft.guard_violations)
        if violations and not current.guard_violations and current.status == "approved":
            # An approval was for a plan that passed the guards: it doesn't carry over to one that doesn't.
            current.status, current.decided_by, current.decided_at = "open", None, None
            current.apply_requested_by, current.apply_requested_at = None, None
        current.guard_violations = violations
        current.warnings = [w.model_dump() for w in draft.warnings]
        return current
    if current is not None:
        current.status = "superseded"
        current.superseded_at = now
        await session.flush()
    # A rejection holds while the device and NetBox stay as they were. Seen in any other state (in sync, or another
    # plan), it's over, marked by `superseded_at`: the same drift coming back later is raised again.
    await session.execute(
        update(Plan)
        .where(Plan.target_id == target.id, Plan.status == "rejected", Plan.superseded_at.is_(None))
        .where(Plan.hash != digest)
        .values(superseded_at=now)
    )
    if draft.empty:
        return None
    rejected = await session.scalar(
        select(Plan)
        .where(Plan.target_id == target.id, Plan.hash == digest)
        .where(Plan.status == "rejected", Plan.superseded_at.is_(None))
        .limit(1)
    )
    if rejected is not None:
        return rejected
    plan = Plan(
        target_id=target.id,
        hash=digest,
        fingerprint=draft.fingerprint,
        netbox_change_id=netbox_change_id,
        ops=[op.model_dump() for op in draft.ops],
        inverse_ops=[op.model_dump() for op in draft.inverse_ops],
        diff=draft.diff,
        warnings=[w.model_dump() for w in draft.warnings],
        guard_violations=list(draft.guard_violations),
        unmanaged=[u.model_dump() for u in draft.unmanaged],
        last_seen_at=now,
    )
    session.add(plan)
    await session.flush()
    return plan


async def finish(session: AsyncSession, plan: Plan, status: str) -> None:
    """End an approved plan's life after an apply: `applied`, `failed`, or `superseded` when it was stale. A plan
    that isn't approved any more (closed meanwhile, say) keeps the status it has."""
    if plan.status != "approved":
        return
    plan.status = status
    if status == "superseded":
        plan.superseded_at = datetime.now(UTC)
    await session.flush()


async def count_open(session: AsyncSession) -> int:
    return int(await session.scalar(select(func.count()).select_from(Plan).where(Plan.status == "open")) or 0)


async def close(session: AsyncSession, target: Target) -> None:
    """Supersede the target's current plan with nothing, as when it stops being planned."""
    current = await open_plan(session, target)
    if current is not None:
        current.status = "superseded"
        current.superseded_at = datetime.now(UTC)
        await session.flush()

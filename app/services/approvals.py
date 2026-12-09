"""A person's decisions on a plan: approve, reject, apply (docs/06-drift-and-approvals.md#approvals).

Each takes the plan under a row lock, checks where it is in its life, and records who and when on it. The audit entry
and the apply job are the caller's: the API layer knows the request, and services don't import jobs. A refusal is
ApprovalError, whose detail says what to do.

While a plan is being applied it can't be rejected or asked to apply again: the run would go on regardless, and a
second job would only be refused.
"""

from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.job import Job
from app.models.plan import Plan
from app.models.run import Run


class ApprovalError(Exception):
    def __init__(self, detail: str, error_code: str) -> None:
        super().__init__(detail)
        self.detail = detail
        self.error_code = error_code


async def _locked(session: AsyncSession, plan: Plan) -> Plan:
    await session.refresh(plan, with_for_update=True)
    return plan


async def being_applied(session: AsyncSession, plan: Plan) -> bool:
    """An apply of this plan is queued or running. The job covers the time before its run exists; the run covers an
    apply still going after its job's lease was lost."""
    job = await session.scalar(
        select(Job.id)
        .where(Job.kind == "apply", Job.plan_id == plan.id, Job.status.in_(("queued", "running")))
        .limit(1)
    )
    if job is not None:
        return True
    run = await session.scalar(select(Run.id).where(Run.plan_id == plan.id, Run.status == "applying").limit(1))
    return run is not None


def _not_while_applying(applying: bool) -> None:
    if applying:
        raise ApprovalError("The plan is being applied. Wait for its run to finish.", "plan_being_applied")


async def approve(session: AsyncSession, plan: Plan, actor: str) -> Plan:
    plan = await _locked(session, plan)
    if plan.status != "open":
        raise ApprovalError(f"Only an open plan can be approved; this one is {plan.status}.", "plan_not_open")
    if plan.guard_violations:
        raise ApprovalError(
            "The plan breaks a hard guard, which nothing overrides. Make NetBox match the device instead.",
            "plan_breaks_guard",
        )
    plan.status, plan.decided_by, plan.decided_at = "approved", actor, datetime.now(UTC)
    await session.flush()
    return plan


async def reject(session: AsyncSession, plan: Plan, actor: str) -> Plan:
    """A rejected plan isn't raised again while the device and NetBox stay as they were (by its hash)."""
    plan = await _locked(session, plan)
    if plan.status not in ("open", "approved"):
        raise ApprovalError(
            f"Only an open or approved plan can be rejected; this one is {plan.status}.", "plan_not_open"
        )
    _not_while_applying(await being_applied(session, plan))
    plan.status, plan.decided_by, plan.decided_at = "rejected", actor, datetime.now(UTC)
    await session.flush()
    return plan


async def request_apply(session: AsyncSession, plan: Plan, actor: str) -> Plan:
    """Record who asked for the apply. The caller queues the job (services don't import jobs)."""
    plan = await _locked(session, plan)
    if plan.status != "approved":
        raise ApprovalError("Approve the plan before applying it.", "plan_not_approved")
    _not_while_applying(await being_applied(session, plan))
    plan.apply_requested_by, plan.apply_requested_at = actor, datetime.now(UTC)
    await session.flush()
    return plan

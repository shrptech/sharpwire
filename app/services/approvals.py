"""A person's decisions on a plan: approve, reject, apply (docs/06-drift-and-approvals.md#approvals).

Each takes the plan under a row lock, checks where it is in its life, and records who and when on it. The audit entry
and the apply job are the caller's: the API layer knows the request, and services don't import jobs. A refusal is
ApprovalError, whose detail says what to do.
"""

from datetime import UTC, datetime

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.plan import Plan


class ApprovalError(Exception):
    def __init__(self, detail: str, error_code: str) -> None:
        super().__init__(detail)
        self.detail = detail
        self.error_code = error_code


async def _locked(session: AsyncSession, plan: Plan) -> Plan:
    await session.refresh(plan, with_for_update=True)
    return plan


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
    plan.status, plan.decided_by, plan.decided_at = "rejected", actor, datetime.now(UTC)
    await session.flush()
    return plan


async def request_apply(session: AsyncSession, plan: Plan, actor: str) -> Plan:
    """Record who asked for the apply. The caller queues the job (services don't import jobs)."""
    plan = await _locked(session, plan)
    if plan.status != "approved":
        raise ApprovalError("Approve the plan before applying it.", "plan_not_approved")
    plan.apply_requested_by, plan.apply_requested_at = actor, datetime.now(UTC)
    await session.flush()
    return plan

"""Settling apply runs (docs/05-apply-and-rollout.md#rollout).

A run that changed the device and didn't end kept leaves the core pair unhealthy: neither core is applied until it's
settled. That happens when the target reads in sync with NetBox afterwards with no rollback entry left armed on it
(the reconcile settles it), or when a person who checked the device marks it settled. Refused and stale runs changed
nothing and never need settling.
"""

import uuid
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.run import Run

# How a run that changed the device ends, other than kept.
UNSETTLED = ("rolled_back", "rollback_failed", "interrupted")
CHANGED_NOTHING = ("refused", "stale")
BY_RECONCILE = "reconcile: in sync with NetBox"


class SettleError(Exception):
    def __init__(self, detail: str, error_code: str) -> None:
        super().__init__(detail)
        self.detail = detail
        self.error_code = error_code


def needs_settling(run: Run) -> bool:
    return run.status in UNSETTLED and run.settled_at is None


async def unsettled_run(session: AsyncSession, target_id: uuid.UUID) -> Run | None:
    """The target's last run that changed something, if it didn't end kept and nobody has settled it, or if it's
    still `applying`."""
    last = await session.scalar(
        select(Run)
        .where(Run.target_id == target_id, Run.status.not_in(CHANGED_NOTHING))
        .order_by(Run.created_at.desc())
        .limit(1)
    )
    return last if last is not None and (last.status == "applying" or needs_settling(last)) else None


async def any_unsettled(session: AsyncSession, target_id: uuid.UUID) -> bool:
    """Whether the target has a run a reconcile could settle."""
    found = await session.scalar(
        select(Run.id).where(Run.target_id == target_id, Run.status.in_(UNSETTLED), Run.settled_at.is_(None)).limit(1)
    )
    return found is not None


async def settle(session: AsyncSession, run: Run, actor: str) -> Run:
    await session.refresh(run, with_for_update=True)
    if not needs_settling(run):
        raise SettleError("Only a finished run that didn't end kept needs settling.", "run_not_unsettled")
    run.settled_by, run.settled_at = actor, datetime.now(UTC)
    await session.flush()
    return run


async def settle_in_sync(session: AsyncSession, target_id: uuid.UUID) -> int:
    """The target reads in sync with NetBox, and nothing is armed on it: every unsettled run it has is settled.
    Returns how many."""
    rows = list(
        await session.scalars(
            select(Run)
            .where(Run.target_id == target_id, Run.status.in_(UNSETTLED), Run.settled_at.is_(None))
            .with_for_update()
        )
    )
    now = datetime.now(UTC)
    for run in rows:
        run.settled_by, run.settled_at = BY_RECONCILE, now
    await session.flush()
    return len(rows)

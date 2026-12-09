"""The apply job: one approved plan to one core (docs/05-apply-and-rollout.md), and crash recovery for runs left behind.

A run holds the target's lock, a session-level advisory lock on a connection of its own, for its whole length: it
lasts minutes, and the lock goes with the connection if the worker dies. Before anything is written:
- leafs are refused until build step 7, and so is a plan that isn't approved or breaks a hard guard;
- the core pair must be healthy (decided Dec 2, 2026): no apply to the other core, no failed or interrupted last run
  on either core, the other core readable, and no gateway with two masters or none;
- the intent is rebuilt and the core re-read and planned again: a different hash means the plan is stale, and a
  warning the stored plan doesn't show refuses the run until someone has had the chance to read it;
- the plan is read once more, right before arming: it must still be approved.
The run row is written before the engine starts, so a worker that dies leaves it `applying` for recovery to find. It's
written with the target's row locked, the lock a reconcile holds while it records a plan, so a reconcile never
records a plan for a target whose apply has begun.
"""

import logging
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession, async_sessionmaker

from app.database import release_lock
from app.drivers.routeros.apply import Apply, ApplyResult, Clock, core_health
from app.drivers.routeros.client import RouterOSError
from app.drivers.routeros.diff import LiveStateError
from app.drivers.routeros.plan import CORE_MENUS, fingerprint, plan_core
from app.drivers.routeros.render import render_core
from app.drivers.routeros.script import FIRED, scheduler_names, script_name
from app.intent.builder import BuildError, build_network
from app.jobs import queue
from app.jobs.reconcile import MENUS, Sources
from app.models.plan import Plan
from app.models.run import Run
from app.models.target import Target
from app.schemas.plan import PlanDraft
from app.services import alerts, plans
from app.services.netbox import NetBoxError
from app.services.runs import unsettled_run

logger = logging.getLogger(__name__)


class ApplyRefused(Exception):
    """Nothing was started. `detail` is safe to show."""

    def __init__(self, detail: str) -> None:
        super().__init__(detail)
        self.detail = detail


def lock_key(target_id: uuid.UUID) -> str:
    return f"apply:{target_id}"


async def _try_lock(conn: AsyncConnection, target_id: uuid.UUID) -> bool:
    got = await conn.scalar(text("SELECT pg_try_advisory_lock(hashtext(:k))"), {"k": lock_key(target_id)})
    await conn.commit()
    return bool(got)


UNLOCK = "SELECT pg_advisory_unlock(hashtext(:k))"


async def _unlock(conn: AsyncConnection, target_id: uuid.UUID) -> None:
    await conn.execute(text(UNLOCK), {"k": lock_key(target_id)})
    await conn.commit()


def run_name(run_id: uuid.UUID) -> str:
    """The run's name on the device: short, and unique enough among one target's runs."""
    return run_id.hex[:12]


def _unseen_warnings(plan: Plan, draft: PlanDraft) -> list[str]:
    """Warnings of the plan as drawn now that the stored plan, the one its page shows, doesn't have."""
    shown = {(w.get("code"), w.get("message")) for w in plan.warnings}
    return [w.message for w in draft.warnings if (w.code, w.message) not in shown]


async def run(
    session_factory: async_sessionmaker[AsyncSession],
    source: Sources,
    target_id: uuid.UUID,
    *,
    plan_id: uuid.UUID | None = None,
    clock: Clock | None = None,
) -> Run:
    """Apply the plan a person asked to apply. Raises ApplyRefused when nothing could start, after raising an alert
    that says why; otherwise returns the run."""
    engine = session_factory.kw["bind"]
    try:
        async with engine.connect() as lock:
            if not await _try_lock(lock, target_id):
                raise ApplyRefused("Another apply to this target is running. Wait for it to finish.")
            try:
                return await _apply(session_factory, source, target_id, plan_id, lock, clock)
            finally:
                await release_lock(lock, UNLOCK, {"k": lock_key(target_id)})
    except ApplyRefused as exc:
        async with session_factory.begin() as session:
            target = await session.get(Target, target_id)
            name = target.name if target else str(target_id)
            message = f"An apply to {name} didn't start: {exc.detail}"
            await _refusal_alert(session, name, target.id if target else None, plan_id, message)
        raise


def refused_topic(name: str) -> str:
    return f"target:{name}:apply-refused"


async def _refusal_alert(
    session: AsyncSession, name: str, target_id: uuid.UUID | None, plan_id: uuid.UUID | None, message: str
) -> None:
    """Every refusal, before or after its run started, is the target's one alert on the refusal topic: the latest.

    Its own topic: a refusal must never supersede the critical alert of a run that went wrong. It's withdrawn when a
    later apply to the target starts (_finish), or the target reads in sync (app/jobs/reconcile.py).
    """
    await alerts.raise_alert(
        session,
        dedup_key=f"{refused_topic(name)}:{plan_id}",
        topic=refused_topic(name),
        severity="warning",
        message=message,
        target_id=target_id,
        plan_id=plan_id,
    )


async def _refuse_run(session: AsyncSession, target: Target, plan: Plan, detail: str) -> Run:
    """A run that changed nothing, kept so the refusal shows next to the plan."""
    run = Run(target_id=target.id, plan_id=plan.id, status="refused", detail=detail, finished_at=datetime.now(UTC))
    session.add(run)
    message = f"Applying plan {plan.id} to {target.name} was refused: {detail}"
    await _refusal_alert(session, target.name, target.id, plan.id, message)
    await session.flush()
    return run


def _unsettled_message(name: str, run: Run) -> str:
    if run.status == "applying":
        # Its lock is free, so its worker died: recovery marks it interrupted on the next worker tick.
        return f"{name}'s last apply was cut short and isn't recovered yet. Wait a minute, then check its run."
    return (
        f"{name}'s last apply ended {run.status.replace('_', ' ')} and isn't settled. Check {name}, then settle the "
        "run: mark it settled on its page, or make NetBox and the device agree so it reads in sync."
    )


async def _pair_problem(session: AsyncSession, lock: AsyncConnection, target: Target) -> str | None:
    """Why the core pair isn't healthy enough for an apply to `target`, or None. The target's own unsettled run counts
    as much as the other core's."""
    own = await unsettled_run(session, target.id)
    if own is not None:
        return _unsettled_message(target.name, own)
    others = [
        t
        for t in await session.scalars(select(Target).where(Target.kind == "core", Target.present.is_(True)))
        if t.id != target.id
    ]
    for other in others:
        if not await _try_lock(lock, other.id):
            return f"{other.name} is being applied. Apply one core at a time."
        await _unlock(lock, other.id)
        last = await unsettled_run(session, other.id)
        if last is not None:
            return _unsettled_message(other.name, last)
        if other.managed and other.last_error:
            return f"{other.name} can't be read ({other.last_error}). The pair must be healthy first."
    if await alerts.open_alerts(session, "fabric:vrrp-master"):
        return "A gateway has two masters or none (see the alert). Fix the pair first."
    return None


async def _apply(
    session_factory: async_sessionmaker[AsyncSession],
    source: Sources,
    target_id: uuid.UUID,
    plan_id: uuid.UUID | None,
    lock: AsyncConnection,
    clock: Clock | None,
) -> Run:
    async with session_factory.begin() as session:
        # Locked until the run is stored: a reconcile recording a plan for this target holds the same lock.
        target = await session.get(Target, target_id, with_for_update=True)
        if target is None:
            raise ApplyRefused("That target doesn't exist.")
        # Exactly the plan a person asked to apply: never another plan approved for the target meanwhile. Locked, so
        # a decision on it has either been committed by now or finds this run.
        plan = await session.get(Plan, plan_id, with_for_update=True) if plan_id is not None else None
        if plan is None or plan.target_id != target_id:
            raise ApplyRefused(f"No plan was asked to be applied to {target.name}.")
        if plan.status != "approved" or plan.apply_requested_at is None:
            raise ApplyRefused(
                f"The plan asked to be applied to {target.name} is {plan.status} now, so it wasn't applied. "
                "Check its page."
            )
        problem = None
        if target.kind != "core":
            problem = "Leafs are applied from build step 7, after the hardware spikes. Apply it by hand for now."
        elif not (target.managed and target.present):
            problem = f"{target.name} isn't a managed device in NetBox any more."
        elif plan.guard_violations:
            problem = "The plan breaks a hard guard. Make NetBox match the device instead."
        else:
            problem = await _pair_problem(session, lock, target)
        if problem is not None:
            return await _refuse_run(session, target, plan, problem)
        run = Run(target_id=target.id, plan_id=plan.id, status="applying", requested_by=plan.apply_requested_by)
        session.add(run)
        await session.flush()
        run_id, plan_id, name = run.id, plan.id, target.name
        target_ref = target.id

    try:
        result_status, detail, record = await _engine(source, name, target_ref, plan_id, run_id, session_factory, clock)
    except Exception as exc:
        # Only a failure before arming gets here (the engine handles its own); nothing was changed.
        logger.warning("apply of %s couldn't start", name, exc_info=True)
        detail = getattr(exc, "detail", None) or " ".join(getattr(exc, "problems", [])) or str(exc)
        result_status, record = "refused", {"log": [f"couldn't start: {detail}"]}
        detail = f"Nothing was changed: {detail}"
    return await _finish(session_factory, run_id, plan_id, name, result_status, detail, record)


async def _engine(
    source: Sources,
    name: str,
    target_id: uuid.UUID,
    plan_id: uuid.UUID,
    run_id: uuid.UUID,
    session_factory: async_sessionmaker[AsyncSession],
    clock: Clock | None,
) -> tuple[str, str, dict]:
    if source.connect is None:
        raise ApplyRefused("No way to reach devices is configured.")
    async with session_factory() as session:
        plan = await session.get(Plan, plan_id)
        stored = await session.get(Target, target_id)
        assert plan is not None and stored is not None
        plan_hash = plan.hash
    try:
        network = build_network(await source.snapshot())
    except (NetBoxError, BuildError) as exc:
        raise ApplyRefused(f"the intent couldn't be built from NetBox ({getattr(exc, 'detail', exc)})") from exc
    core = network.core_by_name.get(name)
    if core is None:
        raise ApplyRefused(f"{name} isn't a core in NetBox any more")
    connect = source.connect
    result: ApplyResult | None = None
    try:
        async with connect(stored) as device:
            try:
                live = await device.read(MENUS["core"])
                draft = plan_core(network, core, live)
            except (RouterOSError, LiveStateError) as exc:
                raise ApplyRefused(getattr(exc, "detail", None) or " ".join(getattr(exc, "problems", []))) from exc
            if plans.plan_hash(name, draft) != plan_hash:
                return "stale", "The device or NetBox changed since the plan was approved. Approve the new plan.", {}
            if draft.guard_violations:
                return "refused", "Nothing was changed: the plan breaks a hard guard now.", {}
            # Once more, right before arming: reading and planning took a while, and the plan may have been closed.
            async with session_factory.begin() as session:
                current = await session.get(Plan, plan_id, with_for_update=True, populate_existing=True)
                status = current.status if current is not None else "gone"
                unseen = _unseen_warnings(current, draft) if current is not None and status == "approved" else []
                if current is not None and unseen:
                    # The same ops, but what the warnings see has moved (which core is master, say). A warning is
                    # there to be read before the change, so the plan takes it and this run stops: the plan stays
                    # approved, and applying it again goes ahead with the warning on its page.
                    current.warnings = [w.model_dump() for w in draft.warnings]
            if status != "approved":
                return "refused", f"Nothing was changed: the plan is {status} now, so it wasn't applied.", {}
            if unseen:
                detail = (
                    f"Nothing was changed: the plan has a warning it didn't show before: {' '.join(unseen)} "
                    "Read it on the plan's page, then apply the plan again."
                )
                return "refused", detail, {}
            engine = Apply(
                device=device,
                connect=lambda: connect(stored),
                run=run_name(run_id),
                desired=render_core(network, core),
                menus=CORE_MENUS,
                ops=draft.ops,
                inverse_ops=draft.inverse_ops,
                expected_fingerprint=draft.fingerprint,
                spec=core_health(network, core),
                clock=clock or Clock(),
            )
            result = await engine()
    except Exception:
        if result is None:
            raise
        # The engine ended and said how. Only closing the session failed, which changes nothing about the run.
        logger.warning("apply to %s: closing the session failed after the run ended", name, exc_info=True)
    assert result is not None
    record = {
        "log": result.log,
        "export": result.export,
        "removed_rows": result.removed_rows,
        "baseline": result.baseline,
        "health": result.health,
        "health_seconds": result.health_seconds,
    }
    return result.status, result.detail, record


async def _finish(
    session_factory: async_sessionmaker[AsyncSession],
    run_id: uuid.UUID,
    plan_id: uuid.UUID,
    name: str,
    status: str,
    detail: str,
    record: dict,
) -> Run:
    async with session_factory.begin() as session:
        run = await session.get(Run, run_id, with_for_update=True)
        plan = await session.get(Plan, plan_id, with_for_update=True)
        assert run is not None and plan is not None
        if run.status != "applying":
            # Recovery took it for a dead worker's (the lock connection dropped): keep both records.
            run.log = [*run.log, f"the apply itself ended {status}: {detail}"]
            await session.flush()
            return run
        run.status, run.detail, run.finished_at = status, detail, datetime.now(UTC)
        for key, value in record.items():
            setattr(run, key, value)
        topic = f"target:{name}:apply"
        if status == "refused":
            await _refusal_alert(session, name, run.target_id, plan.id, f"Applying plan {plan.id} to {name}: {detail}")
        else:
            # This apply started, so whatever refused an earlier one is over.
            await alerts.withdraw(session, refused_topic(name), exact=True)
        if status == "kept":
            await plans.finish(session, plan, "applied")
            await alerts.withdraw(session, topic, exact=True)
        elif status == "stale":
            await plans.finish(session, plan, "superseded")
        elif status in ("rolled_back", "rollback_failed"):
            await plans.finish(session, plan, "failed")
            await alerts.raise_alert(
                session,
                dedup_key=f"{topic}:{run.id}",
                topic=topic,
                severity="critical",
                message=f"Applying plan {plan.id} to {name}: {detail}",
                target_id=run.target_id,
                plan_id=plan.id,
            )
        # Plan again now: the device has changed, or the plan was stale.
        await queue.enqueue(session, "reconcile")
        await session.flush()
        return run


# --- Crash recovery ----------------------------------------------------------------------------------------------


async def recover(session_factory: async_sessionmaker[AsyncSession], source: Sources) -> int:
    """Mark runs left `applying` by a worker that died as interrupted, and say what the device's rollback did.

    A run whose target lock is held is still running somewhere and is left alone. Returns how many were recovered.
    """
    async with session_factory() as session:
        stuck = list(await session.scalars(select(Run).where(Run.status == "applying")))
    recovered = 0
    engine = session_factory.kw["bind"]
    for run in stuck:
        async with engine.connect() as lock:
            if not await _try_lock(lock, run.target_id):
                continue
            try:
                async with session_factory() as session:
                    target = await session.get(Target, run.target_id)
                    plan = await session.get(Plan, run.plan_id)
                    assert target is not None and plan is not None
                state, spent = await _rollback_state(source, target, run_name(run.id), plan.fingerprint)
                if await _interrupted(session_factory, run.id, target.name, state):
                    recovered += 1
                    if spent:
                        await _remove_spent_script(source, target, run_name(run.id))
            finally:
                await release_lock(lock, UNLOCK, {"k": lock_key(run.target_id)})
    return recovered


async def _rollback_state(source: Sources, target: Target, name: str, expected_fingerprint: str) -> tuple[str, bool]:
    """What the device says about the run's rollback (fired, still armed, or neither), and whether its script is spent:
    fired, with nothing armed and the device as it was. As in the engine, the marker alone doesn't say the device is as
    it was: the script sets it even when every inverse op failed."""
    if source.connect is None:
        return "The device wasn't read.", False
    try:
        async with source.connect(target) as device:
            scripts = await device.rows("system/script", {"name": script_name(name)}, ("name", "comment"))
            armed: Sequence[str] = [
                n for n in scheduler_names(name) if await device.find("system/scheduler", {"name": n}) is not None
            ]
            fired = any(s.get("comment") == FIRED for s in scripts)
            # Only cores are applied, so the plan's fingerprint is over the core menus.
            as_it_was = fired and fingerprint(await device.read(CORE_MENUS), CORE_MENUS) == expected_fingerprint
    except RouterOSError as exc:
        return f"The device couldn't be read ({exc.detail}): check it by hand.", False
    if fired:
        if as_it_was and not armed:
            return "Its rollback fired, and the device is as it was before the plan.", True
        left = f" Still armed: {', '.join(armed)}." if armed else ""
        return f"Its rollback fired, but the device isn't as it was before the plan.{left} Check the device now.", False
    if armed:
        state = "Its rollback is still armed and fires at its time or at the next boot, unless it's removed by hand."
        return state, False
    if scripts:
        return "Its rollback script is there but not armed: the change may be in place. Check the device.", False
    return "Nothing is armed: the device is either as it was or as planned. The next reconcile shows which.", False


async def _remove_spent_script(source: Sources, target: Target, name: str) -> None:
    """Take a fired script off the device once its run is recorded. One that stays is inert: nothing arms it."""
    assert source.connect is not None
    try:
        async with source.connect(target) as device:
            await device.remove("system/script", {"name": script_name(name)})
    except Exception:
        logger.warning("Removing the spent rollback script of run %s from %s failed", name, target.name, exc_info=True)


async def _interrupted(
    session_factory: async_sessionmaker[AsyncSession], run_id: uuid.UUID, name: str, state: str
) -> bool:
    """Mark the run interrupted. False if it isn't `applying` any more: it ended by itself meanwhile."""
    async with session_factory.begin() as session:
        run = await session.get(Run, run_id, with_for_update=True)
        assert run is not None
        if run.status != "applying":
            return False
        plan = await session.get(Plan, run.plan_id, with_for_update=True)
        run.status = "interrupted"
        run.detail = f"The worker stopped during the apply. {state}"
        run.finished_at = datetime.now(UTC)
        run.log = [*run.log, "interrupted"]
        if plan is not None:
            await plans.finish(session, plan, "failed")
        await alerts.raise_alert(
            session,
            dedup_key=f"target:{name}:apply:{run.id}",
            topic=f"target:{name}:apply",
            severity="critical",
            message=f"The apply to {name} was interrupted. {state}",
            target_id=run.target_id,
            plan_id=run.plan_id,
        )
        await queue.enqueue(session, "reconcile")
        return True

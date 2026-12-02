"""The apply job: one approved plan to one core (docs/05-apply-and-rollout.md), and crash recovery for runs left behind.

A run holds the target's lock, a session-level advisory lock on a connection of its own, for its whole length: it
lasts minutes, and the lock goes with the connection if the worker dies. Before anything is written:
- leafs are refused until build step 7, and so is a plan that isn't approved or breaks a hard guard;
- the core pair must be healthy (decided Dec 2, 2026): no apply to the other core, no failed or interrupted last run
  there, the other core readable, and no gateway with two masters or none;
- the intent is rebuilt and the core re-read and planned again: a different hash means the plan is stale.
The run row is written before the engine starts, so a worker that dies leaves it `applying` for recovery to find.
"""

import logging
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession, async_sessionmaker

from app.drivers.routeros.apply import Apply, Clock, core_health
from app.drivers.routeros.client import RouterOSError
from app.drivers.routeros.diff import LiveStateError
from app.drivers.routeros.plan import CORE_MENUS, plan_core
from app.drivers.routeros.render import render_core
from app.drivers.routeros.script import FIRED, scheduler_names, script_name
from app.intent.builder import BuildError, build_network
from app.jobs import queue
from app.jobs.reconcile import MENUS, Sources
from app.models.plan import Plan
from app.models.run import Run
from app.models.target import Target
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


async def _unlock(conn: AsyncConnection, target_id: uuid.UUID) -> None:
    await conn.execute(text("SELECT pg_advisory_unlock(hashtext(:k))"), {"k": lock_key(target_id)})
    await conn.commit()


def run_name(run: Run) -> str:
    """The run's name on the device: short, and unique enough among one target's runs."""
    return run.id.hex[:12]


async def request(session: AsyncSession, plan: Plan) -> None:
    """Queue the apply of this approved plan, and only this one."""
    if plan.status != "approved":
        raise ApplyRefused("Only an approved plan can be applied.")
    await queue.enqueue(session, "apply", target_id=plan.target_id, plan_id=plan.id)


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
                await _unlock(lock, target_id)
    except ApplyRefused as exc:
        await _refusal_alert(session_factory, target_id, plan_id, exc.detail)
        raise


async def _refusal_alert(
    session_factory: async_sessionmaker[AsyncSession], target_id: uuid.UUID, plan_id: uuid.UUID | None, detail: str
) -> None:
    """An apply that couldn't even start still tells the operator, on the target's refusal topic."""
    async with session_factory.begin() as session:
        target = await session.get(Target, target_id)
        name = target.name if target else str(target_id)
        await alerts.raise_alert(
            session,
            dedup_key=f"target:{name}:apply-refused:{plan_id}:{detail}"[:500],
            topic=f"target:{name}:apply-refused",
            severity="warning",
            message=f"An apply to {name} didn't start: {detail}",
            target_id=target.id if target else None,
            plan_id=plan_id,
        )


async def _refuse_run(session: AsyncSession, target: Target, plan: Plan, detail: str) -> Run:
    """A run that changed nothing, kept so the refusal shows next to the plan."""
    run = Run(target_id=target.id, plan_id=plan.id, status="refused", detail=detail, finished_at=datetime.now(UTC))
    session.add(run)
    await alerts.raise_alert(
        session,
        dedup_key=f"target:{target.name}:apply-refused:{plan.id}",
        # Its own topic: a refusal must never supersede the critical alert of a run that went wrong.
        topic=f"target:{target.name}:apply-refused",
        severity="warning",
        message=f"Applying plan {plan.id} to {target.name} was refused: {detail}",
        target_id=target.id,
        plan_id=plan.id,
    )
    await session.flush()
    return run


def _unsettled_message(name: str, run: Run) -> str:
    return (
        f"{name}'s last apply ended {run.status.replace('_', ' ')} and isn't settled. Check {name}, then settle the "
        "run: mark it settled on its page, or make NetBox and the device agree so it reads in sync."
    )


async def _pair_problem(session: AsyncSession, lock: AsyncConnection, target: Target) -> str | None:
    """Why the core pair isn't healthy enough for an apply to `target`, or None. The target's own unsettled run counts
    as much as the other core's."""
    own = await unsettled_run(session, target.id)
    if own is not None and own.status != "applying":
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
        target = await session.get(Target, target_id)
        if target is None:
            raise ApplyRefused("That target doesn't exist.")
        # Exactly the plan a person asked to apply: never another plan approved for the target meanwhile.
        plan = await session.get(Plan, plan_id) if plan_id is not None else None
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
        engine = Apply(
            device=device,
            connect=lambda: connect(stored),
            run=run_id.hex[:12],  # run_name()
            desired=render_core(network, core),
            menus=CORE_MENUS,
            ops=draft.ops,
            inverse_ops=draft.inverse_ops,
            expected_fingerprint=draft.fingerprint,
            spec=core_health(network, core),
            clock=clock or Clock(),
        )
        result = await engine()
    record = {
        "log": result.log,
        "export": result.export,
        "removed_rows": result.removed_rows,
        "baseline": result.baseline,
        "health": result.health,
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
        if status == "kept":
            await plans.finish(session, plan, "applied")
            await alerts.withdraw(session, topic)
        elif status == "stale":
            await plans.finish(session, plan, "superseded")
        elif status == "refused":
            await alerts.raise_alert(
                session,
                dedup_key=f"{topic}:{run.id}",
                topic=topic,
                severity="warning",
                message=f"Applying plan {plan.id} to {name}: {detail}",
                target_id=run.target_id,
                plan_id=plan.id,
            )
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
                    assert target is not None
                state = await _rollback_state(source, target, run_name(run))
                await _interrupted(session_factory, run.id, target.name, state)
                recovered += 1
            finally:
                await _unlock(lock, run.target_id)
    return recovered


async def _rollback_state(source: Sources, target: Target, name: str) -> str:
    """What the device says about the run's rollback: fired, still armed, or neither."""
    if source.connect is None:
        return "The device wasn't read."
    try:
        async with source.connect(target) as device:
            scripts = await device.rows("system/script", {"name": script_name(name)}, ("name", "comment"))
            armed: Sequence[str] = [
                n for n in scheduler_names(name) if await device.find("system/scheduler", {"name": n}) is not None
            ]
    except RouterOSError as exc:
        return f"The device couldn't be read ({exc.detail}): check it by hand."
    if any(s.get("comment") == FIRED for s in scripts):
        return "Its rollback fired: the device is as it was before the plan."
    if armed:
        return "Its rollback is still armed and fires at its time or at the next boot, unless it's removed by hand."
    if scripts:
        return "Its rollback script is there but not armed: the change may be in place. Check the device."
    return "Nothing is armed: the device is either as it was or as planned. The next reconcile shows which."


async def _interrupted(
    session_factory: async_sessionmaker[AsyncSession], run_id: uuid.UUID, name: str, state: str
) -> None:
    async with session_factory.begin() as session:
        run = await session.get(Run, run_id, with_for_update=True)
        assert run is not None
        if run.status != "applying":
            return
        plan = await session.get(Plan, run.plan_id, with_for_update=True)
        run.status = "interrupted"
        run.detail = f"The worker stopped during the apply. {state}"
        run.finished_at = datetime.now(UTC)
        run.log = [*run.log, "interrupted"]
        if plan is not None and plan.status == "approved":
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

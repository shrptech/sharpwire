"""The apply job and crash recovery, on the test database, against in-memory devices (tests/drivers/routeros_fake.py)."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.drivers.routeros.client import RouterOSError
from app.drivers.routeros.plan import plan_core
from app.drivers.routeros.render import render_core, render_leaf
from app.drivers.routeros.script import FIRED, scheduler_names, script_name
from app.jobs import apply as apply_job
from app.jobs import queue, reconcile
from app.models.job import Job
from app.models.plan import Plan
from app.models.run import Run
from app.models.target import Target
from app.services import alerts, approvals
from app.services import runs as run_service
from tests.drivers.routeros_device import device_view, row
from tests.drivers.routeros_fake import FakeDevice
from tests.fixtures import netbox
from tests.fixtures.example_network import example_network

NETWORK = example_network()


class Fabric:
    """Every device in sync, core-a master of every gateway, unless a test changes it."""

    def __init__(self) -> None:
        self.devices: dict[str, FakeDevice] = {}
        for core in NETWORK.cores:
            device = FakeDevice(device_view(render_core(NETWORK, core)), menus=reconcile.MENUS["core"])
            if core.name == "core-b":
                for r in device.state["interface/vrrp"]:
                    r.pop("master", None)
                    r["backup"] = "true"
            self.devices[core.name] = device
        for leaf in NETWORK.leafs:
            self.devices[leaf.name] = FakeDevice(device_view(render_leaf(NETWORK, leaf)), menus=reconcile.MENUS["leaf"])

    def sources(self) -> reconcile.Sources:
        async def snapshot() -> dict[str, Any]:
            return netbox.load("example_network")

        async def change_id() -> int | None:
            return 1

        async def read(target: Target, menus: Any) -> Any:
            return await self.devices[target.name].read(menus)

        return reconcile.Sources(
            snapshot=snapshot, change_id=change_id, read=read, connect=lambda t: self.devices[t.name].connect()
        )

    @property
    def core_a(self) -> FakeDevice:
        return self.devices["core-a"]


async def approved(session_factory: async_sessionmaker[AsyncSession], fabric: Fabric) -> tuple[Target, Plan]:
    """Drift core-a, reconcile, and approve its plan. The fake learns the plan's inverse ops for its rollback."""
    row(fabric.core_a.state, "interface/vrrp", name="vrrp200-v4")["priority"] = "150"
    await reconcile.run(session_factory, fabric.sources())
    draft = plan_core(NETWORK, NETWORK.cores[0], await fabric.core_a.read(reconcile.MENUS["core"]))
    fabric.core_a.inverse_ops = list(draft.inverse_ops)
    async with session_factory.begin() as session:
        target = await session.scalar(select(Target).where(Target.name == "core-a"))
        assert target is not None
        plan = await session.scalar(select(Plan).where(Plan.target_id == target.id, Plan.status == "open"))
        assert plan is not None
        plan.status = "approved"
        plan.apply_requested_by, plan.apply_requested_at = "ada", datetime.now(UTC)
    return target, plan


async def apply(
    session_factory: async_sessionmaker[AsyncSession], fabric: Fabric, target: Target, plan: Plan | None = None
) -> Run:
    if plan is None:
        async with session_factory() as s:
            plan = await s.scalar(select(Plan).where(Plan.target_id == target.id, Plan.status == "approved"))
    return await apply_job.run(
        session_factory, fabric.sources(), target.id, plan_id=plan.id if plan else None, clock=fabric.core_a.timer
    )


async def plan_status(session_factory: async_sessionmaker[AsyncSession], plan: Plan) -> str:
    async with session_factory() as s:
        stored = await s.get(Plan, plan.id)
        assert stored is not None
        return stored.status


async def test_an_approved_plan_is_applied_and_kept(session_factory: async_sessionmaker[AsyncSession]) -> None:
    fabric = Fabric()
    target, plan = await approved(session_factory, fabric)

    run = await apply(session_factory, fabric, target)

    assert run.status == "kept", run.log
    assert row(fabric.core_a.state, "interface/vrrp", name="vrrp200-v4")["priority"] == "200"
    assert await plan_status(session_factory, plan) == "applied"
    assert run.export and run.baseline and run.health and run.finished_at is not None
    assert run.health_seconds is not None and run.health_seconds >= 15  # read after SETTLE
    async with session_factory() as s:
        jobs = list(await s.scalars(select(Job.kind).where(Job.status == "queued")))
    assert jobs == ["reconcile"]
    # The next reconcile finds core-a in sync.
    await reconcile.run(session_factory, fabric.sources())
    async with session_factory() as s:
        assert (
            await s.scalar(select(Plan).where(Plan.target_id == target.id, Plan.status.in_(("open", "approved"))))
            is None
        )


async def test_a_plan_that_went_stale_is_superseded_and_nothing_is_written(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    fabric = Fabric()
    target, plan = await approved(session_factory, fabric)
    row(fabric.core_a.state, "interface/vlan", name="vlan200")["mtu"] = "1400"

    run = await apply(session_factory, fabric, target)

    assert run.status == "stale"
    assert fabric.core_a.writes == []
    assert await plan_status(session_factory, plan) == "superseded"


async def test_a_failed_health_check_rolls_back_and_raises_a_critical_alert(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    fabric = Fabric()
    target, plan = await approved(session_factory, fabric)
    device = fabric.core_a

    async def lose_the_gateway(seconds: float) -> None:
        device.timer.t += seconds
        device.pings["2001:db8:100::1"] = 0

    device.timer.sleep = lose_the_gateway

    run = await apply(session_factory, fabric, target)

    assert run.status == "rolled_back"
    assert row(device.state, "interface/vrrp", name="vrrp200-v4")["priority"] == "150"
    assert await plan_status(session_factory, plan) == "failed"
    async with session_factory() as s:
        (alert,) = await alerts.open_alerts(s, "target:core-a:apply")
    assert alert.severity == "critical" and "Rolled back" in alert.message


async def other_core_ran(session_factory: async_sessionmaker[AsyncSession], status: str) -> None:
    async with session_factory.begin() as s:
        core_b = await s.scalar(select(Target).where(Target.name == "core-b"))
        plan = await s.scalar(select(Plan))
        assert core_b is not None and plan is not None
        s.add(Run(target_id=core_b.id, plan_id=plan.id, status=status))


@pytest.mark.parametrize(
    ("make_it_unhealthy", "reason"),
    [
        (lambda sf: other_core_ran(sf, "rolled_back"), "core-b's last apply ended rolled back"),
        (lambda sf: other_core_ran(sf, "interrupted"), "core-b's last apply ended interrupted"),
    ],
)
async def test_an_apply_is_refused_while_the_pair_isnt_healthy(
    session_factory: async_sessionmaker[AsyncSession], make_it_unhealthy: Any, reason: str
) -> None:
    fabric = Fabric()
    target, plan = await approved(session_factory, fabric)
    await make_it_unhealthy(session_factory)

    run = await apply(session_factory, fabric, target)

    assert run.status == "refused" and run.detail.startswith(reason)
    assert fabric.core_a.writes == []
    assert await plan_status(session_factory, plan) == "approved"
    async with session_factory() as s:
        (alert,) = await alerts.open_alerts(s, "target:core-a:apply")
    assert alert.severity == "warning"


async def test_an_unreadable_other_core_or_a_split_gateway_refuses_the_apply(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    fabric = Fabric()
    target, _ = await approved(session_factory, fabric)
    async with session_factory.begin() as s:
        await s.execute(update(Target).where(Target.name == "core-b").values(last_error="it didn't answer"))
    run = await apply(session_factory, fabric, target)
    assert run.status == "refused" and "core-b can't be read" in run.detail

    async with session_factory.begin() as s:
        await s.execute(update(Target).values(last_error=None))
        await alerts.raise_alert(
            s, dedup_key="fabric:vrrp-master:x", topic="fabric:vrrp-master", severity="critical", message="two masters"
        )
    run = await apply(session_factory, fabric, target)
    assert run.status == "refused" and "two masters or none" in run.detail


async def test_another_apply_on_the_other_core_refuses_this_one(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    fabric = Fabric()
    target, _ = await approved(session_factory, fabric)
    async with session_factory() as s:
        core_b = await s.scalar(select(Target).where(Target.name == "core-b"))
    assert core_b is not None
    engine = session_factory.kw["bind"]
    async with engine.connect() as holder:
        await holder.execute(text("SELECT pg_advisory_lock(hashtext(:k))"), {"k": apply_job.lock_key(core_b.id)})
        await holder.commit()
        run = await apply(session_factory, fabric, target)
        assert run.status == "refused" and "core-b is being applied" in run.detail
        # And the same target twice: the second is refused before it starts.
        await holder.execute(text("SELECT pg_advisory_lock(hashtext(:k))"), {"k": apply_job.lock_key(target.id)})
        await holder.commit()
        with pytest.raises(apply_job.ApplyRefused, match="Another apply to this target is running"):
            await apply(session_factory, fabric, target)


async def test_a_leaf_is_refused_until_step_7(session_factory: async_sessionmaker[AsyncSession]) -> None:
    fabric = Fabric()
    await approved(session_factory, fabric)
    async with session_factory.begin() as s:
        leaf = await s.scalar(select(Target).where(Target.name == "leaf-a"))
        assert leaf is not None
        leaf_plan = Plan(
            target_id=leaf.id,
            status="approved",
            hash="h",
            fingerprint="f",
            ops=[],
            inverse_ops=[],
            diff="",
            warnings=[],
            guard_violations=[],
            unmanaged=[],
            apply_requested_at=datetime.now(UTC),
        )
        s.add(leaf_plan)
    run = await apply_job.run(session_factory, fabric.sources(), leaf.id, plan_id=leaf_plan.id)
    assert run.status == "refused" and "build step 7" in run.detail


async def test_no_approved_plan_is_refused_before_anything_starts(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    fabric = Fabric()
    await reconcile.run(session_factory, fabric.sources())
    async with session_factory() as s:
        target = await s.scalar(select(Target).where(Target.name == "core-a"))
    assert target is not None
    with pytest.raises(apply_job.ApplyRefused, match="No plan was asked to be applied"):
        await apply(session_factory, fabric, target)
    async with session_factory() as s:
        (alert,) = await alerts.open_alerts(s, "target:core-a:apply-refused")
    assert "didn't start" in alert.message
    # core-a reads in sync: nothing is left to apply, and the refusal is history.
    await reconcile.run(session_factory, fabric.sources())
    async with session_factory() as s:
        assert await alerts.open_alerts(s, "target:core-a:apply-refused") == []


async def test_a_reconcile_leaves_a_target_mid_apply_alone(session_factory: async_sessionmaker[AsyncSession]) -> None:
    fabric = Fabric()
    target, plan = await approved(session_factory, fabric)
    async with session_factory.begin() as s:
        s.add(Run(target_id=target.id, plan_id=plan.id, status="applying"))
    row(fabric.core_a.state, "interface/vlan", name="vlan10")["mtu"] = "1400"  # half-applied, say
    await reconcile.run(session_factory, fabric.sources())
    assert await plan_status(session_factory, plan) == "approved"


# --- Crash recovery ---------------------------------------------------------------------------------------------------


async def stuck_run(session_factory: async_sessionmaker[AsyncSession], fabric: Fabric) -> tuple[Target, Plan, Run]:
    target, plan = await approved(session_factory, fabric)
    async with session_factory.begin() as s:
        run = Run(target_id=target.id, plan_id=plan.id, status="applying")
        s.add(run)
    return target, plan, run


async def recovered(session_factory: async_sessionmaker[AsyncSession], run: Run) -> Run:
    async with session_factory() as s:
        stored = await s.get(Run, run.id)
        assert stored is not None
        return stored


async def test_an_interrupted_run_whose_rollback_is_still_armed(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    fabric = Fabric()
    _, plan, run = await stuck_run(session_factory, fabric)
    name = apply_job.run_name(run.id)
    device = fabric.core_a
    await device.add("system/script", {"name": script_name(name), "source": ""})
    for scheduler in scheduler_names(name):
        await device.add("system/scheduler", {"name": scheduler, "start-time": "startup"})

    assert await apply_job.recover(session_factory, fabric.sources()) == 1

    stored = await recovered(session_factory, run)
    assert stored.status == "interrupted" and "still armed" in stored.detail
    assert await plan_status(session_factory, plan) == "failed"
    async with session_factory() as s:
        (alert,) = await alerts.open_alerts(s, "target:core-a:apply")
    assert alert.severity == "critical" and "interrupted" in alert.message


async def test_an_interrupted_run_whose_rollback_fired(session_factory: async_sessionmaker[AsyncSession]) -> None:
    fabric = Fabric()
    _, plan, run = await stuck_run(session_factory, fabric)
    await fabric.core_a.add("system/script", {"name": script_name(apply_job.run_name(run.id)), "comment": FIRED})

    assert await apply_job.recover(session_factory, fabric.sources()) == 1

    state = "Its rollback fired, and the device is as it was before the plan."
    stored = await recovered(session_factory, run)
    assert stored.status == "interrupted" and stored.finished_at is not None and stored.log == ["interrupted"]
    assert stored.detail == f"The worker stopped during the apply. {state}"
    assert await plan_status(session_factory, plan) == "failed"
    async with session_factory() as s:
        (alert,) = await alerts.open_alerts(s, "target:core-a:apply")
    assert alert.severity == "critical" and alert.message == f"The apply to core-a was interrupted. {state}"
    # Recorded, so the spent script is taken off the device.
    assert fabric.core_a.state["system/script"] == []


async def test_a_fired_rollback_that_left_the_device_otherwise_says_so(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    # The script marks itself fired even when its ops failed: here the change is still in place.
    fabric = Fabric()
    _, _, run = await stuck_run(session_factory, fabric)
    row(fabric.core_a.state, "interface/vrrp", name="vrrp200-v4")["priority"] = "200"
    await fabric.core_a.add("system/script", {"name": script_name(apply_job.run_name(run.id)), "comment": FIRED})

    await apply_job.recover(session_factory, fabric.sources())

    stored = await recovered(session_factory, run)
    assert stored.detail == (
        "The worker stopped during the apply. Its rollback fired, but the device isn't as it was before the plan. "
        "Check the device now."
    )
    assert [r["name"] for r in fabric.core_a.state["system/script"]] == [script_name(apply_job.run_name(run.id))]


async def test_a_run_whose_lock_is_held_is_still_running_and_left_alone(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    fabric = Fabric()
    target, _, run = await stuck_run(session_factory, fabric)
    engine = session_factory.kw["bind"]
    async with engine.connect() as holder:
        await holder.execute(text("SELECT pg_advisory_lock(hashtext(:k))"), {"k": apply_job.lock_key(target.id)})
        await holder.commit()
        assert await apply_job.recover(session_factory, fabric.sources()) == 0
    assert (await recovered(session_factory, run)).status == "applying"


async def test_the_worker_runs_a_queued_apply(
    session_factory: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.config import get_settings
    from app.jobs import worker

    fabric = Fabric()
    target, plan = await approved(session_factory, fabric)
    async with session_factory.begin() as s:
        stored = await s.get(Plan, plan.id)
        assert stored is not None
        # As the API does it (app/api/plans.py): the request on the plan, then the job.
        await approvals.request_apply(s, stored, "ada")
        await queue.enqueue(s, "apply", target_id=stored.target_id, plan_id=stored.id)
        # The reconcile the drift queued isn't the job under test.
        await s.execute(update(Job).where(Job.kind == "reconcile").values(status="done"))
    # The worker's apply uses the real clock by default: give it the fake device's.
    monkeypatch.setattr(apply_job, "Clock", lambda: fabric.core_a.timer)

    job = await worker.run_one(session_factory, get_settings(), fabric.sources())

    assert job is not None and job.kind == "apply" and job.status == "done" and job.target_id == target.id
    assert await plan_status(session_factory, plan) == "applied"


async def test_only_the_plan_asked_for_is_applied(session_factory: async_sessionmaker[AsyncSession]) -> None:
    # Apply asked for plan 1; the device changes, plan 2 supersedes it and is approved, but nobody asks to apply it.
    fabric = Fabric()
    target, first = await approved(session_factory, fabric)
    row(fabric.core_a.state, "interface/vlan", name="vlan200")["mtu"] = "1400"
    await reconcile.run(session_factory, fabric.sources())
    async with session_factory.begin() as s:
        second = await s.scalar(select(Plan).where(Plan.status == "open", Plan.target_id == target.id))
        assert second is not None
        second.status = "approved"
    with pytest.raises(apply_job.ApplyRefused, match="is superseded now, so it wasn't applied"):
        await apply(session_factory, fabric, target, first)
    assert fabric.core_a.writes == []
    # Plan 2 was approved but never asked to apply, so it wasn't applied in plan 1's place.
    async with session_factory() as s:
        stored = await s.get(Plan, second.id)
    assert stored is not None and stored.apply_requested_at is None


async def test_a_refused_run_neither_hides_nor_resolves_a_failed_one(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    fabric = Fabric()
    target, plan = await approved(session_factory, fabric)
    async with session_factory.begin() as s:
        core_b = await s.scalar(select(Target).where(Target.name == "core-b"))
        assert core_b is not None
        s.add(Run(target_id=core_b.id, plan_id=plan.id, status="rollback_failed"))
        await alerts.raise_alert(
            s, dedup_key="target:core-b:apply:x", topic="target:core-b:apply", severity="critical", message="failed"
        )
    async with session_factory.begin() as s:
        s.add(Run(target_id=core_b.id, plan_id=plan.id, status="refused"))
    run = await apply(session_factory, fabric, target)
    assert run.status == "refused" and run.detail.startswith("core-b's last apply ended rollback failed")
    async with session_factory() as s:
        assert [a.severity for a in await alerts.open_alerts(s, "target:core-b:apply")] == ["critical"]


async def test_a_failed_run_is_settled_by_reading_in_sync_or_by_a_person(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    from app.services import runs as run_service

    fabric = Fabric()
    target, plan = await approved(session_factory, fabric)
    async with session_factory.begin() as s:
        core_b = await s.scalar(select(Target).where(Target.name == "core-b"))
        assert core_b is not None
        failed = Run(target_id=core_b.id, plan_id=plan.id, status="rolled_back")
        s.add(failed)
    assert (await apply(session_factory, fabric, target)).status == "refused"

    # core-b reads in sync with NetBox (it already does in the fabric): the next reconcile settles its run.
    await reconcile.run(session_factory, fabric.sources())
    async with session_factory() as s:
        stored = await s.get(Run, failed.id)
    assert stored is not None and stored.settled_by == run_service.BY_RECONCILE

    # The same core's own unsettled run blocks it too, until a person settles it.
    async with session_factory.begin() as s:
        own = Run(target_id=target.id, plan_id=plan.id, status="interrupted")
        s.add(own)
    assert "core-a's last apply ended interrupted" in (await apply(session_factory, fabric, target)).detail
    async with session_factory.begin() as s:
        stored_own = await s.get(Run, own.id)
        assert stored_own is not None
        await run_service.settle(s, stored_own, "ada")
    assert (await apply(session_factory, fabric, target)).status == "kept"


async def test_a_plan_seen_again_shows_todays_guards_and_loses_an_approval_that_no_longer_holds(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    from app.schemas.plan import PlanDraft
    from app.services import plans as plan_service

    fabric = Fabric()
    target, plan = await approved(session_factory, fabric)
    live = await fabric.core_a.read(reconcile.MENUS["core"])
    draft = plan_core(NETWORK, NETWORK.cores[0], live)
    blocked = PlanDraft(**{**draft.model_dump(), "guard_violations": ("core-a: now blocked",)})
    async with session_factory.begin() as s:
        stored_target = await s.get(Target, target.id)
        assert stored_target is not None
        again = await plan_service.record(s, stored_target, blocked, 1)
    assert again is not None and again.id == plan.id
    assert (
        again.guard_violations == ["core-a: now blocked"]
        and again.status == "open"
        and again.apply_requested_at is None
    )
    # And once it passes again, the plan says so: it can be approved.
    async with session_factory.begin() as s:
        stored_target = await s.get(Target, target.id)
        assert stored_target is not None
        cleared = await plan_service.record(s, stored_target, draft, 1)
    assert cleared is not None and cleared.guard_violations == []


# --- What the full review found --------------------------------------------------------------------------------


async def test_a_run_isnt_settled_while_its_rollback_is_still_armed(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    # The worker died after writing the change: core-a reads as NetBox says, and reverts at T+N or at its next boot.
    fabric = Fabric()
    _, _, run = await stuck_run(session_factory, fabric)
    name = apply_job.run_name(run.id)
    device = fabric.core_a
    row(device.state, "interface/vrrp", name="vrrp200-v4")["priority"] = "200"
    await device.add("system/script", {"name": script_name(name), "source": ""})
    for scheduler in scheduler_names(name):
        await device.add("system/scheduler", {"name": scheduler, "start-time": "startup"})
    await apply_job.recover(session_factory, fabric.sources())

    await reconcile.run(session_factory, fabric.sources())

    assert (await recovered(session_factory, run)).settled_at is None
    async with session_factory() as s:
        assert [a.severity for a in await alerts.open_alerts(s, "target:core-a:apply")] == ["critical"]

    # Someone removed the entries by hand: now in sync means it stays that way.
    device.state["system/scheduler"].clear()
    await reconcile.run(session_factory, fabric.sources())
    assert (await recovered(session_factory, run)).settled_by == run_service.BY_RECONCILE
    async with session_factory() as s:
        assert await alerts.open_alerts(s, "target:core-a:apply") == []


async def test_a_plan_being_applied_cant_be_rejected_or_applied_again(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    fabric = Fabric()
    _, plan, _ = await stuck_run(session_factory, fabric)
    async with session_factory.begin() as s:
        stored = await s.get(Plan, plan.id)
        assert stored is not None
        for decide in (approvals.reject, approvals.request_apply):
            with pytest.raises(approvals.ApprovalError) as refused:
                await decide(s, stored, "bob")
            assert refused.value.error_code == "plan_being_applied"
    assert await plan_status(session_factory, plan) == "approved"


async def test_a_plan_closed_before_arming_isnt_applied(session_factory: async_sessionmaker[AsyncSession]) -> None:
    fabric = Fabric()
    target, plan = await approved(session_factory, fabric)
    real = fabric.sources()

    async def snapshot() -> dict[str, Any]:
        # The run is stored by now. The plan is closed meanwhile, as when its target stops being managed.
        async with session_factory.begin() as s:
            await s.execute(update(Plan).where(Plan.id == plan.id).values(status="superseded"))
        return await real.snapshot()

    run = await apply_job.run(
        session_factory, replace(real, snapshot=snapshot), target.id, plan_id=plan.id, clock=fabric.core_a.timer
    )

    assert run.status == "refused" and "the plan is superseded now" in run.detail
    assert fabric.core_a.writes == []
    assert await plan_status(session_factory, plan) == "superseded"


async def test_a_run_never_overwrites_a_plan_that_isnt_approved_any_more(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    fabric = Fabric()
    target, plan = await approved(session_factory, fabric)
    device = fabric.core_a

    async def closed_meanwhile(seconds: float) -> None:
        device.timer.t += seconds
        async with session_factory.begin() as s:
            await s.execute(update(Plan).where(Plan.id == plan.id).values(status="superseded"))

    device.timer.sleep = closed_meanwhile

    run = await apply(session_factory, fabric, target, plan)

    assert run.status == "kept", run.log
    assert await plan_status(session_factory, plan) == "superseded"


async def test_a_run_left_applying_on_the_same_core_refuses_the_next_apply(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    # Its worker died and recovery hasn't marked it yet: what it left on the device isn't known.
    fabric = Fabric()
    target, plan, _ = await stuck_run(session_factory, fabric)
    run = await apply(session_factory, fabric, target, plan)
    assert run.status == "refused" and "core-a's last apply was cut short and isn't recovered yet" in run.detail
    assert fabric.core_a.writes == []


async def test_a_session_that_fails_to_close_doesnt_turn_kept_into_refused(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    fabric = Fabric()
    target, plan = await approved(session_factory, fabric)
    real = fabric.sources()
    assert real.connect is not None
    opened = 0

    @asynccontextmanager
    async def connect(t: Target) -> AsyncIterator[Any]:
        nonlocal opened
        opened += 1
        first = opened == 1
        async with real.connect(t) as device:  # type: ignore[misc]
            yield device
        if first:
            raise RouterOSError("the connection was gone already")

    run = await apply_job.run(
        session_factory, replace(real, connect=connect), target.id, plan_id=plan.id, clock=fabric.core_a.timer
    )

    assert run.status == "kept", run.detail
    assert await plan_status(session_factory, plan) == "applied"


async def test_a_refusal_has_its_own_alert_and_goes_once_an_apply_starts(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    fabric = Fabric()
    target, _ = await approved(session_factory, fabric)
    device = fabric.core_a
    async with session_factory.begin() as s:
        await alerts.raise_alert(
            s, dedup_key="target:core-a:apply:x", topic="target:core-a:apply", severity="critical", message="failed"
        )
    await device.add("system/scheduler", {"name": "sharpwire-rb-old-boot", "start-time": "startup"})

    run = await apply(session_factory, fabric, target)

    # Refused by the engine, after its run started: a warning beside the critical alert, never in its place.
    assert run.status == "refused" and "sharpwire-rb-old-boot" in run.detail
    async with session_factory() as s:
        found = {a.topic: a.severity for a in await alerts.open_alerts(s, "target:core-a:apply")}
    assert found == {"target:core-a:apply": "critical", "target:core-a:apply-refused": "warning"}

    device.state["system/scheduler"].clear()
    run = await apply(session_factory, fabric, target)
    assert run.status == "kept", run.log
    async with session_factory() as s:
        assert await alerts.open_alerts(s, "target:core-a:apply") == []


def make_master(fabric: Fabric, name: str) -> None:
    """One core master of every gateway and the other backup, as after a failover."""
    for core in NETWORK.cores:
        for r in fabric.devices[core.name].state["interface/vrrp"]:
            r.pop("master", None)
            r.pop("backup", None)
            r["master" if core.name == name else "backup"] = "true"


async def test_a_warning_the_plan_didnt_show_refuses_the_apply_once(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    # Planned and approved while core-a was backup: its plan had no advice about the order. Then the gateways fail
    # over to core-a. The ops and the device's config are the same, so the plan isn't stale.
    fabric = Fabric()
    make_master(fabric, "core-b")
    target, plan = await approved(session_factory, fabric)
    async with session_factory() as s:
        stored = await s.get(Plan, plan.id)
        assert stored is not None and [w["code"] for w in stored.warnings] == ["gateway_moves"]
    make_master(fabric, "core-a")

    run = await apply(session_factory, fabric, target, plan)

    order = "core-a: apply core-b's plan first (core-a is master of vrrp200-v4 now), then this one."
    assert run.status == "refused"
    assert run.detail == (
        f"Nothing was changed: the plan has a warning it didn't show before: {order} "
        "Read it on the plan's page, then apply the plan again."
    )
    assert fabric.core_a.writes == []
    # The plan shows the warning now, and is still approved: applying it again goes ahead.
    async with session_factory() as s:
        stored = await s.get(Plan, plan.id)
        assert stored is not None and stored.status == "approved"
        assert [w["message"] for w in stored.warnings if w["code"] == "core_order"] == [order]
    again = await apply(session_factory, fabric, target, plan)
    assert again.status == "kept", again.log


async def test_an_interrupted_run_on_a_device_that_cant_be_read_says_so(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    fabric = Fabric()
    _, plan, run = await stuck_run(session_factory, fabric)

    @asynccontextmanager
    async def unreachable(target: Target) -> AsyncIterator[FakeDevice]:
        raise RouterOSError(f"{target.name} didn't answer (ConnectTimeout). Check it's reachable.")
        yield

    assert await apply_job.recover(session_factory, replace(fabric.sources(), connect=unreachable)) == 1

    state = (
        "The device couldn't be read (core-a didn't answer (ConnectTimeout). Check it's reachable.): check it by hand."
    )
    stored = await recovered(session_factory, run)
    assert stored.status == "interrupted" and stored.finished_at is not None
    assert stored.detail == f"The worker stopped during the apply. {state}"
    assert await plan_status(session_factory, plan) == "failed"
    async with session_factory() as s:
        (alert,) = await alerts.open_alerts(s, "target:core-a:apply")
    assert alert.severity == "critical" and alert.message == f"The apply to core-a was interrupted. {state}"
    assert fabric.core_a.writes == []


HOLDERS = (
    "SELECT pid FROM pg_locks WHERE locktype = 'advisory' AND pid <> pg_backend_pid() "
    "AND database = (SELECT oid FROM pg_database WHERE datname = current_database())"
)


async def test_a_run_that_finishes_after_recovery_marked_it_keeps_both_records(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    # The apply's lock connection drops mid-run (Postgres restarts it, say) while the apply itself goes on. With
    # the target's lock free, recovery takes the run for a dead worker's.
    fabric = Fabric()
    target, plan = await approved(session_factory, fabric)
    device = fabric.core_a
    recoveries: list[int] = []

    async def lose_the_lock(seconds: float) -> None:
        device.timer.t += seconds
        if recoveries:
            return
        async with session_factory() as s:
            await s.execute(text(f"SELECT pg_terminate_backend(pid) FROM ({HOLDERS}) AS holders"))
            for _ in range(200):
                if not (await s.scalars(text(HOLDERS))).all():
                    break
                await asyncio.sleep(0.01)
        recoveries.append(await apply_job.recover(session_factory, fabric.sources()))

    device.timer.sleep = lose_the_lock

    run = await apply(session_factory, fabric, target, plan)

    assert recoveries == [1]
    # Recovery's record stands: what it saw then, with the alert it raised. The apply's own end is added to the log.
    assert run.status == "interrupted" and "Its rollback is still armed" in run.detail
    assert run.log == ["interrupted", "the apply itself ended kept: Applied 1 changes and kept them."]
    assert await plan_status(session_factory, plan) == "failed"
    async with session_factory() as s:
        (alert,) = await alerts.open_alerts(s, "target:core-a:apply")
    assert alert.severity == "critical"
    # The change itself was kept, and nothing is left armed.
    assert row(device.state, "interface/vrrp", name="vrrp200-v4")["priority"] == "200"
    assert device.state["system/scheduler"] == []

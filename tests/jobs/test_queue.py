from datetime import UTC, datetime, timedelta

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.jobs import queue
from app.models.job import Job
from app.models.plan import Plan
from app.models.target import Target


async def test_a_second_enqueue_joins_the_queued_job(session_factory: async_sessionmaker[AsyncSession]) -> None:
    async with session_factory.begin() as s:
        assert await queue.enqueue(s, "reconcile") is True
        assert await queue.enqueue(s, "reconcile", delay_seconds=10) is False
    async with session_factory() as s:
        assert len((await s.scalars(select(Job))).all()) == 1


async def test_a_running_job_doesnt_block_a_new_one(session_factory: async_sessionmaker[AsyncSession]) -> None:
    async with session_factory.begin() as s:
        await queue.enqueue(s, "reconcile")
        assert await queue.claim(s, 60) is not None
        assert await queue.enqueue(s, "reconcile") is True


async def test_claim_takes_only_due_jobs_and_skips_locked_ones(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory.begin() as s:
        await queue.enqueue(s, "reconcile", delay_seconds=3600)
    async with session_factory.begin() as s:
        assert await queue.claim(s, 60) is None
        await s.execute(update(Job).values(run_after=datetime.now(UTC) - timedelta(seconds=1)))
    async with session_factory() as holder, holder.begin():
        held = await queue.claim(holder, 60)
        assert held is not None
        # Another worker, while the first still holds the row's lock, finds nothing to take.
        async with session_factory.begin() as other:
            assert await queue.claim(other, 60) is None


async def test_a_dead_workers_job_is_failed(session_factory: async_sessionmaker[AsyncSession]) -> None:
    async with session_factory.begin() as s:
        await queue.enqueue(s, "reconcile")
        job = await queue.claim(s, -1)
        assert job is not None
    async with session_factory.begin() as s:
        assert await queue.expire_leases(s) == 1
    async with session_factory() as s:
        job = await s.get(Job, job.id)
        assert job is not None and job.status == "failed" and job.error


async def a_target_with_two_plans(session_factory: async_sessionmaker[AsyncSession]) -> tuple[Target, Plan, Plan]:
    async with session_factory.begin() as s:
        target = Target(
            name="core-a",
            kind="core",
            address="2001:db8::1",
            managed=True,
            present=True,
            planned_since=datetime.now(UTC),
        )
        s.add(target)
        await s.flush()
        plans = [
            Plan(
                target_id=target.id,
                status=status,
                hash=status,
                fingerprint="f",
                ops=[],
                inverse_ops=[],
                diff="",
                warnings=[],
                guard_violations=[],
                unmanaged=[],
            )
            for status in ("superseded", "approved")
        ]
        s.add_all(plans)
    return target, plans[0], plans[1]


async def test_an_apply_already_queued_is_pointed_at_the_plan_asked_for_last(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    target, first, second = await a_target_with_two_plans(session_factory)
    async with session_factory.begin() as s:
        assert await queue.enqueue(s, "apply", target_id=target.id, plan_id=first.id) is True
        assert await queue.enqueue(s, "apply", target_id=target.id, plan_id=second.id) is False
    async with session_factory() as s:
        (job,) = (await s.scalars(select(Job))).all()
    assert (job.kind, job.target_id, job.plan_id, job.status) == ("apply", target.id, second.id, "queued")


async def test_a_job_failed_for_its_lost_lease_keeps_that_record_when_its_worker_finishes(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    target, _, plan = await a_target_with_two_plans(session_factory)
    async with session_factory.begin() as s:
        await queue.enqueue(s, "apply", target_id=target.id, plan_id=plan.id)
        job = await queue.claim(s, -1)
        assert job is not None
    async with session_factory.begin() as s:
        assert await queue.expire_leases(s) == 1
    # The worker wasn't dead, only slow: it finishes after all, and the record of the lost lease stands.
    async with session_factory.begin() as s:
        current = await s.get(Job, job.id)
        assert current is not None
        await queue.finish(s, current)
    async with session_factory() as s:
        stored = await s.get(Job, job.id)
    assert stored is not None and stored.status == "failed"
    # An apply is never run again by itself, and its error doesn't say it is.
    assert stored.error == queue.stopped_error("apply") and "isn't run again" in stored.error


async def test_only_a_running_job_has_its_lease_renewed(session_factory: async_sessionmaker[AsyncSession]) -> None:
    async with session_factory.begin() as s:
        await queue.enqueue(s, "reconcile")
        queued = await s.scalar(select(Job))
        assert queued is not None
        await queue.renew(s, queued.id, 60)
    async with session_factory.begin() as s:
        job = await queue.claim(s, 60)
        assert job is not None and job.id == queued.id and job.lease_until is not None
        claimed_until = job.lease_until
        await queue.renew(s, job.id, 600)
    async with session_factory.begin() as s:
        running = await s.get(Job, job.id, populate_existing=True)
        assert running is not None and running.lease_until is not None and running.lease_until > claimed_until
        await queue.finish(s, running)
        await queue.renew(s, job.id, 600)
    async with session_factory() as s:
        done = await s.get(Job, job.id, populate_existing=True)
    assert done is not None and done.status == "done" and done.lease_until is None

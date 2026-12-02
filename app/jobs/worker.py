"""The worker: runs queued jobs, and is the scheduler too (docs/06-drift-and-approvals.md).

    uv run python -m app.jobs.worker

Every tick it fails jobs whose worker died, queues a reconcile once one is due, raises "reconcile overdue" for
targets nothing has planned in a while, and marks apply runs a dead worker left behind as interrupted. Any number of
workers can run: the queue's unique index makes a second reconcile join the queued one, and SKIP LOCKED keeps them
off one another's jobs.

Stopping: on SIGTERM (`docker stop`, systemd) the worker finishes the job it's running and then exits, so an apply
isn't cut off mid-run and left to its rollback. Whatever runs the worker must give it longer to stop than an apply
can last, which is T+N and a wait past it: 10 minutes is enough (systemd's TimeoutStopSec, compose's
stop_grace_period). A second SIGTERM, or Ctrl-C, stops it at once: an apply under way is then `interrupted` and its
armed rollback fires.
"""

import asyncio
import contextlib
import logging
import signal
import uuid
from datetime import timedelta

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings, get_settings
from app.database import get_session_factory
from app.jobs import apply as apply_job
from app.jobs import queue
from app.jobs import reconcile as reconcile_job
from app.models.job import Job
from app.services import alerts, sessions, targets

logger = logging.getLogger(__name__)

TICK_SECONDS = 15
IDLE_SECONDS = 1


# The scheduler's transaction lock ('tick'), so two workers' ticks can't both find a reconcile due and queue two.
TICK_LOCK = 0x7469636B


async def tick(session_factory: async_sessionmaker[AsyncSession], settings: Settings) -> None:
    async with session_factory.begin() as session:
        await session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": TICK_LOCK})
        # The database's clock, the one created_at and the other timestamps were written with.
        now = await session.scalar(select(func.now()))
        assert now is not None
        interval = timedelta(seconds=settings.reconcile_interval_seconds)
        await queue.expire_leases(session)
        # Expired sessions and logins that never came back from Kanidm.
        await sessions.clean_up(session)
        last = await queue.last_created(session, "reconcile")
        if last is None or last <= now - interval:
            await queue.enqueue(session, "reconcile")
        cutoff = now - interval * settings.reconcile_overdue_intervals
        already = {a.dedup_key for a in await alerts.open_alerts(session, "target:")}
        for target in await targets.overdue(session, cutoff):
            key = f"target:{target.name}:overdue"
            if key in already:
                # Still overdue: the open alert says so, and its count stays the number of times it was raised.
                continue
            since = target.last_reconciled_at
            when = f"since {since:%Y-%m-%d %H:%M} UTC" if since else "since it became managed"
            await alerts.raise_alert(
                session,
                dedup_key=key,
                topic=key,
                severity="critical",
                message=f"{target.name} hasn't been planned {when}, so drift on it would go unseen.",
                target_id=target.id,
            )


async def _finish(session_factory: async_sessionmaker[AsyncSession], job_id: uuid.UUID, error: str | None) -> Job:
    async with session_factory.begin() as session:
        current = await session.get(Job, job_id, with_for_update=True)
        assert current is not None
        await queue.finish(session, current, error)
        return current


async def _keep_lease(session_factory: async_sessionmaker[AsyncSession], job_id: uuid.UUID, lease: float) -> None:
    while True:
        await asyncio.sleep(lease / 3)
        try:
            async with session_factory.begin() as session:
                await queue.renew(session, job_id, lease)
        except Exception:
            # One failed renewal (the database away for a moment) mustn't end the renewals: the next may be in time.
            logger.warning("Renewing the lease of job %s failed", job_id, exc_info=True)


async def run_one(
    session_factory: async_sessionmaker[AsyncSession], settings: Settings, source: reconcile_job.Sources
) -> Job | None:
    """Claim and run one due job. Returns it, finished, or None if nothing was due."""
    async with session_factory.begin() as session:
        job = await queue.claim(session, settings.job_lease_seconds)
    if job is None:
        return None
    keeper = asyncio.create_task(_keep_lease(session_factory, job.id, settings.job_lease_seconds))
    error: str | None = None
    try:
        if job.kind == "apply":
            assert job.target_id is not None
            run = await apply_job.run(session_factory, source, job.target_id, plan_id=job.plan_id)
            logger.info("apply %s: %s", job.id, run.status)
        else:
            counts = await reconcile_job.run(session_factory, source)
            logger.info("reconcile %s: %s", job.id, counts)
    except (reconcile_job.ReconcileFailed, apply_job.ApplyRefused) as exc:
        error = exc.detail
    except asyncio.CancelledError:
        # The worker is stopping at once: record it now, rather than leave it running until its lease runs out.
        await asyncio.shield(_finish(session_factory, job.id, queue.stopped_error(job.kind)))
        raise
    except Exception:
        logger.exception("Job %s failed", job.id)
        error = "The job failed unexpectedly. See the worker's log."
    finally:
        keeper.cancel()
    return await _finish(session_factory, job.id, error)


async def serve(
    session_factory: async_sessionmaker[AsyncSession],
    settings: Settings,
    source: reconcile_job.Sources,
    stopping: asyncio.Event,
) -> None:
    """Tick and run jobs until `stopping` is set. A job under way is finished first."""
    next_tick = 0.0
    loop = asyncio.get_running_loop()
    while not stopping.is_set():
        if loop.time() >= next_tick:
            try:
                await tick(session_factory, settings)
            except Exception:
                logger.exception("Scheduler tick failed")
            try:
                # Runs left applying by a worker that died (docs/05-apply-and-rollout.md#crash-recovery).
                if recovered := await apply_job.recover(session_factory, source):
                    logger.warning("Recovered %d interrupted apply runs", recovered)
            except Exception:
                logger.exception("Recovering interrupted applies failed")
            next_tick = loop.time() + TICK_SECONDS
        try:
            ran = await run_one(session_factory, settings, source)
        except Exception:
            logger.exception("Claiming a job failed")
            ran = None
        if ran is None:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stopping.wait(), IDLE_SECONDS)


async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    settings = get_settings()
    stopping = asyncio.Event()
    serving = asyncio.current_task()
    assert serving is not None

    def stop() -> None:
        if stopping.is_set():
            logger.warning("Asked to stop again: stopping now")
            serving.cancel()
        else:
            logger.info("Asked to stop: finishing the job under way first, if any")
            stopping.set()

    asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, stop)
    await serve(get_session_factory(), settings, reconcile_job.sources(settings), stopping)


if __name__ == "__main__":
    asyncio.run(main())

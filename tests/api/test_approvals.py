"""Approve, reject and apply through the API, with the audit log (docs/06-drift-and-approvals.md#approvals)."""

import copy
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime

import httpx
import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.api._deps import Person, get_session, require_person
from app.jobs import reconcile
from app.main import create_app
from app.models.alert import Alert
from app.models.audit import AuditLog
from app.models.job import Job
from app.models.plan import Plan
from app.models.run import Run
from app.models.target import Target
from app.services import alerts
from tests.api.test_api import CAPTURE, TOKEN
from tests.jobs.test_reconcile import Devices, sources

ADA = Person(name="ada", session_id=None)


@pytest.fixture
async def person_api(session_factory: async_sessionmaker[AsyncSession]) -> AsyncIterator[httpx.AsyncClient]:
    """The API with ada logged in."""
    app = create_app()

    async def session() -> AsyncIterator[AsyncSession]:
        async with session_factory() as s:
            yield s

    async def ada() -> Person:
        return ADA

    app.dependency_overrides[get_session] = session
    app.dependency_overrides[require_person] = ada
    headers = {"User-Agent": "test-browser", "X-Real-IP": "192.0.2.7"}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test", headers=headers) as c:
        yield c


async def drift(session_factory: async_sessionmaker[AsyncSession], devices: Devices | None = None) -> str:
    devices = devices or Devices()
    devices.live["core-a"] = copy.deepcopy(CAPTURE["live"])
    await reconcile.run(session_factory, sources(devices))
    async with session_factory() as s:
        plan = await s.scalar(select(Plan).where(Plan.status == "open"))
    assert plan is not None
    return str(plan.id)


async def test_changes_need_a_person_and_never_take_the_token(
    api: httpx.AsyncClient, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    plan_id = await drift(session_factory)
    for action in ("approve", "reject", "apply"):
        response = await api.post(f"/api/plans/{plan_id}/{action}", headers=TOKEN)
        assert response.status_code == 401
        assert response.json() == {"detail": "Log in to sharpwire first.", "error_code": "login_required"}


async def test_approve_then_apply_queues_the_job_and_is_audited(
    person_api: httpx.AsyncClient, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    plan_id = await drift(session_factory)

    approved = await person_api.post(f"/api/plans/{plan_id}/approve")
    assert approved.status_code == 200
    assert approved.json()["status"] == "approved" and approved.json()["decided_by"] == "ada"

    applied = await person_api.post(f"/api/plans/{plan_id}/apply")
    assert applied.status_code == 202 and applied.json()["apply_requested_by"] == "ada"
    async with session_factory() as s:
        kinds = list(await s.scalars(select(Job.kind).where(Job.status == "queued")))
    assert "apply" in kinds

    audit = (await person_api.get("/api/audit", headers=TOKEN)).json()
    assert [(e["action"], e["actor"]) for e in audit["items"]] == [("apply", "ada"), ("approve", "ada")]
    entry = audit["items"][1]
    assert entry["resource_type"] == "plan" and entry["resource_id"] == plan_id
    assert entry["ip_address"] == "192.0.2.7" and entry["user_agent"] == "test-browser"
    assert "l2mtu" in entry["metadata"]["diff"]


async def test_apply_needs_an_approved_plan_and_approval_an_open_one(
    person_api: httpx.AsyncClient, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    plan_id = await drift(session_factory)
    response = await person_api.post(f"/api/plans/{plan_id}/apply")
    assert response.status_code == 409 and response.json()["error_code"] == "plan_not_approved"
    await person_api.post(f"/api/plans/{plan_id}/approve")
    again = await person_api.post(f"/api/plans/{plan_id}/approve")
    assert again.status_code == 409 and again.json() == {
        "detail": "Only an open plan can be approved; this one is approved.",
        "error_code": "plan_not_open",
    }
    # A refused change leaves no audit entry of its own.
    audit = (await person_api.get("/api/audit", headers=TOKEN)).json()
    assert [e["action"] for e in audit["items"]] == ["approve"]


async def test_a_plan_breaking_a_hard_guard_cant_be_approved(
    person_api: httpx.AsyncClient, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    plan_id = await drift(session_factory)
    async with session_factory.begin() as s:
        await s.execute(update(Plan).values(guard_violations=["core-a: the plan changes the mgmt interface vlan10."]))
    response = await person_api.post(f"/api/plans/{plan_id}/approve")
    assert response.status_code == 409 and response.json()["error_code"] == "plan_breaks_guard"


async def test_a_rejected_plan_isnt_raised_again(
    person_api: httpx.AsyncClient, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    devices = Devices()
    plan_id = await drift(session_factory, devices)
    rejected = await person_api.post(f"/api/plans/{plan_id}/reject")
    assert rejected.json()["status"] == "rejected"

    await reconcile.run(session_factory, sources(devices))

    async with session_factory() as s:
        statuses = list(await s.scalars(select(Plan.status)))
    assert statuses == ["rejected"]
    alerts = (await person_api.get("/api/alerts", headers=TOKEN)).json()
    assert [a["topic"] for a in alerts["items"]] == []

    # Something else changes: that's a new plan, raised as usual.
    devices.live["core-a"]["interface/vrrp"][0]["priority"] = "150"
    await reconcile.run(session_factory, sources(devices))
    async with session_factory() as s:
        assert await s.scalar(select(Plan).where(Plan.status == "open")) is not None


@pytest.mark.parametrize("between", ["another plan", "in sync"])
async def test_a_rejection_ends_once_the_target_is_seen_in_another_state(
    person_api: httpx.AsyncClient, session_factory: async_sessionmaker[AsyncSession], between: str
) -> None:
    devices = Devices()
    in_sync = copy.deepcopy(devices.live["core-a"])
    plan_id = await drift(session_factory, devices)
    drifted = copy.deepcopy(devices.live["core-a"])
    await person_api.post(f"/api/plans/{plan_id}/reject")

    if between == "in sync":
        devices.live["core-a"] = in_sync
    else:
        devices.live["core-a"]["interface/vrrp"][0]["priority"] = "150"
    await reconcile.run(session_factory, sources(devices))
    # Back to exactly what was rejected, some time later: it's raised again, not hidden for good.
    devices.live["core-a"] = drifted
    await reconcile.run(session_factory, sources(devices))

    async with session_factory() as s:
        rejected = await s.get(Plan, uuid.UUID(plan_id))
        again = await s.scalar(select(Plan).where(Plan.status == "open"))
    assert rejected is not None and again is not None
    assert again.hash == rejected.hash and again.id != rejected.id and rejected.status == "rejected"
    alerts = (await person_api.get("/api/alerts", headers=TOKEN)).json()
    assert [a["topic"] for a in alerts["items"]] == ["target:core-a:drift"]


async def test_a_plan_whose_apply_is_queued_cant_be_rejected_or_applied_again(
    person_api: httpx.AsyncClient, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    plan_id = await drift(session_factory)
    await person_api.post(f"/api/plans/{plan_id}/approve")
    assert (await person_api.post(f"/api/plans/{plan_id}/apply")).status_code == 202

    for action in ("apply", "reject"):
        refused = await person_api.post(f"/api/plans/{plan_id}/{action}")
        assert refused.status_code == 409 and refused.json() == {
            "detail": "The plan is being applied. Wait for its run to finish.",
            "error_code": "plan_being_applied",
        }
    async with session_factory() as s:
        assert list(await s.scalars(select(Job.status).where(Job.kind == "apply"))) == ["queued"]
        assert await s.scalar(select(Plan.status)) == "approved"
    audit = (await person_api.get("/api/audit", headers=TOKEN)).json()
    assert [e["action"] for e in audit["items"]] == ["apply", "approve"]


async def test_an_approved_plan_survives_a_reconcile_that_finds_it_again(
    person_api: httpx.AsyncClient, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    devices = Devices()
    plan_id = await drift(session_factory, devices)
    await person_api.post(f"/api/plans/{plan_id}/approve")
    await reconcile.run(session_factory, sources(devices))
    plan = (await person_api.get(f"/api/plans/{plan_id}", headers=TOKEN)).json()
    assert plan["status"] == "approved"
    targets = (await person_api.get("/api/targets", headers=TOKEN)).json()
    assert next(t for t in targets if t["name"] == "core-a")["open_plan_id"] == plan_id

    # The device changes again: a different plan supersedes it, and the approval is void.
    devices.live["core-a"]["interface/vrrp"][0]["priority"] = "150"
    await reconcile.run(session_factory, sources(devices))
    assert (await person_api.get(f"/api/plans/{plan_id}", headers=TOKEN)).json()["status"] == "superseded"


async def test_runs_are_listed_with_their_export_apart(
    person_api: httpx.AsyncClient, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    plan_id = await drift(session_factory)
    async with session_factory.begin() as s:
        plan = await s.get(Plan, plan_id)
        assert plan is not None
        run = Run(
            target_id=plan.target_id,
            plan_id=plan.id,
            status="kept",
            export="# export",
            requested_by="ada",
            log=["kept"],
        )
        s.add(run)
    runs = (await person_api.get("/api/runs", params={"plan_id": plan_id}, headers=TOKEN)).json()
    assert runs["total"] == 1 and runs["items"][0]["requested_by"] == "ada" and "export" not in runs["items"][0]
    export = (await person_api.get(f"/api/runs/{run.id}/export", headers=TOKEN)).json()
    assert export["export"] == "# export"
    missing = await person_api.get("/api/runs/00000000-0000-0000-0000-000000000000", headers=TOKEN)
    assert missing.status_code == 404 and missing.json()["error_code"] == "run_not_found"


async def test_apply_on_a_leaf_plan_is_refused_before_anything_is_recorded(
    person_api: httpx.AsyncClient, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    plan_id = await drift(session_factory)
    async with session_factory.begin() as s:
        leaf = await s.scalar(select(Target).where(Target.name == "leaf-a"))
        assert leaf is not None and leaf.kind == "leaf"
        await s.execute(update(Plan).values(target_id=leaf.id))
    assert (await person_api.post(f"/api/plans/{plan_id}/approve")).status_code == 200

    response = await person_api.post(f"/api/plans/{plan_id}/apply")

    assert response.status_code == 409 and response.json() == {
        "detail": "Leafs are applied from build step 7, after the hardware spikes. Apply it by hand for now.",
        "error_code": "leaf_apply_not_built",
    }
    async with session_factory() as s:
        assert list(await s.scalars(select(Job).where(Job.kind == "apply"))) == []
        assert list(await s.scalars(select(AuditLog.action))) == ["approve"]
        plan = await s.get(Plan, uuid.UUID(plan_id))
    assert plan is not None and plan.apply_requested_by is None and plan.status == "approved"


async def rolled_back(session_factory: async_sessionmaker[AsyncSession], plan_id: str) -> Run:
    """A run on the plan's target that changed it and didn't end kept, with its alert and an apply-refused one."""
    async with session_factory.begin() as s:
        plan = await s.get(Plan, uuid.UUID(plan_id))
        assert plan is not None
        run = Run(
            target_id=plan.target_id,
            plan_id=plan.id,
            status="rolled_back",
            detail="Rolled back: ping 2001:db8:100::1 is no reply.",
            finished_at=datetime.now(UTC),
        )
        s.add(run)
        await s.flush()
        for topic, severity in (("apply", "critical"), ("apply-refused", "warning")):
            await alerts.raise_alert(
                s,
                dedup_key=f"{topic}:{run.id}",
                topic=f"target:core-a:{topic}",
                severity=severity,  # type: ignore[arg-type]
                message=f"core-a: {topic}",
                target_id=plan.target_id,
            )
    return run


async def test_settling_a_run_withdraws_its_alert_and_is_audited(
    api: httpx.AsyncClient, person_api: httpx.AsyncClient, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    run = await rolled_back(session_factory, await drift(session_factory))

    # The token alone settles nothing.
    refused = await api.post(f"/api/runs/{run.id}/settle", headers=TOKEN)
    assert refused.status_code == 401 and refused.json()["error_code"] == "login_required"

    settled = await person_api.post(f"/api/runs/{run.id}/settle")
    assert settled.status_code == 200
    assert settled.json()["settled_by"] == "ada" and settled.json()["settled_at"] is not None
    # Only the run's own alert: a refused apply's is about another attempt, and stays.
    open_topics = {a["topic"] for a in (await person_api.get("/api/alerts", headers=TOKEN)).json()["items"]}
    assert open_topics == {"target:core-a:drift", "target:core-a:apply-refused"}
    (entry,) = (await person_api.get("/api/audit", headers=TOKEN)).json()["items"]
    assert (entry["action"], entry["actor"], entry["resource_type"], entry["resource_id"]) == (
        "settle",
        "ada",
        "run",
        str(run.id),
    )
    assert entry["metadata"] == {"status": "rolled_back", "detail": "Rolled back: ping 2001:db8:100::1 is no reply."}
    assert entry["ip_address"] == "192.0.2.7"

    again = await person_api.post(f"/api/runs/{run.id}/settle")
    assert again.status_code == 409 and again.json() == {
        "detail": "Only a finished run that didn't end kept needs settling.",
        "error_code": "run_not_unsettled",
    }
    missing = await person_api.post(f"/api/runs/{uuid.uuid4()}/settle")
    assert missing.status_code == 404 and missing.json()["error_code"] == "run_not_found"
    assert (await person_api.get("/api/audit", headers=TOKEN)).json()["total"] == 1


@pytest.mark.parametrize("status", ["kept", "applying", "refused", "stale"])
async def test_a_run_that_needs_no_settling_cant_be_settled(
    person_api: httpx.AsyncClient, session_factory: async_sessionmaker[AsyncSession], status: str
) -> None:
    run = await rolled_back(session_factory, await drift(session_factory))
    async with session_factory.begin() as s:
        await s.execute(update(Run).values(status=status))
    response = await person_api.post(f"/api/runs/{run.id}/settle")
    assert response.status_code == 409 and response.json()["error_code"] == "run_not_unsettled"
    async with session_factory() as s:
        assert (await s.scalar(select(Run.settled_at))) is None
        assert await s.scalar(select(AuditLog)) is None
        # Its alert stays open.
        assert len(await alerts.open_alerts(s, "target:core-a:apply")) == 2


async def test_an_alert_is_acknowledged_through_the_api_by_a_person_only(
    api: httpx.AsyncClient, person_api: httpx.AsyncClient, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    await drift(session_factory)
    async with session_factory() as s:
        alert = await s.scalar(select(Alert))
    assert alert is not None

    refused = await api.post(f"/api/alerts/{alert.id}/ack", headers=TOKEN)
    assert refused.status_code == 401 and refused.json()["error_code"] == "login_required"

    seen = await person_api.post(f"/api/alerts/{alert.id}/ack")
    assert seen.status_code == 200
    body = seen.json()
    assert body["acknowledged_by"] == "ada" and body["acknowledged_at"] is not None and body["resolved_at"] is None
    (entry,) = (await person_api.get("/api/audit", headers=TOKEN)).json()["items"]
    assert (entry["action"], entry["resource_type"], entry["resource_id"]) == ("acknowledge", "alert", str(alert.id))
    assert entry["metadata"] == {"message": alert.message}

    missing = await person_api.post(f"/api/alerts/{uuid.uuid4()}/ack")
    assert missing.status_code == 404 and missing.json() == {
        "detail": "There's no alert with that ID.",
        "error_code": "alert_not_found",
    }
    assert (await person_api.get("/api/audit", headers=TOKEN)).json()["total"] == 1

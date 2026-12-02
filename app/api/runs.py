import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy import func, select

from app.api._audit import client
from app.api._deps import Person, PersonDep, Session, require_token
from app.enums import RunStatus
from app.errors import AppHTTPException
from app.models.run import Run
from app.models.target import Target
from app.schemas.run import RunExport, RunPage, RunResponse
from app.services import alerts, audit
from app.services import runs as run_service

router = APIRouter(prefix="/api/runs", tags=["runs"], dependencies=[Depends(require_token)])
# Changes need a person, never the token.
router_changes = APIRouter(prefix="/api/runs", tags=["runs"])


@router.get("")
async def list_runs(
    session: Session,
    target_id: uuid.UUID | None = None,
    plan_id: uuid.UUID | None = None,
    status: RunStatus | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> RunPage:
    """Apply runs, newest first."""
    query = select(Run)
    if target_id is not None:
        query = query.where(Run.target_id == target_id)
    if plan_id is not None:
        query = query.where(Run.plan_id == plan_id)
    if status is not None:
        query = query.where(Run.status == status)
    total = await session.scalar(select(func.count()).select_from(query.subquery()))
    rows = await session.scalars(query.order_by(Run.created_at.desc(), Run.id).limit(limit).offset(offset))
    return RunPage(items=[RunResponse.model_validate(r) for r in rows], total=int(total or 0))


async def _run(session: Session, run_id: uuid.UUID) -> Run:
    run = await session.get(Run, run_id)
    if run is None:
        raise AppHTTPException(404, "There's no run with that ID.", error_code="run_not_found")
    return run


@router.get("/{run_id}")
async def get_run(session: Session, run_id: uuid.UUID) -> RunResponse:
    return RunResponse.model_validate(await _run(session, run_id))


@router.get("/{run_id}/export")
async def get_run_export(session: Session, run_id: uuid.UUID) -> RunExport:
    """The device's export, taken before the run changed anything."""
    run = await _run(session, run_id)
    return RunExport(id=run.id, export=run.export)


async def settle(session: Session, request: Request, person: Person, run_id: uuid.UUID) -> Run:
    """A person checked the device after a run that didn't end kept: the core pair may be applied again."""
    run = await _run(session, run_id)
    try:
        await run_service.settle(session, run, person.name)
    except run_service.SettleError as exc:
        await session.rollback()
        raise AppHTTPException(409, exc.detail, error_code=exc.error_code) from exc
    target = await session.get(Target, run.target_id)
    if target is not None:
        await alerts.withdraw(session, f"target:{target.name}:apply", exact=True)
    await audit.record(
        session, client(request, person), "settle", "run", run.id, {"status": run.status, "detail": run.detail}
    )
    await session.commit()
    return run


@router_changes.post("/{run_id}/settle")
async def settle_run(session: Session, request: Request, person: PersonDep, run_id: uuid.UUID) -> RunResponse:
    """Mark a run that didn't end kept as settled, after checking the device."""
    return RunResponse.model_validate(await settle(session, request, person, run_id))

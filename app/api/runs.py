import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Query
from sqlalchemy import func, select

from app.api._deps import Session, require_token
from app.enums import RunStatus
from app.errors import AppHTTPException
from app.models.run import Run
from app.schemas.run import RunExport, RunPage, RunResponse

router = APIRouter(prefix="/api/runs", tags=["runs"], dependencies=[Depends(require_token)])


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

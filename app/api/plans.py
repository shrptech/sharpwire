import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy import func, select

from app.api._audit import client
from app.api._deps import Person, PersonDep, Session, require_token
from app.enums import PlanStatus
from app.errors import AppHTTPException
from app.jobs import queue
from app.models.plan import Plan
from app.models.target import Target
from app.schemas.plan import PlanPage, PlanResponse
from app.services import approvals, audit

# Reading needs the API token; every change needs a person (PersonDep), and never takes the token.
router = APIRouter(prefix="/api/plans", tags=["plans"])
TOKEN = [Depends(require_token)]


@router.get("", dependencies=TOKEN)
async def list_plans(
    session: Session,
    target_id: uuid.UUID | None = None,
    status: PlanStatus | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> PlanPage:
    """Plans, newest first. `status=open` gives every target's current drift."""
    query = select(Plan)
    if target_id is not None:
        query = query.where(Plan.target_id == target_id)
    if status is not None:
        query = query.where(Plan.status == status)
    total = await session.scalar(select(func.count()).select_from(query.subquery()))
    rows = await session.scalars(query.order_by(Plan.created_at.desc(), Plan.id).limit(limit).offset(offset))
    return PlanPage(items=[PlanResponse.model_validate(p) for p in rows], total=int(total or 0))


async def _plan(session: Session, plan_id: uuid.UUID) -> Plan:
    plan = await session.get(Plan, plan_id)
    if plan is None:
        raise AppHTTPException(404, "There's no plan with that ID.", error_code="plan_not_found")
    return plan


@router.get("/{plan_id}", dependencies=TOKEN)
async def get_plan(session: Session, plan_id: uuid.UUID) -> PlanResponse:
    return PlanResponse.model_validate(await _plan(session, plan_id))


async def decide(session: Session, request: Request, person: Person, plan_id: uuid.UUID, action: str) -> Plan:
    """Approve, reject or apply, and the audit entry with it, in one transaction. The UI's forms use it too."""
    plan = await _plan(session, plan_id)
    if action == "apply":
        # Refused here, before anything is recorded or queued. The apply job refuses a leaf too.
        target = await session.get(Target, plan.target_id)
        if target is None or target.kind != "core":
            raise AppHTTPException(
                409,
                "Leafs are applied from build step 7, after the hardware spikes. Apply it by hand for now.",
                error_code="leaf_apply_not_built",
            )
    try:
        if action == "approve":
            await approvals.approve(session, plan, person.name)
        elif action == "reject":
            await approvals.reject(session, plan, person.name)
        else:
            await approvals.request_apply(session, plan, person.name)
            await queue.enqueue(session, "apply", target_id=plan.target_id, plan_id=plan.id)
    except approvals.ApprovalError as exc:
        await session.rollback()
        raise AppHTTPException(409, exc.detail, error_code=exc.error_code) from exc
    await audit.record(session, client(request, person), action, "plan", plan.id, audit.plan_snapshot(plan))
    await session.commit()
    return plan


@router.post("/{plan_id}/approve")
async def approve_plan(session: Session, request: Request, person: PersonDep, plan_id: uuid.UUID) -> PlanResponse:
    """Approve an open plan, after reading its diff and warnings. A plan breaking a hard guard can't be approved."""
    return PlanResponse.model_validate(await decide(session, request, person, plan_id, "approve"))


@router.post("/{plan_id}/reject")
async def reject_plan(session: Session, request: Request, person: PersonDep, plan_id: uuid.UUID) -> PlanResponse:
    """Reject a plan. The same plan isn't raised again while the device and NetBox stay as they are."""
    return PlanResponse.model_validate(await decide(session, request, person, plan_id, "reject"))


@router.post("/{plan_id}/apply", status_code=202)
async def apply_plan(session: Session, request: Request, person: PersonDep, plan_id: uuid.UUID) -> PlanResponse:
    """Queue the apply of an approved plan. The run shows under /api/runs."""
    return PlanResponse.model_validate(await decide(session, request, person, plan_id, "apply"))

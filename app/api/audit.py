import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Query
from sqlalchemy import func, select

from app.api._deps import Session, require_token
from app.models.audit import AuditLog
from app.schemas.audit import AuditLogPage, AuditLogResponse

router = APIRouter(prefix="/api/audit", tags=["audit"], dependencies=[Depends(require_token)])


@router.get("")
async def list_audit(
    session: Session,
    resource_id: uuid.UUID | None = None,
    actor: str | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> AuditLogPage:
    """Every change a person asked for, newest first."""
    query = select(AuditLog)
    if resource_id is not None:
        query = query.where(AuditLog.resource_id == resource_id)
    if actor is not None:
        query = query.where(AuditLog.actor == actor)
    total = await session.scalar(select(func.count()).select_from(query.subquery()))
    rows = await session.scalars(query.order_by(AuditLog.occurred_at.desc(), AuditLog.id).limit(limit).offset(offset))
    return AuditLogPage(items=[AuditLogResponse.model_validate(a) for a in rows], total=int(total or 0))

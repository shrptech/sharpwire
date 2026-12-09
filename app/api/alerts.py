import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy import func, select

from app.api._audit import client
from app.api._deps import Person, PersonDep, Session, require_token
from app.errors import AppHTTPException
from app.models.alert import Alert
from app.schemas.alert import AlertPage, AlertResponse
from app.services import alerts, audit

router = APIRouter(prefix="/api/alerts", tags=["alerts"], dependencies=[Depends(require_token)])
# Changes need a person, never the token.
router_changes = APIRouter(prefix="/api/alerts", tags=["alerts"])


@router.get("")
async def list_alerts(
    session: Session,
    resolved: bool = False,
    target_id: uuid.UUID | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> AlertPage:
    """Open alerts, critical first and then newest first; `resolved=true` gives the resolved ones instead."""
    query = select(Alert).where(Alert.resolved_at.is_not(None) if resolved else Alert.resolved_at.is_(None))
    if target_id is not None:
        query = query.where(Alert.target_id == target_id)
    total = await session.scalar(select(func.count()).select_from(query.subquery()))
    order = (Alert.severity != "critical", Alert.last_seen_at.desc(), Alert.id)
    rows = await session.scalars(query.order_by(*order).limit(limit).offset(offset))
    return AlertPage(items=[AlertResponse.model_validate(a) for a in rows], total=int(total or 0))


async def acknowledge(session: Session, request: Request, person: Person, alert_id: uuid.UUID) -> Alert:
    """Mark an alert as seen, and the audit entry with it, in one transaction. The UI's form uses it too."""
    alert = await session.get(Alert, alert_id, with_for_update=True)
    if alert is None:
        raise AppHTTPException(404, "There's no alert with that ID.", error_code="alert_not_found")
    await alerts.acknowledge(session, alert, person.name)
    await audit.record(session, client(request, person), "acknowledge", "alert", alert.id, {"message": alert.message})
    await session.commit()
    return alert


@router_changes.post("/{alert_id}/ack")
async def acknowledge_alert(
    session: Session, request: Request, person: PersonDep, alert_id: uuid.UUID
) -> AlertResponse:
    """Mark an alert as seen. It stays open until its condition clears."""
    return AlertResponse.model_validate(await acknowledge(session, request, person, alert_id))

"""The operator UI: server-rendered pages over the JSON API's data and actions (docs/06-drift-and-approvals.md).

Every page needs a person logged in through Kanidm; without one it sends the browser to /login and back. Forms post
the session's CSRF token, and each action goes through the same code as its API endpoint, audit entry included. A
refusal comes back to the page as a short message, chosen here by error code, never taken from the URL.
"""

import json
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from sqlalchemy import func, select

from app.api import plans as plans_api
from app.api import runs as runs_api
from app.api._audit import client
from app.api._deps import SESSION_COOKIE, Person, Session, require_person
from app.errors import AppHTTPException
from app.models.alert import Alert
from app.models.audit import AuditLog
from app.models.plan import Plan
from app.models.run import Run
from app.models.target import Target
from app.services import alerts, approvals, audit, sessions
from app.services import runs as run_service

router = APIRouter(include_in_schema=False)
templates = Jinja2Templates(directory=Path(__file__).parent.parent / "templates")

# What a refused action says on the page. The page never shows text from the URL.
MESSAGES = {
    "plan_not_open": "That plan isn't open any more. The page shows where it is now.",
    "plan_breaks_guard": "The plan breaks a hard guard, which nothing overrides. Make NetBox match the device instead.",
    "plan_not_approved": "Approve the plan before applying it.",
    "plan_being_applied": "The plan is being applied. Wait for its run to finish.",
    "plan_not_found": "There's no such plan.",
    "alert_not_found": "There's no such alert.",
    "csrf_failed": "The page was out of date. Try again.",
    "run_not_unsettled": "That run doesn't need settling.",
}


async def _viewer(request: Request, session: Session) -> Person | None:
    row = await sessions.find(session, request.cookies.get(SESSION_COOKIE))
    if row is None:
        return None
    return Person(name=row.name, session_id=row.id, csrf_token=row.csrf_token, subject=row.subject)


def _to_login(request: Request) -> RedirectResponse:
    return RedirectResponse(f"/login?next={quote(request.url.path)}", status_code=303)


async def _page(request: Request, session: Session, person: Person, name: str, **context: Any) -> HTMLResponse:
    open_alerts = list(await session.scalars(select(Alert.severity).where(Alert.resolved_at.is_(None))))
    return templates.TemplateResponse(
        request,
        name,
        {
            "person": person,
            "open_alerts": len(open_alerts),
            "critical_alerts": open_alerts.count("critical"),
            "error": MESSAGES.get(request.query_params.get("error", ""), ""),
            **context,
        },
    )


@router.get("/")
async def index(request: Request, session: Session) -> Response:
    person = await _viewer(request, session)
    if person is None:
        return _to_login(request)
    rows = []
    for target in await session.scalars(select(Target).order_by(Target.kind, Target.name)):
        plan = await session.scalar(
            select(Plan).where(Plan.target_id == target.id, Plan.status.in_(("open", "approved")))
        )
        run = await session.scalar(
            select(Run).where(Run.target_id == target.id).order_by(Run.created_at.desc()).limit(1)
        )
        rows.append({"target": target, "plan": plan, "run": run})
    open_alerts = list(await session.scalars(select(Alert).where(Alert.resolved_at.is_(None))))
    return await _page(request, session, person, "index.html", targets=rows, alerts=open_alerts)


@router.get("/plans")
async def plan_list(request: Request, session: Session) -> Response:
    person = await _viewer(request, session)
    if person is None:
        return _to_login(request)
    names = {t.id: t.name for t in await session.scalars(select(Target))}

    def rows(plans: Any) -> list[dict[str, Any]]:
        return [{"plan": p, "target": names.get(p.target_id, "?")} for p in plans]

    current = await session.scalars(select(Plan).where(Plan.status.in_(("open", "approved"))).order_by(Plan.created_at))
    recent = await session.scalars(
        select(Plan).where(Plan.status.not_in(("open", "approved"))).order_by(Plan.created_at.desc()).limit(50)
    )
    return await _page(request, session, person, "plans.html", current=rows(current), recent=rows(recent))


@router.get("/plans/{plan_id}")
async def plan_page(request: Request, session: Session, plan_id: uuid.UUID) -> Response:
    person = await _viewer(request, session)
    if person is None:
        return _to_login(request)
    plan = await session.get(Plan, plan_id)
    if plan is None:
        return RedirectResponse("/plans?error=plan_not_found", status_code=303)
    target = await session.get(Target, plan.target_id)
    runs = list(await session.scalars(select(Run).where(Run.plan_id == plan.id).order_by(Run.created_at.desc())))
    # No Apply or Reject while it's being applied: both would be refused.
    applying = await approvals.being_applied(session, plan)
    return await _page(request, session, person, "plan.html", plan=plan, target=target, runs=runs, applying=applying)


@router.get("/runs/{run_id}")
async def run_page(request: Request, session: Session, run_id: uuid.UUID) -> Response:
    person = await _viewer(request, session)
    if person is None:
        return _to_login(request)
    run = await session.get(Run, run_id)
    if run is None:
        return RedirectResponse("/", status_code=303)
    target = await session.get(Target, run.target_id)
    names = sorted(set(run.baseline) | set(run.health))
    checks = [_check(n, run.baseline.get(n, "-"), run.health.get(n, "-"), bool(run.health)) for n in names]
    removed = json.dumps(run.removed_rows, indent=2) if run.removed_rows else ""
    return await _page(
        request,
        session,
        person,
        "run.html",
        run=run,
        target=target,
        checks=checks,
        removed=removed,
        needs_settling=run_service.needs_settling(run),
    )


def _check(name: str, before: str, after: str, measured: bool) -> dict[str, Any]:
    """A health check's row. A BGP session that stayed up grew its uptime: that's no change, a shorter one is."""

    def show(value: str) -> str:
        return f"up, {value.split()[1]} s" if value.startswith("up ") else value

    if before.startswith("up ") and after.startswith("up "):
        changed = int(after.split()[1]) < int(before.split()[1])
    else:
        changed = measured and before != after
    return {"name": name, "before": show(before), "after": show(after), "changed": changed}


@router.get("/alerts")
async def alert_list(request: Request, session: Session) -> Response:
    person = await _viewer(request, session)
    if person is None:
        return _to_login(request)
    open_ = await session.scalars(
        select(Alert)
        .where(Alert.resolved_at.is_(None))
        .order_by(Alert.severity != "critical", Alert.last_seen_at.desc())
    )
    resolved = await session.scalars(
        select(Alert).where(Alert.resolved_at.is_not(None)).order_by(Alert.resolved_at.desc()).limit(50)
    )
    return await _page(request, session, person, "alerts.html", open=list(open_), resolved=list(resolved))


@router.get("/audit")
async def audit_page(request: Request, session: Session) -> Response:
    person = await _viewer(request, session)
    if person is None:
        return _to_login(request)
    entries = await session.scalars(select(AuditLog).order_by(AuditLog.occurred_at.desc(), AuditLog.id).limit(200))
    total = await session.scalar(select(func.count()).select_from(AuditLog))
    return await _page(request, session, person, "audit.html", entries=list(entries), total=total)


# --- Actions ------------------------------------------------------------------------------------------------------


async def _actor(request: Request, session: Session) -> Person | RedirectResponse:
    """The person behind a form, CSRF checked, or where to send the browser instead."""
    try:
        return await require_person(request, session)
    except AppHTTPException as exc:
        if exc.error_code == "login_required":
            return _to_login(request)
        back = request.headers.get("referer") or "/"
        return RedirectResponse(f"{_local(back)}?error={exc.error_code}", status_code=303)


def _local(url: str) -> str:
    """The path of a URL on this site, for going back to it. Anything else is /."""
    path = "/" + url.split("://", 1)[-1].split("/", 1)[-1] if "://" in url else url
    path = path.split("?", 1)[0]
    return sessions.safe_next(path)


@router.post("/plans/{plan_id}/{action}")
async def plan_action(request: Request, session: Session, plan_id: uuid.UUID, action: str) -> Response:
    if action not in ("approve", "reject", "apply"):
        return RedirectResponse(f"/plans/{plan_id}", status_code=303)
    person = await _actor(request, session)
    if isinstance(person, RedirectResponse):
        return person
    try:
        await plans_api.decide(session, request, person, plan_id, action)
    except AppHTTPException as exc:
        return RedirectResponse(f"/plans/{plan_id}?error={exc.error_code}", status_code=303)
    return RedirectResponse(f"/plans/{plan_id}", status_code=303)


@router.post("/runs/{run_id}/settle")
async def run_settle(request: Request, session: Session, run_id: uuid.UUID) -> Response:
    person = await _actor(request, session)
    if isinstance(person, RedirectResponse):
        return person
    try:
        await runs_api.settle(session, request, person, run_id)
    except AppHTTPException as exc:
        return RedirectResponse(f"/runs/{run_id}?error={exc.error_code}", status_code=303)
    return RedirectResponse(f"/runs/{run_id}", status_code=303)


@router.post("/alerts/{alert_id}/ack")
async def alert_ack(request: Request, session: Session, alert_id: uuid.UUID) -> Response:
    person = await _actor(request, session)
    if isinstance(person, RedirectResponse):
        return person
    alert = await session.get(Alert, alert_id, with_for_update=True)
    if alert is None:
        return RedirectResponse("/alerts?error=alert_not_found", status_code=303)
    await alerts.acknowledge(session, alert, person.name)
    await audit.record(session, client(request, person), "acknowledge", "alert", alert.id, {"message": alert.message})
    await session.commit()
    return RedirectResponse("/alerts", status_code=303)

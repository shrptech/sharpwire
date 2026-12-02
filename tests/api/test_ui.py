"""The operator UI: pages need a login, forms carry the CSRF token, and every action goes through the API's code."""

import re
import uuid

import httpx
import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models.alert import Alert
from app.models.audit import AuditLog
from app.models.plan import Plan
from app.models.run import Run
from tests.api.kanidm import FakeKanidm, log_in
from tests.api.test_approvals import drift, rolled_back


def csrf(page: str) -> str:
    found = re.search(r'name="csrf_token" value="([^"]+)"', page)
    assert found is not None
    return found.group(1)


async def test_pages_send_a_stranger_to_login(browser: httpx.AsyncClient) -> None:
    for path in ("/", "/plans", "/alerts", "/audit"):
        response = await browser.get(path)
        assert response.status_code == 303 and response.headers["location"] == f"/login?next={path}"


async def test_approve_and_apply_from_the_plan_page(
    browser: httpx.AsyncClient, kanidm: FakeKanidm, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    plan_id = await drift(session_factory)
    await log_in(browser, kanidm)

    home = await browser.get("/")
    assert home.status_code == 200 and "core-a" in home.text and f"/plans/{plan_id}" in home.text
    assert "default-src 'self'" in home.headers["content-security-policy"]
    page = await browser.get(f"/plans/{plan_id}")
    assert "Approve" in page.text and "l2mtu" in page.text

    approved = await browser.post(f"/plans/{plan_id}/approve", data={"csrf_token": csrf(page.text)})
    assert approved.status_code == 303 and approved.headers["location"] == f"/plans/{plan_id}"
    page = await browser.get(f"/plans/{plan_id}")
    assert "Apply to core-a" in page.text and "Approved by" in page.text

    await browser.post(f"/plans/{plan_id}/apply", data={"csrf_token": csrf(page.text)})
    page = await browser.get(f"/plans/{plan_id}")
    assert "The apply is queued" in page.text
    # While it's being applied the page offers neither Apply nor Reject: both would be refused.
    assert "Apply to core-a" not in page.text and f"/plans/{plan_id}/reject" not in page.text
    async with session_factory() as s:
        actions = list(await s.scalars(select(AuditLog.action).order_by(AuditLog.occurred_at)))
    assert actions == ["login", "approve", "apply"]
    audit = await browser.get("/audit")
    assert "approve" in audit.text and "ada" in audit.text


async def test_a_form_without_the_token_changes_nothing_and_says_so(
    browser: httpx.AsyncClient, kanidm: FakeKanidm, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    plan_id = await drift(session_factory)
    await log_in(browser, kanidm)
    response = await browser.post(
        f"/plans/{plan_id}/approve", data={}, headers={"Referer": f"https://sharpwire.test.invalid/plans/{plan_id}"}
    )
    assert response.status_code == 303 and response.headers["location"] == f"/plans/{plan_id}?error=csrf_failed"
    page = await browser.get(response.headers["location"])
    assert "The page was out of date" in page.text
    async with session_factory() as s:
        assert await s.scalar(select(Plan.status)) == "open"


async def test_a_refusal_shows_our_message_never_the_urls(
    browser: httpx.AsyncClient, kanidm: FakeKanidm, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    plan_id = await drift(session_factory)
    await log_in(browser, kanidm)
    page = await browser.get(f"/plans/{plan_id}")
    response = await browser.post(f"/plans/{plan_id}/apply", data={"csrf_token": csrf(page.text)})
    assert response.headers["location"] == f"/plans/{plan_id}?error=plan_not_approved"
    assert "Approve the plan before applying it." in (await browser.get(response.headers["location"])).text
    crafted = await browser.get(f"/plans/{plan_id}?error=<b>call+this+number</b>")
    assert "call this number" not in crafted.text


async def test_text_from_devices_and_netbox_is_escaped(
    browser: httpx.AsyncClient, kanidm: FakeKanidm, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    plan_id = await drift(session_factory)
    async with session_factory.begin() as s:
        await s.execute(update(Plan).values(diff='~ /interface comment: "<script>alert(1)</script>"'))
    await log_in(browser, kanidm)
    page = await browser.get(f"/plans/{plan_id}")
    assert "<script>alert(1)" not in page.text and "&lt;script&gt;" in page.text


async def test_a_run_page_shows_health_before_and_after(
    browser: httpx.AsyncClient, kanidm: FakeKanidm, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    plan_id = await drift(session_factory)
    async with session_factory.begin() as s:
        plan = await s.get(Plan, plan_id)
        assert plan is not None
        run = Run(
            target_id=plan.target_id,
            plan_id=plan.id,
            status="rolled_back",
            detail="Rolled back: ping 2001:db8:100::1 is no reply.",
            log=["armed", "rolling back"],
            baseline={"ping 2001:db8:100::1": "ok"},
            health={"ping 2001:db8:100::1": "no reply"},
            export="# export",
            removed_rows={"ip/address": [{"address": "192.0.2.1/32"}]},
        )
        s.add(run)
    await log_in(browser, kanidm)
    page = await browser.get(f"/runs/{run.id}")
    assert page.status_code == 200
    assert "Rolled back: ping" in page.text and "no reply" in page.text and "192.0.2.1/32" in page.text


async def test_an_alert_is_acknowledged_from_the_alerts_page(
    browser: httpx.AsyncClient, kanidm: FakeKanidm, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    await drift(session_factory)
    await log_in(browser, kanidm)
    page = await browser.get("/alerts")
    alert_id = re.search(r'action="/alerts/([^/]+)/ack"', page.text)
    assert alert_id is not None
    await browser.post(f"/alerts/{alert_id.group(1)}/ack", data={"csrf_token": csrf(page.text)})
    async with session_factory() as s:
        alert = await s.scalar(select(Alert).where(Alert.resolved_at.is_(None)))
    assert alert is not None and alert.acknowledged_by == "ada" and alert.resolved_at is None
    assert "seen by ada" in (await browser.get("/alerts")).text


async def test_the_stylesheet_is_served(browser: httpx.AsyncClient) -> None:
    response = await browser.get("/static/app.css")
    assert response.status_code == 200 and "--fg" in response.text


def test_a_bgp_session_that_stayed_up_isnt_marked_as_changed() -> None:
    from app.api.ui import _check

    assert _check("bgp x", "up 3600", "up 3840", True, 240) == {
        "name": "bgp x",
        "before": "up, 3600 s",
        "after": "up, 3840 s",
        "changed": False,
    }
    assert _check("bgp x", "up 3600", "up 10", True, 240)["changed"]
    assert _check("bgp x", "up 3600", "down", True, 240)["changed"]
    assert not _check("ping a", "ok", "ok", True, 240)["changed"]
    # Up all along by the uptime, but not by the time that passed: it restarted during the apply.
    assert _check("bgp x", "up 10", "up 12", True, 200)["changed"]
    assert not _check("bgp x", "up 10", "up 12", True, 2)["changed"]


def test_health_rows_are_marked_by_the_applys_own_rule() -> None:
    from app.api.ui import _check
    from app.drivers.routeros.apply import regressions

    cases = [
        ("bgp x", "up 3600", "up 3598"),  # read a moment apart: within the driver's tolerance
        ("bgp x", "up 3600", "up 3000"),
        ("bgp x", "up", "up 5"),  # an uptime that couldn't be read only says it's up
        ("bgp x", "down", "up 5"),  # wasn't healthy before
        ("vrrp vrrp100-v4", "master", "backup"),  # switching is fine
        ("vrrp vrrp100-v4", "master", "init"),
        ("ping a", "ok", "no reply"),
        ("ping a", "no reply", "ok"),
        ("ping a", "ok", "-"),
    ]
    for name, before, after in cases:
        expected = bool(regressions({name: before}, {name: after}, 0))
        assert _check(name, before, after, True, 0)["changed"] is expected, (name, before, after)
    marked = [(before, after) for name, before, after in cases if _check(name, before, after, True, 0)["changed"]]
    assert marked == [("up 3600", "up 3000"), ("master", "init"), ("ok", "no reply"), ("ok", "-")]
    # A run that never got to its health checks marks nothing.
    assert not _check("ping a", "ok", "-", False, 0)["changed"]


async def test_a_form_posted_without_a_session_goes_to_login_and_back_to_its_page(
    browser: httpx.AsyncClient, kanidm: FakeKanidm, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    plan_id = await drift(session_factory)
    run = await rolled_back(session_factory, plan_id)
    async with session_factory() as s:
        alert = await s.scalar(select(Alert))
    assert alert is not None
    # The session ran out while the page was open: the form's own address only takes a POST, so login returns to
    # the page the form is on.
    forms = {
        f"/plans/{plan_id}/approve": f"/plans/{plan_id}",
        f"/plans/{plan_id}/reject": f"/plans/{plan_id}",
        f"/runs/{run.id}/settle": f"/runs/{run.id}",
        f"/alerts/{alert.id}/ack": "/alerts",
    }
    for form, page in forms.items():
        response = await browser.post(form, data={"csrf_token": "from the stale page"})
        assert response.status_code == 303 and response.headers["location"] == f"/login?next={page}", form
    async with session_factory() as s:
        assert await s.scalar(select(Plan.status)) == "open"
        assert await s.scalar(select(Run.settled_at)) is None
        assert await s.scalar(select(AuditLog)) is None

    for page in set(forms.values()):
        back = await log_in(browser, kanidm, page)
        assert back.headers["location"] == page
        assert (await browser.get(page)).status_code == 200


async def test_a_run_is_settled_from_its_page(
    browser: httpx.AsyncClient, kanidm: FakeKanidm, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    run = await rolled_back(session_factory, await drift(session_factory))
    await log_in(browser, kanidm)
    page = await browser.get(f"/runs/{run.id}")
    assert "Mark settled" in page.text

    forged = await browser.post(f"/runs/{run.id}/settle", data={"csrf_token": "wrong"})
    assert forged.status_code == 303 and forged.headers["location"] == f"/runs/{run.id}?error=csrf_failed"
    assert "The page was out of date" in (await browser.get(forged.headers["location"])).text
    async with session_factory() as s:
        assert await s.scalar(select(Run.settled_at)) is None

    settled = await browser.post(f"/runs/{run.id}/settle", data={"csrf_token": csrf(page.text)})
    assert settled.status_code == 303 and settled.headers["location"] == f"/runs/{run.id}"
    after = await browser.get(f"/runs/{run.id}")
    assert "Settled by ada" in after.text and "Mark settled" not in after.text
    async with session_factory() as s:
        actions = list(await s.scalars(select(AuditLog.action).order_by(AuditLog.occurred_at)))
        open_topics = set(await s.scalars(select(Alert.topic).where(Alert.resolved_at.is_(None))))
    assert actions == ["login", "settle"]
    assert open_topics == {"target:core-a:drift", "target:core-a:apply-refused"}

    again = await browser.post(f"/runs/{run.id}/settle", data={"csrf_token": csrf(page.text)})
    assert again.headers["location"] == f"/runs/{run.id}?error=run_not_unsettled"
    assert "That run doesn&#39;t need settling." in (await browser.get(again.headers["location"])).text


async def test_refusals_from_the_shared_actions_come_back_to_the_page(
    browser: httpx.AsyncClient, kanidm: FakeKanidm, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    await drift(session_factory)
    await log_in(browser, kanidm)
    token = csrf((await browser.get("/alerts")).text)

    gone = await browser.post(f"/alerts/{uuid.uuid4()}/ack", data={"csrf_token": token})
    assert gone.status_code == 303 and gone.headers["location"] == "/alerts?error=alert_not_found"
    assert "There&#39;s no such alert." in (await browser.get(gone.headers["location"])).text
    forged = await browser.post(f"/alerts/{uuid.uuid4()}/ack", data={})
    assert forged.headers["location"] == "/alerts?error=csrf_failed"
    async with session_factory() as s:
        assert list(await s.scalars(select(AuditLog.action))) == ["login"]


async def test_apply_on_a_leaf_plan_says_why_on_the_page(
    browser: httpx.AsyncClient, kanidm: FakeKanidm, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    from app.models.target import Target

    plan_id = await drift(session_factory)
    async with session_factory.begin() as s:
        leaf = await s.scalar(select(Target).where(Target.name == "leaf-a"))
        assert leaf is not None
        await s.execute(update(Plan).values(target_id=leaf.id, status="approved"))
    await log_in(browser, kanidm)
    page = await browser.get(f"/plans/{plan_id}")
    # The page offers no Apply for a leaf; a form posted anyway is refused like the API's.
    assert f"/plans/{plan_id}/apply" not in page.text
    response = await browser.post(f"/plans/{plan_id}/apply", data={"csrf_token": csrf(page.text)})
    assert response.headers["location"] == f"/plans/{plan_id}?error=leaf_apply_not_built"
    assert "Leafs are applied from build step 7." in (await browser.get(response.headers["location"])).text


@pytest.mark.parametrize("path", ["/login", "/auth/callback"])
async def test_login_pages_have_no_menu_or_logout_form(
    browser: httpx.AsyncClient, kanidm: FakeKanidm, path: str
) -> None:
    kanidm.down = True
    page = await browser.get(path)
    assert page.status_code in (400, 502) and "Login failed" in page.text
    assert "/logout" not in page.text and 'href="/plans"' not in page.text

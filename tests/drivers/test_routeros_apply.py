"""The apply engine against an in-memory device (tests/drivers/routeros_fake.py). The CHR lab runs it for real."""

from datetime import timedelta

import pytest

from app.drivers.routeros import diff as routeros_diff
from app.drivers.routeros.apply import Apply, core_health, regressions, write
from app.drivers.routeros.plan import CORE_MENUS, fingerprint, plan_core
from app.drivers.routeros.render import render_core
from app.drivers.routeros.script import FIRED, command, rollback_script, scheduler_names, script_name
from app.schemas.plan import Op
from tests.drivers.routeros_device import device_view, row
from tests.drivers.routeros_fake import FakeDevice
from tests.fixtures.example_network import example_network

NETWORK = example_network()
CORE = NETWORK.cores[0]
DESIRED = render_core(NETWORK, CORE)


def drifted() -> dict:
    """core-a with two changes to make: a VRRP priority set back, and a missing public gateway address added."""
    live = device_view(DESIRED)
    row(live, "interface/vrrp", name="vrrp200-v4")["priority"] = "150"
    live["ipv6/address"] = [r for r in live["ipv6/address"] if r["interface"] != "vrrp200-v6"]
    return live


def setup(live: dict | None = None) -> tuple[FakeDevice, Apply]:
    live = live if live is not None else drifted()
    draft = plan_core(NETWORK, CORE, live)
    device = FakeDevice(live, draft.inverse_ops, CORE_MENUS)
    run = Apply(
        device=device,
        connect=device.connect,
        run="r1",
        desired=DESIRED,
        menus=CORE_MENUS,
        ops=draft.ops,
        inverse_ops=draft.inverse_ops,
        expected_fingerprint=draft.fingerprint,
        spec=core_health(NETWORK, CORE),
        clock=device.timer,
    )
    return device, run


def in_sync(device: FakeDevice) -> bool:
    return routeros_diff.diff(DESIRED, device.state, CORE_MENUS).ops == ()


def armed(device: FakeDevice) -> list[str]:
    return [r["name"] for r in device.state["system/scheduler"]]


async def test_a_healthy_apply_is_kept_and_leaves_nothing_armed() -> None:
    device, run = setup()
    result = await run()
    assert result.status == "kept", result.log
    assert in_sync(device)
    assert armed(device) == [] and device.state["system/script"] == []
    assert device.ran_rollback == 0
    assert result.export and result.baseline and result.health
    assert result.log[-1] == "kept"


async def test_a_stale_plan_changes_nothing() -> None:
    device, run = setup()
    row(device.state, "interface/vlan", name="vlan10")["mtu"] = "1400"
    result = await run()
    assert result.status == "stale"
    assert device.writes == []


async def test_a_rollback_that_doesnt_parse_changes_nothing() -> None:
    device, run = setup()
    device.parse_fails = True
    before = fingerprint(device.state, CORE_MENUS)
    result = await run()
    assert result.status == "refused" and "doesn't parse" in result.detail
    assert fingerprint(device.state, CORE_MENUS) == before
    assert armed(device) == [] and device.state["system/script"] == []


async def test_a_failed_op_rolls_back_what_was_applied() -> None:
    device, run = setup()
    device.fail_on.add("add ipv6/address")
    before = fingerprint(device.state, CORE_MENUS)
    result = await run()
    assert result.status == "rolled_back"
    assert "op 2" in result.detail and "failed" in result.detail
    assert fingerprint(device.state, CORE_MENUS) == before
    assert armed(device) == []


async def test_a_health_regression_rolls_back() -> None:
    device, run = setup()

    async def lose_the_direct_link(seconds: float) -> None:
        device.timer.t += seconds
        device.pings["2001:db8:10:1::1"] = 0  # the other core stops answering over the direct link

    run.clock.sleep = lose_the_direct_link
    result = await run()
    assert result.status == "rolled_back"
    assert "ping 2001:db8:10:1::1 is no reply" in result.detail
    assert device.ran_rollback == 1


async def test_a_bgp_session_that_restarted_is_a_regression() -> None:
    device, run = setup()

    async def restart_after_apply(seconds: float) -> None:
        device.timer.t += seconds
        device.state["routing/bgp/session"][0]["started"] = str(device.timer.t)

    run.clock.sleep = restart_after_apply
    result = await run()
    assert result.status == "rolled_back"
    assert "bgp 2001:db8:10::1 restarted" in result.detail


async def test_checks_that_overrun_never_disarm() -> None:
    # A regression that lasts: the engine gives up before the deadline, well inside T+N, and rolls back itself.
    device, run = setup()

    async def lose_the_gateway(seconds: float) -> None:
        device.timer.t += seconds
        device.pings["2001:db8:100::1"] = 0

    run.clock.sleep = lose_the_gateway
    result = await run()
    assert result.status == "rolled_back"
    assert device.timer.t < (run.rollback_after - timedelta(seconds=60)).total_seconds() + 1
    assert "not healthy before the deadline" in result.detail


async def test_a_rollback_that_fires_just_before_disarming_is_reported_as_rolled_back() -> None:
    device, run = setup()
    device.fire_on_disarm = True
    before = fingerprint(device.state, CORE_MENUS)
    result = await run()
    assert result.status == "rolled_back", result.log
    assert fingerprint(device.state, CORE_MENUS) == before


async def test_the_timer_fires_if_the_controller_never_comes_back() -> None:
    # Arm, apply, then nothing: the device's own one-shot reverts the change at T+N.
    device, run = setup()
    before = fingerprint(device.state, CORE_MENUS)
    await run._arm()
    for op in run.ops:
        await write(device, op)
    assert in_sync(device)
    device.timer.t += 301
    device.tick()
    assert fingerprint(device.state, CORE_MENUS) == before
    assert device.state["system/script"][0]["comment"] == FIRED


# --- Pieces ----------------------------------------------------------------------------------------------------------


def test_regressions() -> None:
    before = {
        "ping a": "ok",
        "vrrp x": "master",
        "bgp b": "up 100",
        "interface/vlan v": "down",
        "interface/vlan w": "ok",
    }
    assert regressions(before, {**before, "vrrp x": "backup", "bgp b": "up 130"}, 30, set()) == []
    assert regressions(before, {**before, "bgp b": "up 10"}, 30, set()) == ["bgp b restarted"]
    assert regressions(before, {**before, "vrrp x": "down", "ping a": "no reply", "bgp b": "up 130"}, 30, set()) == [
        "ping a is no reply",
        "vrrp x is down",
    ]
    # A row the plan removes, and one that was already down, don't count.
    after = {**before, "interface/vlan w": "missing", "bgp b": "up 130"}
    assert regressions(before, after, 30, {"interface/vlan w"}) == []


def test_core_health_checks_the_core_links_and_the_gateways() -> None:
    spec = core_health(NETWORK, CORE)
    assert spec.pings == ("2001:db8:10:1::1", "2001:db8:10::1", "2001:db8:100::1")
    assert spec.gateways == ("vrrp10-v6", "vrrp200-v4", "vrrp200-v6")
    assert spec.interfaces["interface/ethernet"] == ("sfp-sfpplus1", "sfp-sfpplus2", "sfp-sfpplus4")


def test_the_rollback_script_reverts_each_op_on_its_own_and_marks_itself() -> None:
    ops = [
        Op(action="set", path="interface/vrrp", key={"name": "vrrp200-v4"}, fields={"priority": "150"}),
        Op(action="remove", path="ipv6/address", key={"address": "2001:db8:70:200::1/64", "interface": "vrrp200-v6"}),
        Op(action="add", path="interface/vlan", key={"name": "vlan9"}, fields={"name": "vlan9", "comment": 'a "b" $c'}),
        Op(action="set", path="interface/bonding", key={"name": "bonding1"}, fields={"mlag-id": None, "mtu": None}),
    ]
    script = rollback_script("r1", ops)
    assert script.splitlines() == [
        ':log warning "sharpwire rollback r1: start"',
        ':do { /interface vrrp set [find name="vrrp200-v4"] priority="150" } on-error={ :log error '
        '"sharpwire rollback r1: op 1 failed: ~ /interface/vrrp name=vrrp200-v4: priority: (default) -> 150" }',
        ':do { /ipv6 address remove [find address="2001:db8:70:200::1/64" interface="vrrp200-v6"] } on-error={ '
        ':log error "sharpwire rollback r1: op 2 failed: - /ipv6/address address=2001:db8:70:200::1/64 '
        'interface=vrrp200-v6" }',
        ':do { /interface vlan add name="vlan9" comment="a \\"b\\" \\$c" } on-error={ :log error '
        '"sharpwire rollback r1: op 3 failed: + /interface/vlan name=vlan9 comment=\\"a \\"b\\" \\$c\\"" }',
        ':do { /interface bonding set [find name="bonding1"] !mlag-id mtu="1500" } on-error={ :log error '
        '"sharpwire rollback r1: op 4 failed: ~ /interface/bonding name=bonding1: mlag-id: (default) -> (default), '
        'mtu: (default) -> (default)" }',
        ':do { /system scheduler remove [find name="sharpwire-rb-r1-at"] } on-error={}',
        ':do { /system scheduler remove [find name="sharpwire-rb-r1-boot"] } on-error={}',
        '/system script set [find name="sharpwire-rb-r1"] comment="sharpwire rollback fired"',
        ':log warning "sharpwire rollback r1: done"',
    ]
    assert (
        scheduler_names("r1") == ("sharpwire-rb-r1-at", "sharpwire-rb-r1-boot")
        and script_name("r1") == "sharpwire-rb-r1"
    )


def test_a_move_places_before_its_neighbour() -> None:
    op = Op(
        action="move",
        path="routing/filter/rule",
        key={"chain": "c", "comment": "x"},
        place_before={"chain": "c", "comment": "y"},
    )
    assert (
        command(op) == '/routing filter rule move [find chain="c" comment="x"] destination=[find chain="c" comment="y"]'
    )


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        ({"mtu": None}, ["set interface/bonding {'name': 'bonding1'} {'mtu': '1500'}"]),
        ({"mlag-id": None}, ["unset interface/bonding {'name': 'bonding1'} mlag-id"]),
        ({"comment": None}, ["set interface/bonding {'name': 'bonding1'} {'comment': ''}"]),
    ],
)
async def test_a_field_set_to_none_goes_back_to_its_default(fields: dict, expected: list[str]) -> None:
    device = FakeDevice(device_view(DESIRED))
    await write(device, Op(action="set", path="interface/bonding", key={"name": "bonding1"}, fields=fields))
    assert device.writes == expected

"""The apply engine against an in-memory device (tests/drivers/routeros_fake.py). The CHR lab runs it for real."""

from datetime import timedelta
from ipaddress import ip_interface

import pytest

from app.drivers.routeros import diff as routeros_diff
from app.drivers.routeros.apply import Apply, core_health, regressions, write
from app.drivers.routeros.plan import CORE_MENUS, fingerprint, plan_core
from app.drivers.routeros.render import render_core
from app.drivers.routeros.resources import item, to_rsc
from app.drivers.routeros.script import FIRED, command, quote, rollback_script, scheduler_names, script_name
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
    # Nothing of the run stays on the device: no entry, and the fired script is taken away.
    assert armed(device) == [] and device.state["system/script"] == []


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
    assert regressions(before, {**before, "vrrp x": "backup", "bgp b": "up 130"}, 30) == []
    assert regressions(before, {**before, "bgp b": "up 10"}, 30) == ["bgp b restarted"]
    assert regressions(before, {**before, "vrrp x": "down", "ping a": "no reply", "bgp b": "up 130"}, 30) == [
        "ping a is no reply",
        "vrrp x is down",
    ]
    # One that was already down doesn't count; one that went missing does. (A row the plan removes is never
    # checked: the checks come from the render the plan leads to.)
    after = {**before, "interface/vlan v": "missing", "bgp b": "up 130"}
    assert regressions(before, after, 30) == []
    assert regressions(before, {**after, "interface/vlan w": "missing"}, 30) == ["interface/vlan w is missing"]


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
        '"sharpwire rollback r1: op 3 failed: + /interface/vlan name=vlan9 comment=\\"a \\\\\\"b\\\\\\" \\$c\\"" }',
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


# --- What the branch review found ------------------------------------------------------------------------------


async def test_leftover_rollback_entries_refuse_the_apply() -> None:
    device, run = setup()
    await device.add("system/scheduler", {"name": "sharpwire-rb-old-boot", "start-time": "startup"})
    result = await run()
    assert result.status == "refused" and "sharpwire-rb-old-boot" in result.detail
    assert device.writes == ["add system/scheduler {'name': 'sharpwire-rb-old-boot', 'start-time': 'startup'}"]


async def test_a_timer_that_wouldnt_fire_at_t_plus_n_refuses_and_cleans_up() -> None:
    device, run = setup()
    original = device.add

    async def clock_stepped(path: str, fields: dict) -> dict:
        row = await original(path, fields)
        if "next-run" in row:
            row["next-run"] = "2026-12-02 13:05:00"  # an hour later than armed, as after a clock step
        return row

    device.add = clock_stepped  # type: ignore[method-assign]
    result = await run()
    assert result.status == "refused" and "wouldn't fire the rollback at T+N" in result.detail
    assert armed(device) == [] and device.state["system/script"] == []


async def test_a_write_that_times_out_while_arming_is_cleaned_up() -> None:
    from app.drivers.routeros.client import RouterOSTimeout

    device, run = setup()
    original = device.add

    async def stored_then_timed_out(path: str, fields: dict) -> dict:
        row = await original(path, fields)
        if fields.get("name", "").endswith("-at"):
            raise RouterOSTimeout("didn't answer in time. A write may still have happened.")
        return row

    device.add = stored_then_timed_out  # type: ignore[method-assign]
    result = await run()
    assert result.status == "refused" and "what was written is gone" in result.detail
    assert armed(device) == [] and device.state["system/script"] == []


async def test_a_rollback_that_leaves_the_device_otherwise_is_rollback_failed() -> None:
    device, run = setup()
    device.fail_on.add("add ipv6/address")
    device.inverse_ops = []  # the script runs and marks itself, but restores nothing
    result = await run()
    assert result.status == "rollback_failed" and "only in part" in result.detail


async def test_no_export_means_nothing_to_restore_from() -> None:
    device, run = setup()

    async def failed_export() -> str:
        return "failure: not enough permissions"

    device.export = failed_export  # type: ignore[method-assign]
    result = await run()
    assert result.status == "refused" and "export didn't come back" in result.detail
    assert device.writes == []


async def test_kept_stays_kept_when_tidying_up_fails() -> None:
    from app.drivers.routeros.client import RouterOSError

    device, run = setup()
    original = device.remove

    async def script_removal_fails(path: str, key: dict) -> None:
        if path == "system/script":
            raise RouterOSError("didn't answer")
        await original(path, key)

    device.remove = script_removal_fails  # type: ignore[method-assign]
    result = await run()
    assert result.status == "kept" and in_sync(device) and armed(device) == []
    assert "the spent rollback script is still on the device" in result.log


async def test_a_device_that_cant_be_reached_rolls_itself_back_and_is_checked_after_t_plus_n() -> None:
    from app.drivers.routeros.client import RouterOSError

    device, run = setup()
    before = fingerprint(device.state, CORE_MENUS)
    reachable = True
    original_execute = device.execute

    async def lost(script: str) -> str:
        if not reachable:
            raise RouterOSError("didn't answer (ConnectTimeout)")
        return await original_execute(script)

    original_rows = device.rows

    async def rows(path: str, key: dict | None = None, fields: tuple[str, ...] = ()) -> list:
        if not reachable and device.timer.t < 300:
            raise RouterOSError("didn't answer (ConnectTimeout)")
        return await original_rows(path, key, fields)

    async def cut_on_health(seconds: float) -> None:
        nonlocal reachable
        reachable = False  # the change cut sharpwire's own session
        device.timer.t += seconds
        device.tick()

    device.execute = lost  # type: ignore[method-assign]
    device.rows = rows  # type: ignore[method-assign]
    run.clock.sleep = cut_on_health
    result = await run()
    assert result.status == "rolled_back", result.log
    assert "rolled itself back at T+N" in result.detail
    assert fingerprint(device.state, CORE_MENUS) == before


def test_an_uptime_that_cant_be_read_is_up_not_restarted() -> None:
    before = {"bgp a": "up 3600"}
    assert regressions(before, {"bgp a": "up"}, 30) == []
    assert regressions({"bgp a": "up"}, {"bgp a": "down"}, 30) == ["bgp a is down"]


def test_booleans_read_from_rest_are_written_as_yes_and_no_in_the_script() -> None:
    # REST reads back true/false; RouterOS script refuses them ("must be either yes or no", found on the CHR).
    op = Op(
        action="add",
        path="interface/vrrp",
        key={"name": "vrrp200-v4"},
        fields={"name": "vrrp200-v4", "preemption-mode": "false", "disabled": "true"},
    )
    assert command(op) == '/interface vrrp add name="vrrp200-v4" preemption-mode="no" disabled="yes"'
    reset = Op(action="set", path="interface/vlan", key={"name": "vlan10"}, fields={"disabled": None})
    assert command(reset) == '/interface vlan set [find name="vlan10"] disabled="no"'


# --- What the full review found --------------------------------------------------------------------------------


async def test_slow_writes_stop_before_the_timer_and_roll_back() -> None:
    # The first op takes 250 s: the second would be written past the deadline, 60 s inside T+N.
    device, run = setup()
    before = fingerprint(device.state, CORE_MENUS)
    original = device.set

    async def slow_set(path: str, key: dict, fields: dict) -> None:
        await original(path, key, fields)
        device.timer.t += 250
        device.tick()

    device.set = slow_set  # type: ignore[method-assign]
    result = await run()
    assert result.status == "rolled_back", result.log
    assert "no time left before the rollback fires, with 1 of 2 ops written" in result.detail
    assert not any(w.startswith("add ipv6/address") for w in device.writes)
    assert fingerprint(device.state, CORE_MENUS) == before


async def test_no_op_is_written_once_the_rollback_has_fired() -> None:
    # The rollback fires while the first op is written (a clock step, say). An op written after it would stay, with
    # nothing armed to take it away.
    device, run = setup()
    before = fingerprint(device.state, CORE_MENUS)
    original = device.set

    async def fires_meanwhile(path: str, key: dict, fields: dict) -> None:
        await original(path, key, fields)
        device.fire()

    device.set = fires_meanwhile  # type: ignore[method-assign]
    result = await run()
    assert result.status == "rolled_back", result.log
    assert "the rollback isn't pending any more, with 1 of 2 ops written" in result.detail
    assert not any(w.startswith("add ipv6/address") for w in device.writes)
    assert fingerprint(device.state, CORE_MENUS) == before and device.ran_rollback == 1


def fail_reads_after_disarm(device: FakeDevice, times: int) -> None:
    from app.drivers.routeros.client import RouterOSError

    original = device.read
    left = times

    async def read(menus: object) -> object:
        nonlocal left
        disarmed = any(w.startswith("remove system/scheduler") for w in device.writes)
        if disarmed and left:
            left -= 1
            raise RouterOSError("didn't answer (ReadTimeout)")
        return await original(menus)  # type: ignore[arg-type]

    device.read = read  # type: ignore[assignment,method-assign]


async def test_a_read_that_fails_once_after_disarming_is_tried_again() -> None:
    device, run = setup()
    fail_reads_after_disarm(device, 1)
    result = await run()
    assert result.status == "kept", result.log
    assert in_sync(device) and device.ran_rollback == 0


async def test_a_device_unreadable_after_disarming_is_never_rolled_back() -> None:
    device, run = setup()
    fail_reads_after_disarm(device, 99)
    result = await run()
    assert result.status == "rollback_failed", result.log
    assert "rollback disarmed, but the device couldn't be read afterwards" in result.detail
    assert "Nothing is armed and nothing was rolled back" in result.detail
    # The healthy change stays, and nobody waited for a timer that's gone.
    assert device.ran_rollback == 0 and in_sync(device) and armed(device) == []
    assert device.timer.t < run.rollback_after.total_seconds()


async def test_a_row_is_written_by_the_key_the_device_spells() -> None:
    # The device spells an address its own way. The plan matches the row all the same, and the write must find it:
    # a write names its row by exact match.
    live = device_view(DESIRED)
    gateway = next(r for r in live["ipv6/address"] if r["interface"] == "vrrp200-v6")
    spelled = ip_interface(gateway["address"]).exploded.upper()
    assert spelled != gateway["address"]
    gateway["address"], gateway["disabled"] = spelled, "true"
    device, run = setup(live)
    assert [(op.action, op.key) for op in run.ops] == [("set", {"address": spelled, "interface": "vrrp200-v6"})]
    result = await run()
    assert result.status == "kept", result.log
    assert in_sync(device)


async def test_a_device_back_after_t_plus_n_whose_rollback_hasnt_fired_says_so() -> None:
    from app.drivers.routeros.client import RouterOSError

    device, run = setup()
    reachable = True
    original_execute, original_rows = device.execute, device.rows

    async def execute(script: str) -> str:
        if not reachable:
            raise RouterOSError("didn't answer (ConnectTimeout)")
        return await original_execute(script)

    async def rows(path: str, key: dict | None = None, fields: tuple[str, ...] = ()) -> list:
        if not reachable and device.timer.t < 300:
            raise RouterOSError("didn't answer (ConnectTimeout)")
        return await original_rows(path, key, fields)

    async def cut_and_never_fire(seconds: float) -> None:
        nonlocal reachable
        reachable = False
        device.timer.t += seconds  # no tick: the device's own timer doesn't fire

    device.execute = execute  # type: ignore[method-assign]
    device.rows = rows  # type: ignore[method-assign]
    run.clock.sleep = cut_and_never_fire
    result = await run()
    assert result.status == "rollback_failed", result.log
    assert "It answers again after T+N (12:05:00 device time), but its own rollback hasn't fired" in result.detail
    assert "couldn't be reached to roll back, or to check" not in result.detail


async def test_a_failure_before_the_timer_is_armed_names_no_time_and_waits_for_none() -> None:
    from app.drivers.routeros.client import RouterOSError

    device, run = setup()

    async def add(path: str, fields: dict) -> dict:
        raise RuntimeError("the session broke")

    async def rows(path: str, key: dict | None = None, fields: tuple[str, ...] = ()) -> list:
        if path == "system/script":
            raise RouterOSError("didn't answer (ConnectTimeout)")
        return await original_rows(path, key, fields)

    original_rows = device.rows
    device.add = add  # type: ignore[method-assign]
    device.rows = rows  # type: ignore[method-assign]
    result = await run()
    assert result.status == "rollback_failed", result.log
    assert "No rollback timer was armed yet" in result.detail and "00:00:00" not in result.detail
    assert device.timer.t == 0


def test_no_control_character_reaches_a_script_raw() -> None:
    assert quote('a\tb\rc\nd\x01\x7f "$\\') == '"a\\tb\\rc\\nd\\01\\7F \\"\\$\\\\"'
    # A comment read back from a device goes into the rollback script: a line break in it must not end the command.
    op = Op(
        action="set",
        path="interface/vlan",
        key={"name": "vlan200"},
        fields={"comment": "x\r\n/system reset-configuration"},
    )
    assert command(op) == '/interface vlan set [find name="vlan200"] comment="x\\r\\n/system reset-configuration"'
    # The script people read is quoted by the same function, bare where that's safe.
    rsc = to_rsc([item("interface/vlan", ("name", "vlan200"), ("interface", "a\tb"), text="x")])
    assert rsc == '/interface vlan\nadd name=vlan200 interface="a\\tb" comment="x [sharpwire]"\n'


async def test_a_removed_rows_password_isnt_kept_in_the_runs_record() -> None:
    # A gateway of sharpwire's that NetBox no longer has, with a VRRP password set by hand.
    live = device_view(DESIRED)
    live["interface/vrrp"].append(
        {
            ".id": "*V9",
            "name": "vrrp300-v4",
            "interface": "vlan200",
            "vrid": "9",
            "comment": "sharpwire",
            "authentication": "simple",
            "password": "hunter2",
            "on-master": "",
        }
    )
    device, run = setup(live)

    result = await run()

    assert result.status == "kept", result.log
    (removed,) = result.removed_rows["interface/vrrp"]
    # What a person needs to put the row back is there, with a note that it had a password: not the password.
    assert removed["name"] == "vrrp300-v4" and removed["authentication"] == "simple" and removed["on-master"] == ""
    assert removed["password"] == "(not stored)"
    assert "hunter2" not in str(result.removed_rows)


def test_core_health_pings_every_gateway_on_the_mgmt_vlan() -> None:
    from tests.drivers.test_routeros_diff import with_ipv4_mgmt_gateway

    network = with_ipv4_mgmt_gateway()
    spec = core_health(network, network.cores[0])
    assert spec.pings[-2:] == ("2001:db8:100::1", "10.0.10.1")

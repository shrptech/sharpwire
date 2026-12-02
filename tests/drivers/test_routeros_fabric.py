"""The checks across targets on live state (docs/03-pipeline-and-validation.md#against-live-state)."""

from typing import Any

from app.drivers.routeros.fabric import live_problems, vlan_ids
from app.drivers.routeros.plan import plan_core
from app.drivers.routeros.render import render_core, render_leaf
from tests.drivers.routeros_device import device_view, row
from tests.fixtures.example_network import example_network

NETWORK = example_network()


def fabric() -> dict[str, Any]:
    """Every device in sync, core-a master of every gateway, and both cores' BGP connections pinned."""
    live: dict[str, Any] = {c.name: device_view(render_core(NETWORK, c)) for c in NETWORK.cores}
    live |= {leaf.name: device_view(render_leaf(NETWORK, leaf)) for leaf in NETWORK.leafs}
    for core in NETWORK.cores:
        for r in live[core.name]["interface/vrrp"]:
            r["master" if core.name == "core-a" else "backup"] = "true"
        live[core.name]["routing/bgp/connection"] = [
            {".id": "*1", "name": "core-b-direct", "local.address": "2001:db8:10:1::"},
            {".id": "*2", "name": "isp1-ipv6", "local.address": "2001:db8:5::2"},
        ]
    return live


def test_a_healthy_fabric_passes_every_check() -> None:
    assert live_problems(NETWORK, fabric()) == {
        "vrrp-master": [],
        "leaf-vlans": [],
        "mlag": [],
        "bgp-local-address": [],
    }


def test_two_masters_and_no_master_are_both_problems() -> None:
    live = fabric()
    row(live["core-b"], "interface/vrrp", name="vrrp10-v6")["master"] = "true"
    row(live["core-a"], "interface/vrrp", name="vrrp200-v6")["master"] = "false"
    assert live_problems(NETWORK, live)["vrrp-master"] == [
        "Gateway vrrp10-v6 has 2 masters (core-a, core-b): the cores can't hear each other.",
        "Gateway vrrp200-v6 has no master: nothing answers for its address.",
    ]


def test_a_hand_made_vlan_on_a_core_the_leafs_dont_carry_is_a_problem() -> None:
    live = fabric()
    live["core-b"]["interface/vlan"].append({".id": "*90", "name": "vlan300", "interface": "bridge1", "vlan-id": "300"})
    assert live_problems(NETWORK, live)["leaf-vlans"] == [
        "leaf-a doesn't carry VLAN 300 of core-b on bonding1, bonding12: VMs there have no gateway through that core.",
        "leaf-b doesn't carry VLAN 300 of core-b on bonding1, bonding12: VMs there have no gateway through that core.",
    ]


def test_a_peer_link_missing_from_the_public_range_is_a_problem() -> None:
    live = fabric()
    vlan = row(live["leaf-b"], "interface/bridge/vlan", vlan_ids="200-299")
    vlan["tagged"] = vlan["tagged"].replace("bonding1,", "")
    found = live_problems(NETWORK, live)["leaf-vlans"]
    assert found == [
        f"leaf-b doesn't carry VLAN 200 of {core} on bonding1: VMs there have no gateway through that core."
        for core in ("core-a", "core-b")
    ]


def test_a_disabled_row_doesnt_carry_anything() -> None:
    live = fabric()
    row(live["leaf-a"], "interface/bridge/vlan", vlan_ids="4000")["disabled"] = "true"
    assert len(live_problems(NETWORK, live)["leaf-vlans"] or []) == 2


def test_the_leafs_must_agree_on_mlag() -> None:
    live = fabric()
    row(live["leaf-b"], "interface/bonding", name="bonding102")["mlag-id"] = "112"
    row(live["leaf-a"], "interface/bridge", name="bridge1")["mlag-peer-port"] = "none"
    assert live_problems(NETWORK, live)["mlag"] == [
        "leaf-a's bridge bridge1 has no MLAG peer port.",
        "Only leaf-a has MLAG bond bonding102 with mlag-id 102: the pair doesn't form that LAG.",
        "Only leaf-b has MLAG bond bonding102 with mlag-id 112: the pair doesn't form that LAG.",
    ]


def test_a_bond_showing_no_mlag_id_as_none_isnt_an_mlag_bond() -> None:
    # The diff and this check read an unset mlag-id the same way (fields.at_default).
    live = fabric()
    row(live["leaf-a"], "interface/bonding", name="bonding1")["mlag-id"] = "none"
    row(live["leaf-b"], "interface/bonding", name="bonding1")["mlag-id"] = ""
    assert live_problems(NETWORK, live)["mlag"] == []


def test_an_unpinned_bgp_connection_is_a_problem() -> None:
    live = fabric()
    live["core-b"]["routing/bgp/connection"].append({".id": "*3", "name": "isp1-ipv4"})
    assert live_problems(NETWORK, live)["bgp-local-address"] == [
        "core-b has BGP connections without local.address (isp1-ipv4): adding an address can move them and drop "
        "them. Pin them by hand."
    ]


def test_a_check_missing_a_target_is_skipped() -> None:
    live = fabric()
    del live["core-b"]
    del live["leaf-a"]["interface/bonding"]
    found = live_problems(NETWORK, live)
    assert found["vrrp-master"] is None and found["leaf-vlans"] is None and found["bgp-local-address"] is None
    del live["leaf-b"]
    assert live_problems(NETWORK, live)["mlag"] is None


def test_an_address_added_with_an_unpinned_connection_is_guarded() -> None:
    live = fabric()["core-a"]
    live["routing/bgp/connection"].append({".id": "*3", "name": "isp1-ipv4"})
    live["ipv6/address"] = [r for r in live["ipv6/address"] if r["interface"] != "vrrp200-v6"]
    draft = plan_core(NETWORK, NETWORK.cores[0], live)
    assert draft.guard_violations == (
        "core-a: the plan adds an address while BGP connections isp1-ipv4 have no local.address, so they could move "
        "to it and drop. Pin them by hand first.",
    )
    # Without an address to add, an unpinned connection doesn't stop a plan.
    other = fabric()["core-a"]
    other["routing/bgp/connection"].append({".id": "*3", "name": "isp1-ipv4"})
    row(other, "interface/vrrp", name="vrrp200-v4")["priority"] = "150"
    assert plan_core(NETWORK, NETWORK.cores[0], other).guard_violations == ()


def test_vlan_ids_as_routeros_writes_them() -> None:
    assert vlan_ids("10") == {10}
    assert vlan_ids("10,20") == {10, 20}
    assert vlan_ids("200-202") == {200, 201, 202}
    assert vlan_ids("") == set() and vlan_ids(None) == set()


def test_changing_a_gateway_this_core_is_master_of_advises_the_other_core_first() -> None:
    live = fabric()["core-a"]
    row(live, "interface/vrrp", name="vrrp200-v4")["priority"] = "150"
    draft = plan_core(NETWORK, NETWORK.cores[0], live)
    assert [w.message for w in draft.warnings if w.code == "core_order"] == [
        "core-a: apply core-b's plan first (core-a is master of vrrp200-v4 now), then this one."
    ]
    # The backup changing the same gateway goes first: no warning.
    other = fabric()["core-b"]
    row(other, "interface/vrrp", name="vrrp200-v4")["priority"] = "150"
    assert not [w for w in plan_core(NETWORK, NETWORK.cores[1], other).warnings if w.code == "core_order"]


def test_a_new_gateway_goes_to_the_higher_priority_core_first() -> None:
    live = fabric()["core-b"]
    live["interface/vrrp"] = [r for r in live["interface/vrrp"] if r["name"] != "vrrp200-v6"]
    live["ipv6/address"] = [r for r in live["ipv6/address"] if r["interface"] != "vrrp200-v6"]
    draft = plan_core(NETWORK, NETWORK.cores[1], live)
    assert [w.message for w in draft.warnings if w.code == "core_order"] == [
        "core-b: make sure core-a has vrrp200-v6 first: it has the higher priority."
    ]


def test_a_disabled_bgp_connection_neither_alerts_nor_guards() -> None:
    live = fabric()
    live["core-b"]["routing/bgp/connection"].append({".id": "*3", "name": "old", "disabled": "true"})
    assert live_problems(NETWORK, live)["bgp-local-address"] == []


def test_a_transit_vlan_off_the_bridge_isnt_the_leafs_to_carry() -> None:
    live = fabric()
    live["core-a"]["interface/vlan"].append(
        {".id": "*91", "name": "transit", "interface": "sfp-sfpplus3", "vlan-id": "3000"}
    )
    assert live_problems(NETWORK, live)["leaf-vlans"] == []


def test_a_gateway_vlans_address_change_on_the_master_advises_the_backup_first() -> None:
    live = fabric()["core-a"]
    row(live, "ip/address", interface="vlan200")["address"] = "169.254.100.9/32"
    draft = plan_core(NETWORK, NETWORK.cores[0], live)
    message = next(w.message for w in draft.warnings if w.code == "core_order")
    assert "core-a is master of vrrp200-v4 now" in message and "vrrp200-v6" in message

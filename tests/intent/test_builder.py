"""The intent builder, from a real NetBox 4.7.5 GraphQL snapshot (tests/fixtures/netbox/example_network.json)."""

import copy
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from app.drivers.routeros.render import render_core, render_leaf
from app.drivers.routeros.resources import to_rsc
from app.intent.builder import BuildError, _vid_range, build_network, natural_key
from tests.fixtures.example_network import example_network
from tests.fixtures.netbox import load

GOLDEN = Path(__file__).parent.parent / "golden" / "routeros"

Snapshot = dict[str, Any]


def snapshot() -> Snapshot:
    return copy.deepcopy(load("example_network"))


def device(s: Snapshot, name: str) -> dict[str, Any]:
    return next(d for d in s["device_list"] if d["name"] == name)


def interface(s: Snapshot, device_name: str, name: str) -> dict[str, Any]:
    return next(i for i in device(s, device_name)["interfaces"] if i["name"] == name)


def fhrp(s: Snapshot, name: str) -> dict[str, Any]:
    return next(g for g in s["fhrp_group_list"] if g["name"] == name)


def problems(s: Snapshot) -> list[str]:
    with pytest.raises(BuildError) as exc:
        build_network(s)
    return exc.value.problems


def test_builds_the_example_network() -> None:
    assert build_network(snapshot()) == example_network()


@pytest.mark.parametrize("name", ["core-a", "core-b", "leaf-a"])
def test_netbox_renders_the_golden_config(name: str) -> None:
    network = build_network(snapshot())
    if name.startswith("core"):
        rendered = to_rsc(render_core(network, network.core_by_name[name]))
    else:
        rendered = to_rsc(render_leaf(network, next(lf for lf in network.leafs if lf.name == name)))
    assert rendered == (GOLDEN / f"{name}.rsc").read_text()


def test_input_order_does_not_matter() -> None:
    s = snapshot()
    s["device_list"].reverse()
    for d in s["device_list"]:
        d["interfaces"].reverse()
        for i in d["interfaces"]:
            i["ip_addresses"].reverse()
            i["tagged_vlans"].reverse()
    for key in (
        "vlan_list",
        "vlan_group_list",
        "vlan_prefixes",
        "role_prefixes",
        "fhrp_group_list",
        "fhrp_assignments",
    ):
        s[key].reverse()
    assert build_network(s) == example_network()


def test_natural_key() -> None:
    names = ["sfp-sfpplus13", "sfp-sfpplus2", "sfp-sfpplus1"]
    assert sorted(names, key=natural_key) == ["sfp-sfpplus1", "sfp-sfpplus2", "sfp-sfpplus13"]


@pytest.mark.parametrize(
    ("raw", "expected"), [("[200, 300)", (200, 299)), ("[200,299]", (200, 299)), ([200, 299], (200, 299))]
)
def test_vid_ranges_as_netbox_returns_them(raw: Any, expected: tuple[int, int]) -> None:
    assert _vid_range(raw) == expected


# --- What to fix in NetBox -----------------------------------------------------------------------------------------


def _remove_interface(device_name: str, name: str) -> Callable[[Snapshot], None]:
    def mutate(s: Snapshot) -> None:
        d = device(s, device_name)
        d["interfaces"] = [i for i in d["interfaces"] if i["name"] != name]

    return mutate


def _drop(key: str, keep: Callable[[Any], bool]) -> Callable[[Snapshot], None]:
    def mutate(s: Snapshot) -> None:
        s[key] = [x for x in s[key] if keep(x)]

    return mutate


def _set(device_name: str, iface: str, key: str, value: Any) -> Callable[[Snapshot], None]:
    def mutate(s: Snapshot) -> None:
        interface(s, device_name, iface)[key] = value

    return mutate


def _set_platform(device_name: str, slug: str) -> Callable[[Snapshot], None]:
    def mutate(s: Snapshot) -> None:
        device(s, device_name)["platform"] = {"slug": slug}

    return mutate


def _set_fhrp(name: str, key: str, value: Any) -> Callable[[Snapshot], None]:
    def mutate(s: Snapshot) -> None:
        fhrp(s, name)[key] = value

    return mutate


def _no_l2mtu(s: Snapshot) -> None:
    interface(s, "leaf-a", "sfp-sfpplus1")["custom_fields"]["l2mtu"] = None


def _other_primary(s: Snapshot) -> None:
    device(s, "core-b")["primary_ip6"] = {"address": "2001:db8:ff::99/128"}


MGMT_V6 = "vlan10-lab-infra-mgmt-v6"


@pytest.mark.parametrize(
    ("mutate", "expected"),
    [
        (_drop("vlan_list", lambda v: v["role"]["slug"] != "mgmt"), "Expected one VLAN with role mgmt, found none."),
        (
            _drop("vlan_list", lambda v: v["role"]["slug"] != "core-link"),
            "Expected one VLAN with role core-link, found none.",
        ),
        (_drop("vlan_group_list", lambda g: False), "Expected one VLAN group tagged sharpwire-managed, found none."),
        (
            _drop("role_prefixes", lambda p: p["role"]["slug"] != "loopback"),
            "Expected one prefix with role loopback, found none.",
        ),
        (
            _drop("role_prefixes", lambda p: p["role"]["slug"] != "public"),
            "No prefix has role public. Add the public ranges.",
        ),
        (
            _drop("vlan_prefixes", lambda p: p["prefix"] != "2001:db8:100::/64"),
            "The mgmt VLAN 10 needs one IPv6 prefix, and no IPv4 one: mgmt is IPv6-only.",
        ),
        (
            _drop("vlan_prefixes", lambda p: p["prefix"] != "2001:db8:10::/64"),
            "The core link VLAN 4000 needs an IPv6 prefix.",
        ),
        (_no_l2mtu, "leaf-a: set the MTU and the l2mtu custom field"),
        (_remove_interface("leaf-b", "bridge1"), "leaf-b: a leaf needs exactly one bridge interface, found none."),
        (_remove_interface("core-b", "bonding1"), "core-b: a core needs exactly one LAG to the leafs, found none."),
        (_remove_interface("core-b", "bridge1"), "core-b: a core needs exactly one bridge interface, found none."),
        (_set("core-a", "bonding1", "bridge", None), "core-a: set the bridge of LAG bonding1 to bridge1."),
        (
            _remove_interface("core-a", "lo"),
            "core-a: a core needs exactly one active IPv6 address with role loopback, found none.",
        ),
        (_other_primary, "core-b: make its loopback 2001:db8:ff::2/128 the device's primary IPv6."),
        (
            _set("core-a", "sfp-sfpplus4", "connected_endpoints", []),
            "core-a: a core needs exactly one port cabled to the other core, found none.",
        ),
        (_set_platform("core-a", "proxmox"), "core-a has role core, so its platform must be routeros."),
        (_set_fhrp(MGMT_V6, "protocol", "vrrp2"), f"FHRP group {MGMT_V6} must use protocol VRRPv3."),
        (_set_fhrp(MGMT_V6, "ip_addresses", []), f"Expected one active IP address on FHRP group {MGMT_V6}"),
    ],
)
def test_says_what_to_fix_in_netbox(mutate: Callable[[Snapshot], None], expected: str) -> None:
    s = snapshot()
    mutate(s)
    assert any(p.startswith(expected) for p in problems(s)), problems(s)


def test_an_unassigned_fhrp_group_is_reported() -> None:
    s = snapshot()
    group_id = fhrp(s, MGMT_V6)["id"]
    s["fhrp_assignments"] = [a for a in s["fhrp_assignments"] if a["group"]["id"] != group_id]
    assert f"FHRP group {MGMT_V6} isn't assigned to any interface. Assign it to both cores." in problems(s)


def test_an_fhrp_group_across_two_vlans_is_reported() -> None:
    s = snapshot()
    group_id = fhrp(s, MGMT_V6)["id"]
    assignment = next(a for a in s["fhrp_assignments"] if a["group"]["id"] == group_id)
    assignment["interface"]["untagged_vlan"] = interface(s, "core-a", "vlan200")["untagged_vlan"]
    assert f"FHRP group {MGMT_V6} is assigned to interfaces on different VLANs." in problems(s)


def test_an_fhrp_group_on_another_interface_is_reported() -> None:
    s = snapshot()
    group_id = fhrp(s, MGMT_V6)["id"]
    next(a for a in s["fhrp_assignments"] if a["group"]["id"] == group_id)["interface"] = {}
    assert f"FHRP group {MGMT_V6} must be assigned to the cores' VLAN interfaces only." in problems(s)


def test_a_vlan_group_needs_one_range() -> None:
    s = snapshot()
    s["vlan_group_list"][0]["vid_ranges"] = ["[200, 250)", "[260, 300)"]
    assert "VLAN group lab-public needs exactly one VID range, it has 2." in problems(s)


def test_a_public_vlan_outside_the_group_is_reported() -> None:
    s = snapshot()
    next(v for v in s["vlan_list"] if v["vid"] == 200)["group"] = None
    assert "Public VLAN 200 isn't in the public VLAN group. Move it there." in problems(s)


def test_an_ipv4_prefix_on_mgmt_is_reported() -> None:
    s = snapshot()
    mgmt = next(p for p in s["vlan_prefixes"] if p["prefix"] == "2001:db8:100::/64")
    s["vlan_prefixes"].append({"prefix": "192.0.2.0/24", "vlan": mgmt["vlan"]})
    assert "The mgmt VLAN 10 needs one IPv6 prefix, and no IPv4 one: mgmt is IPv6-only." in problems(s)


def test_two_prefixes_of_a_family_on_a_vlan_are_reported() -> None:
    s = snapshot()
    pub = next(p for p in s["vlan_prefixes"] if p["prefix"] == "198.51.100.0/26")
    s["vlan_prefixes"].append({"prefix": "198.51.100.64/26", "vlan": pub["vlan"]})
    assert "VLAN 200 has 2 active IPv4 prefixes. Keep one." in problems(s)


def test_reports_every_problem_at_once() -> None:
    s = snapshot()
    _no_l2mtu(s)
    _other_primary(s)
    _set_fhrp(MGMT_V6, "protocol", "vrrp2")(s)
    assert len(problems(s)) == 3


def test_cross_target_rules_still_apply() -> None:
    # NetBox is complete, but a core has an address of its own on mgmt.
    s = snapshot()
    add_address(s, "core-a", "vlan10", "2001:db8:100::2/64")
    assert any("vlan10 has an address of its own on VLAN 10" in p for p in problems(s))


def test_a_core_vlan_interface_off_the_bridge_is_reported() -> None:
    s = snapshot()
    interface(s, "core-a", "vlan200")["parent"] = None
    assert "core-a: set the parent of vlan200 to the bridge bridge1." in problems(s)


def test_a_leaf_without_a_peer_link_is_rejected() -> None:
    s = snapshot()
    for name in ("sfp-sfpplus15", "sfp-sfpplus16"):
        interface(s, "leaf-a", name)["connected_endpoints"] = []
    assert "leaf-a: a leaf needs exactly one LAG cabled to the other leaf, found none." in problems(s)


def add_address(s: Snapshot, device_name: str, iface: str, address: str, status: str = "active") -> None:
    interface(s, device_name, iface)["ip_addresses"].append({"address": address, "status": status, "role": None})


def test_only_active_addresses_count() -> None:
    s = snapshot()
    add_address(s, "leaf-a", "vlan10", "2001:db8:100::99/64", status="deprecated")
    add_address(s, "core-a", "vlan4000", "2001:db8:10::99/127", status="reserved")
    assert build_network(s) == example_network()


def test_a_second_active_address_is_reported_not_picked() -> None:
    s = snapshot()
    add_address(s, "core-a", "vlan4000", "2001:db8:10::99/127")
    assert "core-a: vlan4000 has 2 active IPv6 addresses. Keep one active." in problems(s)


def test_an_interface_on_a_vlan_outside_the_fabric_is_reported() -> None:
    # Another site's VLAN 200, not tagged sharpwire-managed: same VID, different VLAN.
    s = snapshot()
    interface(s, "core-a", "vlan200")["untagged_vlan"] = {"id": "999", "vid": 200}
    interface(s, "leaf-a", "bonding101")["tagged_vlans"].append({"id": "999", "vid": 200})
    found = problems(s)
    assert "core-a: vlan200 uses VLAN 200, which isn't a fabric VLAN tagged sharpwire-managed." in found
    assert "leaf-a: bonding101 uses VLAN 200, which isn't a fabric VLAN tagged sharpwire-managed." in found


def test_two_fabric_vlans_with_one_vid_are_reported() -> None:
    s = snapshot()
    s["vlan_list"].append({"id": "999", "vid": 4000, "name": "other", "role": {"slug": "public"}, "group": None})
    assert "2 fabric VLANs have ID 4000. Tag only one of them sharpwire-managed." in problems(s)


def test_a_prefix_whose_vlan_is_hidden_is_reported() -> None:
    s = snapshot()
    s["vlan_prefixes"][0]["vlan"] = None
    assert any("VLAN isn't visible. Let the NetBox token view VLANs." in p for p in problems(s))


def test_overlapping_public_ranges_are_reported() -> None:
    s = snapshot()
    s["role_prefixes"].append({"prefix": "198.51.100.0/25", "role": {"slug": "public"}})
    assert "Public prefix 198.51.100.0/25 is inside public prefix 198.51.100.0/24. Keep only one." in problems(s)


def test_an_unnamed_device_is_reported() -> None:
    s = snapshot()
    device(s, "leaf-b")["name"] = None
    assert "A device with role leaf has no name. Name it." in problems(s)


def test_a_core_missing_an_interface_is_reported() -> None:
    s = snapshot()
    _remove_interface("core-a", "vlan10")(s)
    assert "Core core-a has no interface on VLAN 10 (lab-infra-mgmt)." in problems(s)


def test_a_leaf_mgmt_off_the_mgmt_vlan_is_reported() -> None:
    s = snapshot()
    interface(s, "leaf-a", "vlan10")["untagged_vlan"] = interface(s, "core-a", "vlan4000")["untagged_vlan"]
    assert "Leaf leaf-a's vlan10 must be on mgmt VLAN 10." in problems(s)


# --- Ports and bonds -----------------------------------------------------------------------------------------------


def _sfp1(s: Snapshot) -> dict[str, Any]:
    return interface(s, "leaf-a", "sfp-sfpplus1")


def _leaf_a_port(s: Snapshot) -> tuple[str, str, str]:
    port = next(p for b in build_network(s).leafs[0].bonds for p in b.members if p.name == "sfp-sfpplus1")
    return port.far_device, port.far_port, port.description


def test_a_port_reads_its_far_end_and_description() -> None:
    s = snapshot()
    _sfp1(s)["description"] = "  spare "
    assert _leaf_a_port(s) == ("pve1", "nic0", "  spare ")


def test_a_port_with_two_far_ends_has_none() -> None:
    s = snapshot()
    _sfp1(s)["connected_endpoints"] = [
        {"name": "nic0", "device": {"name": "pve1"}},
        {"name": "nic1", "device": {"name": "pve1"}},
    ]
    assert _leaf_a_port(s) == ("", "", "")


@pytest.mark.parametrize("ends", [[{}], [None]], ids=["not-an-interface", "null"])
def test_a_bond_member_cabled_to_no_interface_is_reported(ends: list[Any]) -> None:
    s = snapshot()
    _sfp1(s)["connected_endpoints"] = ends
    assert "leaf-a: LAG bonding101's members must connect to one device; they reach no device." in problems(s)


def test_a_lag_must_be_tagged() -> None:
    s = snapshot()
    interface(s, "leaf-a", "bonding101")["mode"] = "access"
    assert "leaf-a: set the 802.1Q mode of LAG bonding101 to tagged." in problems(s)


def test_a_lag_without_mtu_is_reported_once() -> None:
    s = snapshot()
    interface(s, "core-a", "bonding1")["mtu"] = None
    assert [p for p in problems(s) if p.startswith("core-a")] == ["core-a: set the MTU of LAG bonding1."]


def test_every_cross_target_problem_is_its_own_sentence() -> None:
    s = snapshot()
    add_address(s, "core-a", "vlan10", "2001:db8:100::2/64")
    _remove_interface("core-b", "vlan200")(s)
    found = problems(s)
    assert len(found) >= 2
    assert all("\n" not in p for p in found)


def test_reads_sharpwire_managed() -> None:
    s = snapshot()
    device(s, "pve3")["custom_fields"]["sharpwire_managed"] = None
    network = build_network(s)
    assert [n.managed for n in network.nodes] == [True, True, False]


def test_descriptions_reach_the_intent() -> None:
    s = snapshot()
    interface(s, "core-a", "vlan4000")["description"] = "s1-infra-link-core1-core2"
    interface(s, "core-a", "bonding1")["description"] = "s1-leaf1-leaf2"
    core = build_network(s).core_by_name["core-a"]
    link = core.vlan_interface(4000)
    assert link is not None and link.description == "s1-infra-link-core1-core2"
    assert core.lag.description == "s1-leaf1-leaf2"


def test_a_loopback_off_lo_is_reported() -> None:
    s = snapshot()
    interface(s, "core-a", "lo")["name"] = "loopback0"
    assert "core-a: move its loopback 2001:db8:ff::1/128 to the interface lo." in problems(s)


def test_a_lag_with_an_untagged_vlan_is_reported() -> None:
    s = snapshot()
    interface(s, "leaf-a", "bonding101")["untagged_vlan"] = interface(s, "core-a", "vlan200")["untagged_vlan"]
    assert any("remove the untagged VLAN from LAG bonding101" in p for p in problems(s))


def test_a_node_that_isnt_active_is_still_a_far_end() -> None:
    s = snapshot()
    device(s, "pve3")["status"] = "offline"
    network = build_network(s)
    assert [n.name for n in network.nodes] == ["pve1", "pve2", "pve3"]


def test_a_core_that_isnt_active_isnt_planned() -> None:
    s = snapshot()
    device(s, "core-b")["status"] = "planned"
    # core-b drops out, so core-a's direct cable leads to no core sharpwire plans.
    assert "core-a: a core needs exactly one port cabled to the other core, found none." in problems(s)


def test_a_port_disabled_in_netbox_is_disabled_on_the_device() -> None:
    s = snapshot()
    _sfp1(s)["enabled"] = False
    network = build_network(s)
    rendered = to_rsc(render_leaf(network, network.leafs[0]))
    assert "set [find name=sfp-sfpplus1] l2mtu=9500 mtu=9216 comment=pve1-nic0 disabled=yes" in rendered


# --- NetBox data in the wrong shape --------------------------------------------------------------------------------


def _assignment(s: Snapshot, group: str, device_name: str) -> dict[str, Any]:
    group_id = fhrp(s, group)["id"]
    return next(
        a
        for a in s["fhrp_assignments"]
        if a["group"]["id"] == group_id and a["interface"]["device"]["name"] == device_name
    )


def _unnamed_far_end(s: Snapshot) -> None:
    _sfp1(s)["connected_endpoints"] = [{"name": "nic0", "device": {"name": None}}]


def _no_priority(s: Snapshot) -> None:
    _assignment(s, MGMT_V6, "core-a")["priority"] = None


def _unnamed_assignee(s: Snapshot) -> None:
    _assignment(s, MGMT_V6, "core-a")["interface"]["device"]["name"] = None


def _custom_field(device_name: str, iface: str, key: str, value: Any) -> Callable[[Snapshot], None]:
    def mutate(s: Snapshot) -> None:
        interface(s, device_name, iface)["custom_fields"][key] = value

    return mutate


def _ipv4_loopback(s: Snapshot) -> None:
    interface(s, "core-a", "lo")["ip_addresses"] = [{"address": "192.0.2.1/32", "status": "active", "role": "loopback"}]


def _leaf_vlan_interface_off_the_bridge(s: Snapshot) -> None:
    stray = copy.deepcopy(interface(s, "leaf-a", "vlan10"))
    stray.update(name="vlan11", parent=None, ip_addresses=[])
    device(s, "leaf-a")["interfaces"].append(stray)


def _hidden_public_addresses(s: Snapshot) -> None:
    # What a token limited by object permissions sees: some addresses, not the gateways' own.
    s["public_addresses"] = [a for a in s["public_addresses"] if a["role"] != "vrrp"]


@pytest.mark.parametrize(
    ("mutate", "expected"),
    [
        (_unnamed_far_end, "leaf-a: sfp-sfpplus1 is cabled to a device with no name. Name it."),
        (_no_priority, f"Set the priority of FHRP group {MGMT_V6}'s assignment to core-a's vlan10."),
        (_unnamed_assignee, f"FHRP group {MGMT_V6} is assigned to a device with no name. Name it."),
        (_set_fhrp(MGMT_V6, "name", None), "The FHRP group with group ID 10 has no name. Name it."),
        (_set_fhrp(MGMT_V6, "name", ""), "The FHRP group with group ID 10 has no name. Name it."),
        (
            _custom_field("leaf-a", "sfp-sfpplus1", "l2mtu", 9500.5),
            "leaf-a: the l2mtu custom field on sfp-sfpplus1 must be a whole number, not 9500.5.",
        ),
        (
            _custom_field("leaf-a", "sfp-sfpplus1", "l2mtu", "9500"),
            "leaf-a: the l2mtu custom field on sfp-sfpplus1 must be a whole number, not '9500'.",
        ),
        (
            _custom_field("leaf-a", "bonding101", "mlag_id", "eleven"),
            "leaf-a: the mlag_id custom field of LAG bonding101 must be a whole number, not 'eleven'.",
        ),
        (_ipv4_loopback, "core-a: its loopback 192.0.2.1/32 must be an IPv6 address."),
        (_leaf_vlan_interface_off_the_bridge, "leaf-a: set the parent of vlan11 to the bridge bridge1."),
        (
            _hidden_public_addresses,
            "FHRP group vlan200-lab-public-200-v4's address 198.51.100.1 isn't among the IP addresses NetBox lists "
            "in the public ranges. Let the NetBox token view every IP address.",
        ),
    ],
)
def test_data_in_the_wrong_shape_says_what_to_fix(mutate: Callable[[Snapshot], None], expected: str) -> None:
    s = snapshot()
    mutate(s)
    assert expected in problems(s), problems(s)


def _null_vlan_role(s: Snapshot) -> None:
    s["vlan_list"][0]["role"] = None


def _text_vid(s: Snapshot) -> None:
    s["vlan_list"][0]["vid"] = "two hundred"


def _no_public_addresses(s: Snapshot) -> None:
    del s["public_addresses"]


def _bad_address(s: Snapshot) -> None:
    interface(s, "core-a", "vlan4000")["ip_addresses"][0]["address"] = "not-an-address"


@pytest.mark.parametrize("mutate", [_null_vlan_role, _text_vid, _no_public_addresses, _bad_address])
def test_data_no_check_names_is_still_a_build_error(
    mutate: Callable[[Snapshot], None], caplog: pytest.LogCaptureFixture
) -> None:
    # The reconcile reports a BuildError as a NetBox problem. Anything else would be a job that just failed.
    # That goes for a snapshot without the public addresses too: taken as empty, the in-use guard would pass.
    s = snapshot()
    mutate(s)
    found = problems(s)
    assert found[-1].startswith("NetBox holds a fabric object sharpwire can't read")
    assert caplog.records[-1].exc_info is not None

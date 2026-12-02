"""The RouterOS diff and plans, against device views of the example network."""

import copy
from ipaddress import IPv4Interface, IPv6Interface, IPv6Network
from pathlib import Path

import pytest

from app.drivers.routeros import diff as routeros_diff
from app.drivers.routeros.diff import MENUS, LiveStateError, simulate, table_order
from app.drivers.routeros.fields import FIELDS, Field, normalise
from app.drivers.routeros.plan import CORE_MENUS, LEAF_MENUS, fingerprint, plan_core, plan_leaf
from app.drivers.routeros.render import render_core, render_leaf
from app.drivers.routeros.resources import Resource, comment_text, item, marked, ordered, owned
from app.intent.models import Lag, Leaf, Network, Node, VlanInterface
from app.schemas.plan import PlanDraft
from tests.drivers.routeros_device import device_view, link, row
from tests.fixtures.example_network import CORES, FABRIC, LEAFS, NODES, example_network, sfp

GOLDEN = Path(__file__).parent.parent / "golden" / "routeros" / "plans"
NETWORK = example_network()
CORE_A = NETWORK.core_by_name["core-a"]
LEAF_A = NETWORK.leafs[0]


def without_pve3() -> Network:
    leafs = tuple(
        leaf.model_copy(update={"bonds": tuple(b for b in leaf.bonds if b.name != "bonding103")}) for leaf in LEAFS
    )
    return Network(fabric=FABRIC, cores=CORES, leafs=leafs, nodes=NODES[:2])


def with_pve4() -> Network:
    def bond(nic: int) -> Lag:
        return Lag(
            name="bonding104",
            members=(sfp(4, "pve4", f"nic{nic}"),),
            mtu=9216,
            peer="pve4",
            mlag_id=104,
            tagged_vlans=(10,),
            description="pve4-bond0",
        )

    leafs = tuple(leaf.model_copy(update={"bonds": (*leaf.bonds, bond(i))}) for i, leaf in enumerate(LEAFS))
    return Network(fabric=FABRIC, cores=CORES, leafs=leafs, nodes=(*NODES, Node(name="pve4", managed=True)))


def with_vlan201() -> Network:
    """The example network plus a second public VLAN, IPv6 only, on both cores."""
    f = NETWORK.fabric
    vlan = f.vlans[1].model_copy(
        update={"vlan_id": 201, "name": "lab-public-201", "prefixes": (IPv6Network("2001:db8:70:201::/64"),)}
    )
    gateway = next(g for g in f.gateways if g.vlan_id == 200 and g.version == 6)
    gateway = gateway.model_copy(
        update={
            "name": "vlan201-lab-public-201-v6",
            "vlan_id": 201,
            "virtual": IPv6Interface("2001:db8:70:201::1/64"),
            "members": tuple(m.model_copy(update={"interface": "vlan201"}) for m in gateway.members),
        }
    )
    fabric = f.model_copy(update={"vlans": (*f.vlans, vlan), "gateways": (*f.gateways, gateway)})
    cores = tuple(
        c.model_copy(
            update={"vlan_interfaces": (*c.vlan_interfaces, VlanInterface(name="vlan201", vlan_id=201, mtu=1500))}
        )
        for c in CORES
    )
    return Network(fabric=fabric, cores=cores, leafs=LEAFS, nodes=NODES)


def with_ipv4_mgmt_gateway() -> Network:
    """The example network with a second gateway on the mgmt VLAN, for IPv4. Unvalidated: only the plan reads it."""
    f = NETWORK.fabric
    v6 = next(g for g in f.gateways if g.vlan_id == f.mgmt_vlan_id)
    v4 = v6.model_copy(
        update={"name": "vlan10-lab-infra-mgmt-v4", "vrid": 11, "virtual": IPv4Interface("10.0.10.1/24")}
    )
    return NETWORK.model_copy(update={"fabric": f.model_copy(update={"gateways": (*f.gateways, v4)})})


def leaf_live_with_spare_port() -> dict[str, list[dict[str, str]]]:
    """leaf-a as rendered, plus the unused port sfp-sfpplus4 a real CRS317 has, at its defaults."""
    live = leaf_live()
    live["interface/ethernet"].append({".id": "*E4", "name": "sfp-sfpplus4", "mtu": "1500", "l2mtu": "1584"})
    return link(live)


def core_live(network: Network = NETWORK) -> dict[str, list[dict[str, str]]]:
    return device_view(render_core(network, network.core_by_name["core-a"]))


def leaf_live(network: Network = NETWORK) -> dict[str, list[dict[str, str]]]:
    return device_view(render_leaf(network, network.leafs[0]))


def assert_converges(draft: PlanDraft, network: Network, live: dict, *, leaf: bool = False) -> None:
    """Applying the plan leaves nothing to do, and applying its inverse after it gives back the original state."""
    menus = LEAF_MENUS if leaf else CORE_MENUS
    desired = render_leaf(network, network.leafs[0]) if leaf else render_core(network, network.core_by_name["core-a"])
    assert_desired_converges(desired, live, draft.ops, draft.inverse_ops, menus)


def assert_desired_converges(
    desired: list[Resource], live: dict, ops: tuple, inverse_ops: tuple, menus: tuple[str, ...]
) -> None:
    after = simulate(live, ops, menus)
    assert routeros_diff.diff(desired, after, menus).ops == ()
    restored = simulate(after, inverse_ops, menus)
    assert fingerprint(restored, menus) == fingerprint(live, menus)


# --- In sync -------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["core-a", "core-b"])
def test_a_core_in_sync_has_an_empty_plan(name: str) -> None:
    core = NETWORK.core_by_name[name]
    draft = plan_core(NETWORK, core, device_view(render_core(NETWORK, core)))
    assert draft.empty
    assert draft.inverse_ops == ()
    assert draft.unmanaged == ()
    assert draft.warnings == () and draft.guard_violations == ()


@pytest.mark.parametrize("index", [0, 1])
def test_a_leaf_in_sync_has_an_empty_plan(index: int) -> None:
    leaf = NETWORK.leafs[index]
    assert plan_leaf(NETWORK, leaf, device_view(render_leaf(NETWORK, leaf))).empty


def test_equal_values_written_differently_are_in_sync() -> None:
    live = core_live()
    row(live, "interface/vrrp", name="vrrp10-v6").update({"interval": "1000ms", "preemption-mode": "no"})
    row(live, "ipv6/address", interface="vrrp10-v6")["address"] = "2001:0db8:100:0:0:0:0:1/64"
    row(live, "interface/bridge/vlan", vlan_ids="1-4094")["tagged"] = "bonding1,bridge1"
    assert plan_core(NETWORK, CORE_A, live).empty


def test_dynamic_rows_are_invisible() -> None:
    live = core_live()
    live["ipv6/address"].append({".id": "*99", "address": "fe80::1/64", "interface": "vlan4000", "dynamic": "true"})
    draft = plan_core(NETWORK, CORE_A, live)
    assert draft.empty and draft.unmanaged == ()


def test_the_order_comes_from_nextid_not_the_listing() -> None:
    rows = [{".id": "*3", ".nextid": "*ffffffff"}, {".id": "*1", ".nextid": "*2"}, {".id": "*2", ".nextid": "*3"}]
    assert [r[".id"] for r in table_order(rows)] == ["*1", "*2", "*3"]


# --- Drift ---------------------------------------------------------------------------------------------------------


def test_a_changed_field_is_set_back() -> None:
    live = core_live()
    row(live, "interface/vrrp", name="vrrp200-v4")["priority"] = "150"

    draft = plan_core(NETWORK, CORE_A, live)

    assert [op.describe() for op in draft.ops] == ["~ /interface/vrrp name=vrrp200-v4: priority: 150 -> 200"]
    assert [op.describe() for op in draft.inverse_ops] == ["~ /interface/vrrp name=vrrp200-v4: priority: 200 -> 150"]
    assert [w.message for w in draft.warnings] == ["core-a: a gateway can move: vrrp200-v4's priority."]
    assert_converges(draft, NETWORK, live)


def test_a_managed_field_set_by_hand_goes_back_to_its_default() -> None:
    live = leaf_live()
    row(live, "interface/bonding", name="bonding101")["disabled"] = "true"
    row(live, "interface/bridge/port", interface="bonding1")["disabled"] = "true"

    draft = plan_leaf(NETWORK, LEAF_A, live)

    assert [op.describe() for op in draft.ops] == [
        "~ /interface/bonding name=bonding101: disabled: true -> (default)",
        "~ /interface/bridge/port bridge=bridge1 interface=bonding1: disabled: true -> (default)",
    ]
    assert_converges(draft, NETWORK, live, leaf=True)


def test_a_new_node_adds_its_bond_and_bridge_port_then_tags_them() -> None:
    bigger = with_pve4()

    draft = plan_leaf(bigger, bigger.leafs[0], leaf_live_with_spare_port())

    assert (GOLDEN / "leaf-a-add-pve4.txt").read_text() == draft.diff
    # A node's bond isn't on the controller's path: adding one is a warning, not a guard.
    assert draft.guard_violations == ()
    assert [w.message for w in draft.warnings] == [
        "leaf-a: the mgmt path changes: the bonds tagged on mgmt VLAN 10.",
        "leaf-a: the MLAG config or the peer-link changes.",
    ]
    assert_converges(draft, bigger, leaf_live_with_spare_port(), leaf=True)


def test_a_removed_node_loses_its_tags_then_its_bridge_port_then_its_bond() -> None:
    smaller = without_pve3()

    draft = plan_leaf(smaller, smaller.leafs[0], leaf_live())

    assert (GOLDEN / "leaf-a-remove-pve3.txt").read_text() == draft.diff
    assert draft.guard_violations == ()
    assert [w.code for w in draft.warnings] == ["mgmt_path", "leaf_mlag"]
    assert_converges(draft, smaller, leaf_live(), leaf=True)


def test_a_new_public_vlan_adds_its_interface_then_its_gateway_then_the_address() -> None:
    bigger = with_vlan201()

    draft = plan_core(bigger, bigger.core_by_name["core-a"], core_live())

    assert (GOLDEN / "core-a-add-vlan201.txt").read_text() == draft.diff
    # core-a has the higher priority, so it's the core to go first: nothing to warn about.
    assert draft.guard_violations == () and draft.warnings == ()
    assert_converges(draft, bigger, core_live())


def test_a_removed_public_vlan_loses_its_addresses_then_its_gateways_then_its_interface() -> None:
    smaller = without_vlan200()
    smaller = smaller.model_copy(update={"fabric": smaller.fabric.model_copy(update={"public_addresses_in_use": ()})})

    draft = plan_core(smaller, smaller.core_by_name["core-a"], core_live())

    assert (GOLDEN / "core-a-remove-vlan200.txt").read_text() == draft.diff
    assert draft.guard_violations == () and draft.warnings == ()
    assert_converges(draft, smaller, core_live())


def test_a_hand_made_row_is_unmanaged_and_left_alone() -> None:
    live = core_live()
    live["interface/vlan"].append({".id": "*90", "name": "vlan99", "interface": "bridge1", "vlan-id": "99"})
    live["ip/address"].insert(0, {".id": "*91", "address": "192.0.2.1/24", "interface": "ether1"})
    link(live)

    draft = plan_core(NETWORK, CORE_A, live)

    assert draft.empty
    assert [(u.path, u.key) for u in draft.unmanaged] == [
        ("interface/vlan", {"name": "vlan99"}),
        ("ip/address", {"address": "192.0.2.1/24", "interface": "ether1"}),
    ]


def test_a_hand_bootstrapped_row_is_adopted_without_a_guard_or_warning() -> None:
    live = core_live()
    for menu in ("interface/vlan", "interface/vrrp", "ipv6/address"):
        for r in live[menu]:
            del r["comment"]

    draft = plan_core(NETWORK, CORE_A, live)

    assert {op.action for op in draft.ops} == {"set"}
    assert all(set(op.fields) == {"comment"} for op in draft.ops)
    assert draft.guard_violations == () and draft.warnings == ()
    assert_converges(draft, NETWORK, live)


def test_duplicate_rows_matching_a_rendered_key_stop_the_plan_even_unmarked() -> None:
    # RouterOS accepts some duplicates. An op names a row by key only, so it couldn't say which one it means.
    live = core_live()
    address = row(live, "ipv6/address", interface="vrrp10-v6")
    del address["comment"]
    live["ipv6/address"].append({**address, ".id": "*93"})
    with pytest.raises(LiveStateError, match="2 /ipv6/address rows"):
        plan_core(NETWORK, CORE_A, live)


def test_duplicate_hand_made_rows_are_just_unmanaged() -> None:
    live = core_live()
    stray = {"address": "192.0.2.1/24", "interface": "ether1"}
    live["ip/address"] += [{".id": "*94", **stray}, {".id": "*95", **stray}]
    draft = plan_core(NETWORK, CORE_A, live)
    assert draft.empty
    assert [u.key for u in draft.unmanaged] == [stray, stray]


def test_a_comment_merely_starting_with_sharpwire_isnt_ownership() -> None:
    live = core_live()
    live["interface/vlan"].append(
        {".id": "*96", "name": "vlan99", "interface": "bridge1", "vlan-id": "99", "comment": "sharpwire: do not touch"}
    )
    draft = plan_core(NETWORK, CORE_A, live)
    assert draft.empty and [u.key for u in draft.unmanaged] == [{"name": "vlan99"}]


def test_a_port_another_bond_holds_stops_the_plan() -> None:
    live = core_live()
    live["interface/bonding"] = [
        {".id": "*99", "name": "bond-old", "slaves": "sfp-sfpplus1,sfp-sfpplus2", "comment": "sharpwire"}
    ]
    with pytest.raises(LiveStateError) as exc:
        plan_core(NETWORK, CORE_A, live)
    assert exc.value.problems == [
        "sfp-sfpplus1, sfp-sfpplus2 are in bond bond-old on the device, but NetBox puts them in bonding1. "
        "Move by hand first."
    ]


def test_an_interface_in_another_bridge_or_a_vlan_under_another_name_stops_the_plan() -> None:
    live = leaf_live()
    row(live, "interface/bridge/port", interface="bonding101")["bridge"] = "bridge-old"
    row(live, "interface/vlan", name="vlan10")["name"] = "mgmt"
    with pytest.raises(LiveStateError) as exc:
        plan_leaf(NETWORK, LEAF_A, live)
    assert exc.value.problems == [
        "bonding101 is a port of bridge bridge-old on the device, but NetBox puts it in bridge1. Move it by hand first.",
        "VLAN 10 on bridge1 is mgmt on the device, but vlan10 in NetBox. Rename it by hand first.",
    ]


def test_a_missing_physical_port_is_a_problem_not_an_op() -> None:
    live = core_live()
    live["interface/ethernet"] = live["interface/ethernet"][:2]
    with pytest.raises(LiveStateError) as exc:
        plan_core(NETWORK, CORE_A, live)
    assert exc.value.problems == ["The device has no /interface/ethernet name=sfp-sfpplus4."]


def test_ops_create_dependencies_first_and_remove_dependents_first() -> None:
    # Everything on an empty device but its ports: every add, in menu order.
    live = {"interface/ethernet": core_live()["interface/ethernet"]}
    draft = plan_core(NETWORK, CORE_A, live)
    order = list(MENUS)
    paths = [op.path for op in draft.ops]
    assert paths == sorted(paths, key=order.index)
    assert "interface/vrrp" in paths and paths.index("interface/vrrp") < paths.index("ipv6/address")
    # And its inverse removes them all, dependents first.
    inverse_paths = [op.path for op in draft.inverse_ops]
    assert inverse_paths == sorted(inverse_paths, key=order.index, reverse=True)


# --- Ordered menus: filter rules, keyed by chain and comment -------------------------------------------------------
# No render uses them in phase 1 until BGP comes from NetBox (build step 6). The engine is tested on rules of its own.

RULE_MENUS = ("routing/filter/rule", "routing/bfd/configuration", "routing/bgp/connection")


def rules() -> list[Resource]:
    chains = {
        "pub-in": [
            ("accept-v6", "if (dst in 2001:db8:70::/48) { accept }"),
            ("accept-v4", "if (dst in 198.51.100.0/24) { accept }"),
            ("reject", "reject"),
        ],
        "ul-out": [("accept", "accept"), ("reject", "reject")],
    }
    out = [
        ordered("routing/filter/rule", chain, name, i, ("rule", rule))
        for chain, named in chains.items()
        for i, (name, rule) in enumerate(named)
    ]
    out.append(item("routing/bfd/configuration", ("interfaces", "vlan4000"), ("min-rx", "300ms"), key=("interfaces",)))
    out.append(item("routing/bgp/connection", ("name", "core-b"), ("remote.as", "64512"), ("use-bfd", "yes")))
    return out


def rules_live() -> dict[str, list[dict[str, str]]]:
    return device_view(rules())


def rules_diff(live: dict) -> routeros_diff.Diff:
    return routeros_diff.diff(rules(), live, RULE_MENUS)


def assert_rules_converge(live: dict) -> routeros_diff.Diff:
    result = rules_diff(live)
    inverse = routeros_diff.inverse(live, result.ops, RULE_MENUS)
    assert_desired_converges(rules(), live, result.ops, inverse, RULE_MENUS)
    return result


def test_routing_values_written_differently_are_in_sync() -> None:
    live = rules_live()
    row(live, "routing/bfd/configuration", interfaces="vlan4000")["min-rx"] = "0.3s"
    row(live, "routing/bgp/connection", name="core-b")["use-bfd"] = "true"
    assert rules_diff(live).ops == ()


def test_a_hand_made_routing_row_is_unmanaged() -> None:
    live = rules_live()
    live["routing/bgp/connection"].append({".id": "*90", "name": "isp1", "remote.as": "64500"})
    live["routing/filter/rule"].insert(0, {".id": "*91", "chain": "isp-in", "rule": "accept"})
    link(live)
    result = rules_diff(live)
    assert result.ops == ()
    assert [(u.path, u.key) for u in result.unmanaged] == [
        ("routing/filter/rule", {"chain": "isp-in", "comment": ""}),
        ("routing/bgp/connection", {"name": "isp1"}),
    ]


def test_duplicate_owned_rules_stop_the_plan() -> None:
    live = rules_live()
    reject = row(live, "routing/filter/rule", comment="sharpwire:ul-out:reject")
    live["routing/filter/rule"].append({**reject, ".id": "*92", "rule": "accept"})
    link(live)
    with pytest.raises(LiveStateError) as exc:
        rules_diff(live)
    assert exc.value.problems == [
        "The device has 2 /routing/filter/rule rows with chain=ul-out comment=sharpwire:ul-out:reject. "
        "Remove the extras by hand: a plan can't tell them apart."
    ]


def test_a_rule_marked_for_another_chain_isnt_owned_in_this_one() -> None:
    live = rules_live()
    live["routing/filter/rule"].append(
        {".id": "*97", "chain": "isp-in", "rule": "accept", "comment": "sharpwire:pub-in:accept-x"}
    )
    link(live)
    result = rules_diff(live)
    assert result.ops == () and [u.path for u in result.unmanaged] == ["routing/filter/rule"]


def test_a_hand_made_rule_in_a_sharpwire_chain_stops_the_plan() -> None:
    live = rules_live()
    rows = live["routing/filter/rule"]
    rows.insert(0, {".id": "*98", "chain": "pub-in", "rule": "if (dst in 203.0.113.0/24) { accept }"})
    link(live)
    with pytest.raises(LiveStateError) as exc:
        rules_diff(live)
    assert exc.value.problems == [
        "The device has a rule sharpwire didn't make in its chain pub-in ('if (dst in 203.0.113.0/24) { accept }'). "
        "Move it to another chain or remove it."
    ]


def test_an_unreadable_filter_order_stops_the_plan() -> None:
    live = rules_live()
    live["routing/filter/rule"][3][".nextid"] = "*1"  # a loop back to the first rule
    with pytest.raises(LiveStateError, match=r"couldn't be read from \.nextid"):
        rules_diff(live)


def test_an_owned_routing_row_missing_its_key_still_plans_and_inverts() -> None:
    # Routing menus leave out a field never written, keys included.
    live = rules_live()
    live["routing/bfd/configuration"].append({".id": "*9A", "comment": "sharpwire", "min-rx": "300ms"})
    result = assert_rules_converge(live)
    assert [op.describe() for op in result.ops] == ['- /routing/bfd/configuration interfaces=""']


def test_add_move_and_remove_in_one_chain_converge() -> None:
    live = rules_live()
    rows = live["routing/filter/rule"]
    pub = [r for r in rows if r["chain"] == "pub-in"]
    rest = [r for r in rows if r["chain"] != "pub-in"]
    # Drop the IPv4 accept, put reject first, and leave a stale owned rule in the chain.
    stale = {".id": "*9B", "chain": "pub-in", "rule": "accept", "comment": "sharpwire:pub-in:accept-old"}
    live["routing/filter/rule"] = [*rest, pub[2], stale, pub[0]]
    link(live)
    result = assert_rules_converge(live)
    assert {op.action for op in result.ops} == {"add", "move", "remove"}


def test_rules_out_of_order_are_moved_back() -> None:
    live = rules_live()
    rows = live["routing/filter/rule"]
    chain = [r for r in rows if r["chain"] == "pub-in"]
    others = [r for r in rows if r["chain"] != "pub-in"]
    live["routing/filter/rule"] = [*others, *reversed(chain)]
    link(live)
    result = assert_rules_converge(live)
    assert {op.action for op in result.ops} == {"move"}
    assert len(result.ops) == 2  # three rules reversed: one stays, two move


def test_the_fingerprint_counts_order_only_within_a_chain() -> None:
    live = rules_live()
    before = fingerprint(live, RULE_MENUS)
    rows = live["routing/filter/rule"]
    live["routing/filter/rule"] = [
        *(r for r in rows if r["chain"] == "ul-out"),
        *(r for r in rows if r["chain"] != "ul-out"),
    ]
    link(live)
    assert fingerprint(live, RULE_MENUS) == before

    pub_in = [r for r in live["routing/filter/rule"] if r["chain"] == "pub-in"]
    others = [r for r in live["routing/filter/rule"] if r["chain"] != "pub-in"]
    live["routing/filter/rule"] = [*others, *reversed(pub_in)]
    link(live)
    assert fingerprint(live, RULE_MENUS) != before


# --- Guards and warnings ------------------------------------------------------------------------------------------


def test_changing_the_leaf_mgmt_address_violates_the_hard_guard() -> None:
    live = leaf_live()
    row(live, "ipv6/address", interface="vlan10")["address"] = "2001:db8:100::99/64"

    draft = plan_leaf(NETWORK, LEAF_A, live)

    assert draft.guard_violations == (
        "leaf-a: the plan changes an address on the mgmt interface vlan10 (2001:db8:100::21/64), which the "
        "controller's management session depends on. Make NetBox match the device instead.",
        "leaf-a: the plan changes an address on the mgmt interface vlan10 (2001:db8:100::99/64), which the "
        "controller's management session depends on. Make NetBox match the device instead.",
    )


def test_only_advertise_changing_on_the_leaf_mgmt_address_is_a_warning() -> None:
    # NetBox can't say `advertise`, so "make NetBox match the device" couldn't be followed: the address stays put.
    live = leaf_live()
    row(live, "ipv6/address", interface="vlan10")["advertise"] = "true"

    draft = plan_leaf(NETWORK, LEAF_A, live)

    assert [op.describe() for op in draft.ops] == [
        "~ /ipv6/address address=2001:db8:100::21/64 interface=vlan10: advertise: true -> no"
    ]
    assert draft.guard_violations == ()
    assert [w.message for w in draft.warnings] == [
        "leaf-a: the mgmt path changes: an address on the mgmt interface vlan10 (2001:db8:100::21/64)."
    ]
    assert_converges(draft, NETWORK, live, leaf=True)


def test_disabling_the_leaf_mgmt_address_is_still_guarded() -> None:
    live = leaf_live()
    row(live, "ipv6/address", interface="vlan10")["disabled"] = "true"
    draft = plan_leaf(NETWORK, LEAF_A, live)
    assert [v.split(", which")[0] for v in draft.guard_violations] == [
        "leaf-a: the plan changes an address on the mgmt interface vlan10 (2001:db8:100::21/64)"
    ]


def test_a_mgmt_mtu_change_is_a_warning() -> None:
    live = core_live()
    row(live, "interface/vlan", name="vlan10")["mtu"] = "1400"

    draft = plan_core(NETWORK, CORE_A, live)

    assert draft.guard_violations == ()
    assert [w.code for w in draft.warnings] == ["mgmt_path"]
    assert draft.warnings[0].message == "core-a: the mgmt path changes: the mgmt interface vlan10's MTU."


def test_moving_the_mgmt_interface_violates_the_hard_guard() -> None:
    live = core_live()
    row(live, "interface/vlan", name="vlan10")["vlan-id"] = "11"
    assert plan_core(NETWORK, CORE_A, live).guard_violations


def test_adopting_a_bootstrap_bond_that_changes_its_mode_is_guarded() -> None:
    # The first plan on a hand-bootstrapped core: bonding1 was made active-backup on one port, without the marker.
    live = core_live()
    bond = row(live, "interface/bonding", name="bonding1")
    bond.update({"mode": "active-backup", "slaves": "sfp-sfpplus1"})
    del bond["comment"]

    draft = plan_core(NETWORK, CORE_A, live)

    assert [v.split(",")[0] for v in draft.guard_violations] == [
        "core-a: the plan changes the bond bonding1 on the mgmt path"
    ]


def test_disabling_a_mgmt_port_is_guarded_and_its_mtu_is_a_warning() -> None:
    live = core_live()
    row(live, "interface/ethernet", name="sfp-sfpplus1")["disabled"] = "true"
    row(live, "interface/ethernet", name="sfp-sfpplus2")["mtu"] = "1500"
    row(live, "interface/bonding", name="bonding1")["lacp-rate"] = "30secs"

    draft = plan_core(NETWORK, CORE_A, live)

    assert [v.split(",")[0] for v in draft.guard_violations] == [
        "core-a: the plan changes the port sfp-sfpplus1 on the mgmt path"
    ]
    assert [w.message for w in draft.warnings] == [
        "core-a: the mgmt path changes: the port sfp-sfpplus2, the bond bonding1."
    ]


def test_the_core_bridge_is_on_the_mgmt_path() -> None:
    live = core_live()
    row(live, "interface/bridge", name="bridge1")["vlan-filtering"] = "false"
    row(live, "interface/bridge/port", interface="bonding1")["frame-types"] = "admit-all"

    draft = plan_core(NETWORK, CORE_A, live)

    assert [v.split(",")[0] for v in draft.guard_violations] == [
        "core-a: the plan changes the bridge bridge1 on the mgmt path",
        "core-a: the plan changes the bridge port bonding1 on the mgmt path",
    ]


def test_a_leaf_without_vlan_filtering_or_with_its_mgmt_vlan_row_replaced_is_guarded() -> None:
    live = leaf_live()
    row(live, "interface/bridge", name="bridge1")["vlan-filtering"] = "false"
    row(live, "interface/bridge/vlan", vlan_ids="10")["vlan-ids"] = "10,999"

    draft = plan_leaf(NETWORK, LEAF_A, live)

    assert [v.split(",")[0] for v in draft.guard_violations] == [
        "leaf-a: the plan changes the bridge bridge1 on the mgmt path",
        "leaf-a: the plan changes the bridge VLAN carrying mgmt VLAN 10",
        "leaf-a: the plan changes the bridge VLAN carrying mgmt VLAN 10",
    ]


def test_a_core_bond_on_a_leaf_is_on_the_mgmt_path_and_a_node_bond_isnt() -> None:
    live = leaf_live()
    row(live, "interface/bridge/port", interface="bonding11")["frame-types"] = "admit-all"
    row(live, "interface/bridge/port", interface="bonding101")["frame-types"] = "admit-all"
    row(live, "interface/bonding", name="bonding102")["slaves"] = "sfp-sfpplus5"

    draft = plan_leaf(NETWORK, LEAF_A, live)

    assert [v.split(",")[0] for v in draft.guard_violations] == [
        "leaf-a: the plan changes the bridge port bonding11 on the mgmt path"
    ]


def test_a_core_bond_leaving_the_mgmt_vlan_is_guarded() -> None:
    live = leaf_live()
    vlan = row(live, "interface/bridge/vlan", vlan_ids="10")
    vlan["tagged"] = vlan["tagged"].replace("bonding11,", "")

    draft = plan_leaf(NETWORK, LEAF_A, live)

    assert [v.split(",")[0] for v in draft.guard_violations] == [
        "leaf-a: the plan changes the bridge VLAN carrying mgmt VLAN 10"
    ]


# --- The core's own path: loopback, core links, the mgmt gateway ----------------------------------------------------


@pytest.mark.parametrize(
    ("change", "violation"),
    [
        (
            lambda live: row(live, "ipv6/address", interface="lo").update(address="2001:db8:ff::9/128"),
            "core-a: the plan changes an address on lo (2001:db8:ff::1/128)",
        ),
        (
            lambda live: row(live, "ipv6/address", interface="sfp-sfpplus4").update(address="2001:db8:10:1::8/127"),
            "core-a: the plan changes an address on sfp-sfpplus4 (2001:db8:10:1::/127)",
        ),
        (
            lambda live: row(live, "ipv6/address", interface="vlan4000").update(disabled="true"),
            "core-a: the plan changes an address on vlan4000 (2001:db8:10::/127)",
        ),
        (
            lambda live: row(live, "interface/vlan", name="vlan4000").update({"vlan-id": "4001"}),
            "core-a: the plan changes the core link vlan4000",
        ),
        (
            lambda live: row(live, "interface/ethernet", name="sfp-sfpplus4").update(disabled="true"),
            "core-a: the plan changes the direct core link sfp-sfpplus4",
        ),
        (
            lambda live: row(live, "interface/vrrp", name="vrrp10-v6").update(vrid="11"),
            "core-a: the plan changes the mgmt gateway vrrp10-v6",
        ),
        (
            lambda live: row(live, "ipv6/address", interface="vrrp10-v6").update(address="2001:db8:100::9/64"),
            "core-a: the plan changes an address on vrrp10-v6 (2001:db8:100::1/64)",
        ),
    ],
)
def test_the_cores_own_session_path_is_guarded(change: object, violation: str) -> None:
    live = core_live()
    change(live)  # type: ignore[operator]
    draft = plan_core(NETWORK, CORE_A, live)
    assert violation in [v.split(", which")[0] for v in draft.guard_violations]


def test_every_gateway_on_the_mgmt_vlan_is_guarded_not_only_the_first() -> None:
    network = with_ipv4_mgmt_gateway()
    core = network.core_by_name["core-a"]
    live = device_view(render_core(network, core))
    assert plan_core(network, core, live).empty
    row(live, "interface/vrrp", name="vrrp10-v4")["vrid"] = "12"
    row(live, "interface/vrrp", name="vrrp10-v6")["vrid"] = "12"
    row(live, "ip/address", interface="vrrp10-v4")["disabled"] = "true"

    draft = plan_core(network, core, live)

    assert [v.split(", which")[0] for v in draft.guard_violations] == [
        "core-a: the plan changes the mgmt gateway vrrp10-v4",
        "core-a: the plan changes the mgmt gateway vrrp10-v6",
        "core-a: the plan changes an address on vrrp10-v4 (10.0.10.1/24)",
    ]


def test_the_mgmt_gateways_priority_and_the_core_links_mtu_are_warnings() -> None:
    live = core_live()
    row(live, "interface/vrrp", name="vrrp10-v6")["priority"] = "50"
    row(live, "interface/vlan", name="vlan4000")["mtu"] = "1500"
    row(live, "interface/ethernet", name="sfp-sfpplus4")["mtu"] = "1500"

    draft = plan_core(NETWORK, CORE_A, live)

    assert draft.guard_violations == ()
    assert [w.message for w in draft.warnings] == [
        "core-a: the mgmt path changes: the direct core link sfp-sfpplus4, the core link vlan4000's MTU, "
        "the mgmt gateway vrrp10-v6.",
        "core-a: a gateway can move: vrrp10-v6's priority.",
    ]


# --- In use: a public subnet with addresses in NetBox --------------------------------------------------------------


def without_vlan200() -> Network:
    f = NETWORK.fabric
    fabric = f.model_copy(
        update={
            "vlans": tuple(v for v in f.vlans if v.vlan_id != 200),
            "gateways": tuple(g for g in f.gateways if g.vlan_id != 200),
        }
    )
    cores = tuple(
        c.model_copy(update={"vlan_interfaces": tuple(v for v in c.vlan_interfaces if v.vlan_id != 200)})
        for c in NETWORK.cores
    )
    return Network(fabric=fabric, cores=cores, leafs=NETWORK.leafs, nodes=NETWORK.nodes)


def test_removing_a_public_vlan_in_use_is_guarded() -> None:
    smaller = without_vlan200()
    draft = plan_core(smaller, smaller.core_by_name["core-a"], core_live())
    assert {op.key.get("name") for op in draft.ops if op.path in ("interface/vlan", "interface/vrrp")} == {
        "vlan200",
        "vrrp200-v4",
        "vrrp200-v6",
    }
    assert draft.guard_violations == (
        "core-a: the plan removes the gateway of 198.51.100.0/26, which NetBox still has 1 addresses in "
        "(198.51.100.10 first). Remove those first, or put the subnet back in NetBox.",
    )


def test_removing_a_public_vlan_no_one_uses_is_allowed() -> None:
    smaller = without_vlan200()
    smaller = smaller.model_copy(update={"fabric": smaller.fabric.model_copy(update={"public_addresses_in_use": ()})})
    draft = plan_core(smaller, smaller.core_by_name["core-a"], core_live())
    assert draft.ops and draft.guard_violations == ()
    assert_converges(draft, smaller, core_live())


def test_moving_a_gateway_within_its_subnet_isnt_removing_it() -> None:
    live = core_live()
    row(live, "ip/address", interface="vrrp200-v4")["address"] = "198.51.100.62/26"
    draft = plan_core(NETWORK, CORE_A, live)
    assert {op.action for op in draft.ops} == {"add", "remove"}
    assert draft.guard_violations == ()


@pytest.mark.parametrize(
    ("change", "op"),
    [
        (
            lambda live: row(live, "interface/vlan", name="vlan200").update({"vlan-id": "201"}),
            "~ /interface/vlan name=vlan200: vlan-id: 201 -> 200",
        ),
        (
            lambda live: row(live, "interface/vrrp", name="vrrp200-v4").update(interface="vlan4000"),
            "~ /interface/vrrp name=vrrp200-v4: interface: vlan4000 -> vlan200",
        ),
    ],
)
def test_moving_a_gateway_in_use_to_another_vlan_or_interface_is_guarded(change: object, op: str) -> None:
    # No address op names the gateway: it stays on the interface that moves, and leaves the VLAN the VMs are on.
    live = core_live()
    change(live)  # type: ignore[operator]
    draft = plan_core(NETWORK, CORE_A, live)
    assert [o.describe() for o in draft.ops] == [op]
    assert draft.guard_violations == (
        "core-a: the plan moves the gateway of 198.51.100.0/26, which NetBox still has 1 addresses in "
        "(198.51.100.10 first). Remove those first, or move the gateway by hand.",
    )


def test_moving_a_gateway_no_one_uses_is_allowed() -> None:
    network = NETWORK.model_copy(update={"fabric": FABRIC.model_copy(update={"public_addresses_in_use": ()})})
    live = core_live()
    row(live, "interface/vlan", name="vlan200")["vlan-id"] = "201"
    draft = plan_core(network, network.core_by_name["core-a"], live)
    assert draft.ops and draft.guard_violations == ()


def test_narrowing_the_public_range_on_a_leaf_in_use_is_guarded() -> None:
    group = NETWORK.fabric.public_group.model_copy(update={"last": 250})
    narrower = NETWORK.model_copy(update={"fabric": NETWORK.fabric.model_copy(update={"public_group": group})})
    draft = plan_leaf(narrower, narrower.leafs[0], leaf_live())
    assert draft.guard_violations == (
        "leaf-a: the plan removes or narrows the public VLAN range 200-299, while NetBox has 1 public addresses in use. "
        "Remove those first, or put the range back in NetBox.",
    )


def test_a_peer_link_bridge_port_or_a_disabled_peer_link_vlan_is_a_warning_and_the_port_a_guard() -> None:
    live = leaf_live()
    row(live, "interface/bridge/port", interface="bonding1")["frame-types"] = "admit-all"
    row(live, "interface/bridge/vlan", vlan_ids="4000")["disabled"] = "true"

    draft = plan_leaf(NETWORK, LEAF_A, live)

    # The peer-link carries mgmt too, so its frame types are guarded as well as an MLAG warning.
    assert [v.split(",")[0] for v in draft.guard_violations] == [
        "leaf-a: the plan changes the bridge port bonding1 on the mgmt path"
    ]
    assert [w.code for w in draft.warnings] == ["leaf_mlag", "leaf_peer_link_vlans"]
    assert draft.warnings[1].message == "leaf-a: the peer-link's VLANs change (4000)."


def test_leaf_mlag_and_peer_link_vlan_changes_are_warnings() -> None:
    live = leaf_live()
    row(live, "interface/bridge", name="bridge1")["mlag-peer-port"] = "sfp-sfpplus15"
    vlan = row(live, "interface/bridge/vlan", vlan_ids="200-299")
    vlan["tagged"] = vlan["tagged"].replace("bonding1,", "")

    draft = plan_leaf(NETWORK, LEAF_A, live)

    # The bridge carries mgmt too, so its change is a mgmt path warning as well.
    assert [w.code for w in draft.warnings] == ["mgmt_path", "leaf_mlag", "leaf_peer_link_vlans"]
    assert draft.warnings[2].message == "leaf-a: the peer-link's VLANs change (200-299)."
    assert_converges(draft, NETWORK, live, leaf=True)


def test_removing_the_interface_mgmt_sits_on_violates_the_hard_guard() -> None:
    live = core_live()
    live["interface/bridge"].append({".id": "*93", "name": "bridge-old", "comment": "sharpwire"})
    row(live, "interface/vlan", name="vlan10")["interface"] = "bridge-old"
    link(live)

    draft = plan_core(NETWORK, CORE_A, live)

    # Moving vlan10 back to bridge1, and removing bridge-old from under it, both touch the session. The move also
    # takes the mgmt gateway with it, which the in-use guard can't check: mgmt is in no public range.
    assert [v.split(",")[0] for v in draft.guard_violations] == [
        "core-a: the plan changes the mgmt interface vlan10",
        "core-a: the plan changes bridge-old",
        "core-a: the plan moves the gateway of 2001:db8:100::/64",
    ]


# --- Comments: NetBox's text with sharpwire's marker ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("comment", "mine"),
    [
        ("sharpwire", True),
        ("pve1 [sharpwire]", True),
        ("[sharpwire] pve1", False),
        ("pve1[sharpwire]", False),
        ("ask sharpwire", False),
        ("", False),
        (None, False),
    ],
)
def test_ownership_is_the_bare_marker_or_the_suffix(comment: str | None, mine: bool) -> None:
    assert owned(comment) is mine
    # The suffix never makes a filter rule sharpwire's.
    assert not owned(comment, chain="ul-out")


def test_a_comment_is_one_line_and_gives_its_text_back() -> None:
    assert marked(" pve1\n uplink ") == "pve1 uplink [sharpwire]"
    assert comment_text(marked("pve1")) == "pve1"
    assert marked(" ") == "sharpwire" and comment_text("sharpwire") == ""


def test_adopting_a_row_keeps_a_comment_netbox_has() -> None:
    live = leaf_live()
    # Spacing doesn't count as a different comment.
    row(live, "interface/bonding", name="bonding101")["comment"] = " pve1-bond0 "

    draft = plan_leaf(NETWORK, LEAF_A, live)

    assert [op.fields for op in draft.ops] == [{"comment": "pve1-bond0 [sharpwire]"}]
    assert draft.warnings == () and draft.guard_violations == ()
    assert_converges(draft, NETWORK, live, leaf=True)


def test_adopting_a_row_warns_when_it_loses_a_hand_written_comment() -> None:
    live = leaf_live()
    row(live, "interface/bonding", name="bonding1")["comment"] = "interlink"

    draft = plan_leaf(NETWORK, LEAF_A, live)

    assert [w.code for w in draft.warnings if w.code == "comment_replaced"] == ["comment_replaced"]
    assert '"interlink"' in draft.warnings[0].message
    assert_converges(draft, NETWORK, live, leaf=True)


def test_a_port_comment_comes_from_the_cabling_and_rolls_back() -> None:
    live = leaf_live()
    for before in (None, "", "old text"):
        port = row(live, "interface/ethernet", name="sfp-sfpplus1")
        if before is None:
            port.pop("comment", None)
        else:
            port["comment"] = before
        draft = plan_leaf(NETWORK, LEAF_A, live)
        assert [op.fields for op in draft.ops] == [{"comment": "pve1-nic0"}]
        # sharpwire's own text from an older cable isn't a hand-written comment.
        assert draft.warnings == () and draft.guard_violations == ()
        assert_converges(draft, NETWORK, live, leaf=True)


def _leaf_a_ports(**update: str) -> Leaf:
    bonds = tuple(
        bond.model_copy(update={"members": tuple(p.model_copy(update=update) for p in bond.members)})
        for bond in LEAF_A.bonds
    )
    return LEAF_A.model_copy(update={"bonds": bonds})


def test_a_port_without_a_cable_gets_its_description_or_nothing() -> None:
    live = leaf_live()
    row(live, "interface/ethernet", name="sfp-sfpplus1")["comment"] = "pve1-nic0"

    uncabled = _leaf_a_ports(far_device="", far_port="")
    network = NETWORK.model_copy(update={"leafs": (uncabled, *NETWORK.leafs[1:])})
    draft = plan_leaf(network, uncabled, live)
    # The cable is gone from NetBox, so its old far end is cleared, and put back on rollback.
    sfp1 = {"name": "sfp-sfpplus1"}
    assert [op.fields for op in draft.ops if op.key == sfp1] == [{"comment": ""}]
    assert [op.fields for op in draft.inverse_ops if op.key == sfp1] == [{"comment": "pve1-nic0"}]
    assert draft.warnings == ()
    assert_converges(draft, network, live, leaf=True)

    described = plan_leaf(NETWORK, _leaf_a_ports(far_device="", far_port="", description="spare"), live)
    assert [op.fields for op in described.ops if op.key == sfp1] == [{"comment": "spare"}]


def test_a_port_comment_doesnt_change_the_fingerprint() -> None:
    live = leaf_live()
    before = fingerprint(live, LEAF_MENUS)
    row(live, "interface/ethernet", name="sfp-sfpplus1")["comment"] = "by hand"
    assert fingerprint(live, LEAF_MENUS) == before
    row(live, "interface/bonding", name="bonding101")["comment"] = "by hand"
    assert fingerprint(live, LEAF_MENUS) != before


def test_a_row_marked_with_text_is_removed_once_its_not_rendered() -> None:
    live = leaf_live()
    live["interface/vlan"].append(
        {".id": "*B1", "name": "old", "interface": "bridge1", "vlan-id": "77", "comment": "old vlan [sharpwire]"}
    )
    draft = plan_leaf(NETWORK, LEAF_A, live)
    assert [(op.action, op.key) for op in draft.ops] == [("remove", {"name": "old"})]


# --- Fingerprint, scope and the field table ----------------------------------------------------------------------------


def test_the_fingerprint_ignores_fields_sharpwire_doesnt_manage() -> None:
    live = core_live()
    before = fingerprint(live, CORE_MENUS)
    row(live, "interface/vlan", name="vlan4000")["running"] = "true"
    assert fingerprint(live, CORE_MENUS) == before
    row(live, "interface/vlan", name="vlan4000")["mtu"] = "1500"
    assert fingerprint(live, CORE_MENUS) != before


def test_menus_outside_the_role_are_never_read() -> None:
    live = core_live()
    live["routing/bgp/connection"] = [{".id": "*1", "name": "stray", "comment": "sharpwire"}]
    assert plan_core(NETWORK, CORE_A, live).empty


def test_every_rendered_menu_and_field_is_in_the_tables() -> None:
    for resources, menus in (
        (render_core(NETWORK, CORE_A), CORE_MENUS),
        (render_leaf(NETWORK, LEAF_A), LEAF_MENUS),
    ):
        for r in resources:
            assert r.path in menus
            assert {name for name, _ in r.fields} <= set(FIELDS[r.path])
    assert set(MENUS) == set(FIELDS)


@pytest.mark.parametrize(
    ("field", "a", "b"),
    [
        (Field("duration"), "300ms", "0.3s"),
        (Field("duration"), "1m30s", "00:01:30"),
        (Field("duration"), "90", "1m30s"),
        (Field("bool"), "true", "yes"),
        (Field("list"), "b,a", "a,b"),
        (Field("ip"), "2001:db8::1/64", "2001:0db8:0::1/64"),
        (Field("int"), "0100", "100"),
    ],
)
def test_normalised_values_compare_equal(field: Field, a: str, b: str) -> None:
    assert normalise(field, a) == normalise(field, b)


def test_an_unparseable_value_compares_as_written() -> None:
    assert normalise(Field("ip"), "not-an-ip") == "not-an-ip"
    assert normalise(Field("duration"), "soon") == "soon"


def test_the_plan_doesnt_change_the_live_state_it_reads() -> None:
    live = core_live()
    snapshot = copy.deepcopy(live)
    plan_core(without_pve3(), CORE_A, live)
    assert live == snapshot


def test_setting_mlag_on_a_plain_bridge_rolls_back_to_none() -> None:
    live = leaf_live()
    row(live, "interface/bridge", name="bridge1")["mlag-peer-port"] = "none"

    draft = plan_leaf(NETWORK, LEAF_A, live)

    assert [op.fields for op in draft.ops] == [{"mlag-peer-port": "bonding1"}]
    assert [op.fields for op in draft.inverse_ops] == [{"mlag-peer-port": "none"}]
    assert_converges(draft, NETWORK, live, leaf=True)


def test_a_core_bond_netbox_lost_is_still_guarded_while_the_device_has_it() -> None:
    # NetBox no longer has bonding11 (the model can't be built that way, so plan from a leaf without it directly).
    leaf = LEAF_A.model_copy(update={"bonds": tuple(b for b in LEAF_A.bonds if b.name != "bonding11")})
    network = Network.model_construct(fabric=FABRIC, cores=CORES, leafs=(leaf, LEAFS[1]), nodes=NODES)
    draft = plan_leaf(network, leaf, leaf_live())
    assert any("bonding11 on the mgmt path" in v for v in draft.guard_violations)


def test_removing_a_gateway_outside_every_public_range_is_refused() -> None:
    from ipaddress import IPv4Network, IPv6Network

    from tests.test_intent_models import _fabric

    smaller = without_vlan200()
    fabric = smaller.fabric.model_copy(
        update={
            "public_addresses_in_use": (),
            "public_ranges": (IPv4Network("203.0.113.0/24"), IPv6Network("2001:db8:71::/48")),
        }
    )
    network = smaller.model_copy(update={"fabric": fabric})
    draft = plan_core(network, network.core_by_name["core-a"], core_live())
    assert any("outside every public range NetBox has" in v for v in draft.guard_violations)
    del _fabric


def test_growing_a_subnet_isnt_removing_its_gateway() -> None:
    live = core_live()
    row(live, "ip/address", interface="vrrp200-v4")["address"] = "198.51.100.1/27"
    draft = plan_core(NETWORK, CORE_A, live)
    # The plan moves the gateway from a /27 to the /26 that covers it: nothing in use is cut off. Make before break:
    # the wider address is added before the narrower one goes, and the rollback does the same the other way round.
    assert [op.describe() for op in draft.ops] == [
        '+ /ip/address address=198.51.100.1/26 interface=vrrp200-v4 comment="vlan200-lab-public-200-v4 [sharpwire]"',
        "- /ip/address address=198.51.100.1/27 interface=vrrp200-v4",
    ]
    assert [(op.action, op.key["address"]) for op in draft.inverse_ops] == [
        ("add", "198.51.100.1/27"),
        ("remove", "198.51.100.1/26"),
    ]
    assert draft.guard_violations == ()
    assert_converges(draft, NETWORK, live)


def test_widening_the_public_range_on_a_leaf_isnt_narrowing_it() -> None:
    group = NETWORK.fabric.public_group.model_copy(update={"last": 399})
    wider = NETWORK.model_copy(update={"fabric": NETWORK.fabric.model_copy(update={"public_group": group})})
    draft = plan_leaf(wider, wider.leafs[0], leaf_live())
    # The wider row is added before the old one goes, so no public VLAN is ever without a row.
    assert [op.describe() for op in draft.ops] == [
        "+ /interface/bridge/vlan bridge=bridge1 vlan-ids=200-399 "
        'tagged=bonding1,bonding11,bonding12,bonding101,bonding102,bonding103 comment="lab-public [sharpwire]"',
        "- /interface/bridge/vlan bridge=bridge1 vlan-ids=200-299",
    ]
    assert [(op.action, op.key["vlan-ids"]) for op in draft.inverse_ops] == [("add", "200-299"), ("remove", "200-399")]
    assert draft.guard_violations == ()
    assert [w.message for w in draft.warnings] == ["leaf-a: the peer-link's VLANs change (200-299, 200-399)."]
    assert_converges(draft, wider, leaf_live(), leaf=True)


def test_a_bond_without_an_mlag_id_is_in_sync_however_the_device_shows_that() -> None:
    # Left out, empty or `none`: which one a CRS317 shows hasn't been captured, so all three read as unset.
    for shown in (None, "", "none"):
        live = leaf_live()
        peer_link = row(live, "interface/bonding", name="bonding1")
        assert "mlag-id" not in peer_link
        if shown is not None:
            peer_link["mlag-id"] = shown
        assert plan_leaf(NETWORK, LEAF_A, live).empty, shown
    assert normalise(FIELDS["interface/bonding"]["mlag-id"], "none") is None


def test_dynamic_rows_are_dropped_however_the_flag_is_written() -> None:
    live = core_live()
    live["ipv6/address"].append({".id": "*98", "address": "fe80::2/64", "interface": "vlan4000", "dynamic": "yes"})
    live["ipv6/address"].append({".id": "*99", "address": "fe80::1/64", "interface": "vlan4000", "dynamic": "true"})
    assert [r for r in routeros_diff.live_rows(live, "ipv6/address") if "dynamic" in r] == []


def test_a_hand_made_vrrp_with_the_same_vrid_stops_the_plan() -> None:
    live = core_live()
    live["interface/vrrp"].append(
        {".id": "*V9", "name": "gw200", "interface": "vlan200", "vrid": "1", "v3-protocol": "ipv4", "version": "3"}
    )
    with pytest.raises(LiveStateError, match=r"VRID 1 .* is gw200 on the device, but vrrp200-v4 in NetBox"):
        plan_core(NETWORK, CORE_A, live)


def test_the_same_address_on_another_interface_stops_the_plan() -> None:
    live = core_live()
    gateway = row(live, "ip/address", interface="vrrp200-v4")
    gateway["interface"] = "vlan200"
    with pytest.raises(LiveStateError, match=r"198\.51\.100\.1/26 is on vlan200 on the device"):
        plan_core(NETWORK, CORE_A, live)


def test_a_value_cant_fake_the_diffs_layout() -> None:
    from app.schemas.plan import Op

    op = Op(
        action="set",
        path="interface/vlan",
        key={"name": "vlan200"},
        fields={"comment": 'x" -> "y"\n- /ip/firewall/filter chain=input‮'},
    )
    line = op.describe()
    assert "\n" not in line and "‮" not in line
    assert (
        line
        == '~ /interface/vlan name=vlan200: comment: (default) -> "x\\" -> \\"y\\"\\n- /ip/firewall/filter chain=input\\u202e"'
    )


def test_a_plan_that_wouldnt_converge_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    # A fault in the diff, stood in for by ops that change nothing: applying them would only end in a rollback.
    live = core_live()
    row(live, "interface/vrrp", name="vrrp200-v4")["priority"] = "150"
    plan_core(NETWORK, CORE_A, live)
    monkeypatch.setattr(routeros_diff, "simulate", lambda live, ops, menus: live)
    with pytest.raises(LiveStateError, match=r"wouldn.t make it match NetBox: .*vrrp200-v4"):
        plan_core(NETWORK, CORE_A, live)

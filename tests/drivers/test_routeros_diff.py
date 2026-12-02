"""The RouterOS diff and plans, against device views of the example network."""

import copy
from pathlib import Path

import pytest

from app.drivers.routeros import diff as routeros_diff
from app.drivers.routeros.diff import MENUS, LiveStateError, simulate, table_order
from app.drivers.routeros.fields import FIELDS, Field, normalise
from app.drivers.routeros.plan import CORE_MENUS, LEAF_MENUS, fingerprint, plan_core, plan_leaf
from app.drivers.routeros.render import render_core, render_leaf
from app.drivers.routeros.resources import comment_text, marked, owned
from app.intent.models import Leaf, Network
from app.schemas.plan import PlanDraft
from tests.drivers.routeros_device import device_view, link, row
from tests.fixtures.example_network import CORES, FABRIC, LEAFS, NODES, example_network, node

GOLDEN = Path(__file__).parent.parent / "golden" / "routeros" / "plans"
NETWORK = example_network()
CORE_A = NETWORK.core_by_name["core-a"]
LEAF_A = NETWORK.leafs[0]


def without_pve3() -> Network:
    leafs = tuple(
        leaf.model_copy(update={"bonds": tuple(b for b in leaf.bonds if b.name != "bond-pve3")}) for leaf in LEAFS
    )
    return Network(fabric=FABRIC, cores=CORES, leafs=leafs, nodes=NODES[:2])


def core_live(network: Network = NETWORK) -> dict[str, list[dict[str, str]]]:
    return device_view(render_core(network, network.core_by_name["core-a"]))


def leaf_live(network: Network = NETWORK) -> dict[str, list[dict[str, str]]]:
    return device_view(render_leaf(network, network.leafs[0]))


def assert_converges(draft: PlanDraft, network: Network, live: dict, *, leaf: bool = False) -> None:
    """Applying the plan leaves nothing to do, and applying its inverse after it gives back the original state."""
    menus = LEAF_MENUS if leaf else CORE_MENUS
    desired = render_leaf(network, network.leafs[0]) if leaf else render_core(network, network.core_by_name["core-a"])
    after = simulate(live, draft.ops, menus)
    assert routeros_diff.diff(desired, after, menus).ops == ()
    restored = simulate(after, draft.inverse_ops, menus)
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
    row(live, "routing/bfd/configuration", interfaces="vlan101,vlan300").update(
        {"interfaces": "vlan300,vlan101", "min-rx": "0.3s", "min-tx": "300ms"}
    )
    row(live, "routing/bgp/connection", name="ul-pve1")["remote.address"] = "2001:0db8:101:0:0:0:0:11"
    row(live, "routing/bgp/connection", name="ul-pve2")["use-bfd"] = "yes"
    assert plan_core(NETWORK, CORE_A, live).empty


def test_dynamic_rows_are_invisible() -> None:
    live = core_live()
    live["ipv6/address"].append({".id": "*99", "address": "fe80::1/64", "interface": "vlan101", "dynamic": "true"})
    draft = plan_core(NETWORK, CORE_A, live)
    assert draft.empty and draft.unmanaged == ()


def test_the_order_comes_from_nextid_not_the_listing() -> None:
    rows = [{".id": "*3", ".nextid": "*ffffffff"}, {".id": "*1", ".nextid": "*2"}, {".id": "*2", ".nextid": "*3"}]
    assert [r[".id"] for r in table_order(rows)] == ["*1", "*2", "*3"]


# --- Drift ---------------------------------------------------------------------------------------------------------


def test_a_changed_field_is_set_back() -> None:
    live = core_live()
    row(live, "routing/bgp/connection", name="ul-pve1")["remote.as"] = "4200000099"

    draft = plan_core(NETWORK, CORE_A, live)

    assert [op.describe() for op in draft.ops] == [
        "~ /routing/bgp/connection name=ul-pve1: remote.as: 4200000099 -> 4200000011"
    ]
    assert [op.describe() for op in draft.inverse_ops] == [
        "~ /routing/bgp/connection name=ul-pve1: remote.as: 4200000011 -> 4200000099"
    ]
    assert_converges(draft, NETWORK, live)


def test_a_managed_field_set_by_hand_goes_back_to_its_default() -> None:
    live = leaf_live()
    row(live, "interface/bonding", name="bond-pve1")["disabled"] = "true"
    row(live, "interface/bridge/port", interface="peer-link")["disabled"] = "true"

    draft = plan_leaf(NETWORK, LEAF_A, live)

    assert [op.describe() for op in draft.ops] == [
        "~ /interface/bonding name=bond-pve1: disabled: true -> (default)",
        "~ /interface/bridge/port bridge=bridge interface=peer-link: disabled: true -> (default)",
    ]
    assert_converges(draft, NETWORK, live, leaf=True)


def test_a_new_node_adds_its_chain_before_its_connection() -> None:
    bigger = Network(fabric=FABRIC, cores=CORES, leafs=LEAFS, nodes=(*NODES, node(4)))

    draft = plan_core(bigger, bigger.core_by_name["core-a"], core_live())

    assert (GOLDEN / "core-a-add-pve4.txt").read_text() == draft.diff
    assert_converges(draft, bigger, core_live())


def test_a_removed_node_loses_its_connection_then_its_chain() -> None:
    smaller = without_pve3()

    draft = plan_core(smaller, smaller.core_by_name["core-a"], core_live())

    assert (GOLDEN / "core-a-remove-pve3.txt").read_text() == draft.diff
    assert all(op.action == "remove" for op in draft.ops)
    assert_converges(draft, smaller, core_live())


def test_a_hand_made_row_is_unmanaged_and_left_alone() -> None:
    live = core_live()
    live["routing/bgp/connection"].append({".id": "*90", "name": "isp1", "remote.as": "64500"})
    live["routing/filter/rule"].insert(0, {".id": "*91", "chain": "isp-in", "rule": "accept"})
    link(live)

    draft = plan_core(NETWORK, CORE_A, live)

    assert draft.empty
    assert [(u.path, u.key) for u in draft.unmanaged] == [
        ("routing/filter/rule", {"chain": "isp-in", "comment": ""}),
        ("routing/bgp/connection", {"name": "isp1"}),
    ]


def test_a_hand_bootstrapped_row_is_adopted_without_a_guard_or_warning() -> None:
    live = core_live()
    for menu in ("interface/vlan", "ipv6/address", "routing/bgp/instance"):
        for r in live[menu]:
            del r["comment"]

    draft = plan_core(NETWORK, CORE_A, live)

    assert {op.action for op in draft.ops} == {"set"}
    assert all(op.fields == {"comment": "sharpwire"} for op in draft.ops)
    assert draft.guard_violations == () and draft.warnings == ()
    assert_converges(draft, NETWORK, live)


def test_duplicate_owned_rules_stop_the_plan() -> None:
    # RouterOS accepts duplicate comments. An op names a row by key only, so it couldn't say which one it means:
    # removing "the" duplicate could remove the good rule and keep a bad one.
    live = core_live()
    reject = row(live, "routing/filter/rule", comment="sharpwire:ul-out:reject")
    live["routing/filter/rule"].append({**reject, ".id": "*92", "rule": "accept"})
    link(live)

    with pytest.raises(LiveStateError) as exc:
        plan_core(NETWORK, CORE_A, live)
    assert exc.value.problems == [
        "The device has 2 /routing/filter/rule rows with chain=ul-out comment=sharpwire:ul-out:reject. "
        "Remove the extras by hand: a plan can't tell them apart."
    ]


def test_duplicate_rows_matching_a_rendered_key_stop_the_plan_even_unmarked() -> None:
    live = core_live()
    bfd = row(live, "routing/bfd/configuration", interfaces="vlan101,vlan300")
    del bfd["comment"]
    live["routing/bfd/configuration"].append({**bfd, ".id": "*93"})
    with pytest.raises(LiveStateError, match="2 /routing/bfd/configuration rows"):
        plan_core(NETWORK, CORE_A, live)


def test_duplicate_hand_made_rows_are_just_unmanaged() -> None:
    live = core_live()
    isp = {"name": "isp1", "remote.as": "64500"}
    live["routing/bgp/connection"] += [{".id": "*94", **isp}, {".id": "*95", **isp}]
    draft = plan_core(NETWORK, CORE_A, live)
    assert draft.empty
    assert [u.key for u in draft.unmanaged] == [{"name": "isp1"}, {"name": "isp1"}]


def test_a_comment_merely_starting_with_sharpwire_isnt_ownership() -> None:
    live = core_live()
    live["routing/bgp/connection"].append({".id": "*96", "name": "isp1", "comment": "sharpwire: do not touch"})
    draft = plan_core(NETWORK, CORE_A, live)
    assert draft.empty and [u.key for u in draft.unmanaged] == [{"name": "isp1"}]


def test_a_rule_marked_for_another_chain_isnt_owned_in_this_one() -> None:
    live = core_live()
    live["routing/filter/rule"].append(
        {".id": "*97", "chain": "isp-in", "rule": "accept", "comment": "sharpwire:pub-in:accept-x"}
    )
    link(live)
    draft = plan_core(NETWORK, CORE_A, live)
    assert draft.empty and [u.path for u in draft.unmanaged] == ["routing/filter/rule"]


def test_a_hand_made_rule_in_a_sharpwire_chain_stops_the_plan() -> None:
    live = core_live()
    rules = live["routing/filter/rule"]
    first_pub = next(i for i, r in enumerate(rules) if r["chain"] == "pub-in")
    rules.insert(first_pub, {".id": "*98", "chain": "pub-in", "rule": "if (dst in 203.0.113.0/24) { accept }"})
    link(live)
    with pytest.raises(LiveStateError) as exc:
        plan_core(NETWORK, CORE_A, live)
    assert exc.value.problems == [
        "The device has a rule sharpwire didn't make in its chain pub-in ('if (dst in 203.0.113.0/24) { accept }'). "
        "Move it to another chain or remove it."
    ]


def test_an_unreadable_filter_order_stops_the_plan() -> None:
    live = core_live()
    live["routing/filter/rule"][3][".nextid"] = "*1"  # a loop back to the first rule
    with pytest.raises(LiveStateError, match=r"couldn't be read from \.nextid"):
        plan_core(NETWORK, CORE_A, live)


def test_a_port_another_bond_holds_stops_the_plan() -> None:
    live = core_live()
    live["interface/bonding"] = [
        {".id": "*99", "name": "bond-old", "slaves": "sfp-sfpplus1,sfp-sfpplus2", "comment": "sharpwire"}
    ]
    with pytest.raises(LiveStateError) as exc:
        plan_core(NETWORK, CORE_A, live)
    assert exc.value.problems == [
        "sfp-sfpplus1, sfp-sfpplus2 are in bond bond-old on the device, but NetBox puts them in bond-leafs. Move by hand first."
    ]


def test_an_interface_in_another_bridge_or_a_vlan_under_another_name_stops_the_plan() -> None:
    live = leaf_live()
    row(live, "interface/bridge/port", interface="bond-pve1")["bridge"] = "bridge-old"
    row(live, "interface/vlan", name="mgmt")["name"] = "vlan10"
    with pytest.raises(LiveStateError) as exc:
        plan_leaf(NETWORK, LEAF_A, live)
    assert exc.value.problems == [
        "bond-pve1 is a port of bridge bridge-old on the device, but NetBox puts it in bridge. Move it by hand first.",
        "VLAN 10 on bridge is vlan10 on the device, but mgmt in NetBox. Rename it by hand first.",
    ]


def test_an_owned_routing_row_missing_its_key_still_plans_and_inverts() -> None:
    # Routing menus leave out a field never written, keys included.
    live = core_live()
    live["routing/bfd/configuration"].append({".id": "*9A", "comment": "sharpwire", "min-rx": "300ms"})
    draft = plan_core(NETWORK, CORE_A, live)
    assert [op.describe() for op in draft.ops] == ['- /routing/bfd/configuration interfaces=""']
    assert_converges(draft, NETWORK, live)


def test_add_move_and_remove_in_one_chain_converge() -> None:
    live = core_live()
    rules = live["routing/filter/rule"]
    pub = [r for r in rules if r["chain"] == "pub-in"]
    rest = [r for r in rules if r["chain"] != "pub-in"]
    # Drop the IPv4 accept, put reject first, and leave a stale owned rule in the chain.
    stale = {".id": "*9B", "chain": "pub-in", "rule": "accept", "comment": "sharpwire:pub-in:accept-old"}
    live["routing/filter/rule"] = [*rest, pub[2], stale, pub[1]]
    link(live)

    draft = plan_core(NETWORK, CORE_A, live)

    assert {op.action for op in draft.ops} == {"add", "move", "remove"}
    assert_converges(draft, NETWORK, live)


def test_rules_out_of_order_are_moved_back() -> None:
    live = core_live()
    rules = live["routing/filter/rule"]
    chain = [r for r in rules if r["chain"] == "pub-in"]
    others = [r for r in rules if r["chain"] != "pub-in"]
    live["routing/filter/rule"] = [*others, *reversed(chain)]
    link(live)

    draft = plan_core(NETWORK, CORE_A, live)

    assert {op.action for op in draft.ops} == {"move"}
    assert len(draft.ops) == 2  # three rules reversed: one stays, two move
    assert_converges(draft, NETWORK, live)


def test_a_missing_physical_port_is_a_problem_not_an_op() -> None:
    live = core_live()
    live["interface/ethernet"] = live["interface/ethernet"][:1]
    with pytest.raises(LiveStateError) as exc:
        plan_core(NETWORK, CORE_A, live)
    assert exc.value.problems == ["The device has no /interface/ethernet name=sfp-sfpplus2."]


def test_ops_create_dependencies_first_and_remove_dependents_first() -> None:
    # Everything on an empty device but its ports: every add, in menu order.
    live = {"interface/ethernet": core_live()["interface/ethernet"]}
    draft = plan_core(NETWORK, CORE_A, live)
    order = list(MENUS)
    paths = [op.path for op in draft.ops]
    assert paths == sorted(paths, key=order.index)
    # And its inverse removes them all, dependents first.
    inverse_paths = [op.path for op in draft.inverse_ops]
    assert inverse_paths == sorted(inverse_paths, key=order.index, reverse=True)


# --- Guards and warnings ------------------------------------------------------------------------------------------


def with_core_a(**update: object) -> Network:
    cores = tuple(c.model_copy(update=update) if c.name == "core-a" else c for c in CORES)
    return Network(fabric=FABRIC, cores=cores, leafs=LEAFS, nodes=NODES)


def test_changing_the_mgmt_address_violates_the_hard_guard() -> None:
    live = core_live()
    row(live, "ipv6/address", interface="vlan10")["address"] = "2001:db8:100::99/64"

    draft = plan_core(NETWORK, CORE_A, live)

    assert draft.guard_violations == (
        "core-a: the plan changes an address on the mgmt interface vlan10 (2001:db8:100::2/64), which the controller's "
        "management session depends on. Make NetBox match the device instead.",
        "core-a: the plan changes an address on the mgmt interface vlan10 (2001:db8:100::99/64), which the controller's "
        "management session depends on. Make NetBox match the device instead.",
    )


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
    # The first plan on a hand-bootstrapped core: bond-leafs was made active-backup on one port, without the marker.
    live = core_live()
    bond = row(live, "interface/bonding", name="bond-leafs")
    bond.update({"mode": "active-backup", "slaves": "sfp-sfpplus1"})
    del bond["comment"]

    draft = plan_core(NETWORK, CORE_A, live)

    assert [v.split(",")[0] for v in draft.guard_violations] == [
        "core-a: the plan changes the bond bond-leafs on the mgmt path"
    ]


def test_disabling_a_mgmt_port_is_guarded_and_its_mtu_is_a_warning() -> None:
    live = core_live()
    row(live, "interface/ethernet", name="sfp-sfpplus1")["disabled"] = "true"
    row(live, "interface/ethernet", name="sfp-sfpplus2")["mtu"] = "1500"
    row(live, "interface/bonding", name="bond-leafs")["lacp-rate"] = "30secs"

    draft = plan_core(NETWORK, CORE_A, live)

    assert [v.split(",")[0] for v in draft.guard_violations] == [
        "core-a: the plan changes the port sfp-sfpplus1 on the mgmt path"
    ]
    assert [w.message for w in draft.warnings] == [
        "core-a: the mgmt path changes: the port sfp-sfpplus2, the bond bond-leafs."
    ]


def test_a_leaf_without_vlan_filtering_or_with_its_mgmt_vlan_row_replaced_is_guarded() -> None:
    live = leaf_live()
    row(live, "interface/bridge", name="bridge")["vlan-filtering"] = "false"
    row(live, "interface/bridge/vlan", vlan_ids="10")["vlan-ids"] = "10,999"

    draft = plan_leaf(NETWORK, LEAF_A, live)

    assert [v.split(",")[0] for v in draft.guard_violations] == [
        "leaf-a: the plan changes the bridge bridge on the mgmt path",
        "leaf-a: the plan changes the bridge VLAN carrying mgmt VLAN 10",
        "leaf-a: the plan changes the bridge VLAN carrying mgmt VLAN 10",
    ]


def test_removing_a_bridge_port_that_carries_mgmt_is_guarded() -> None:
    live = leaf_live()
    live["interface/bridge/port"].append(
        {".id": "*A1", "bridge": "bridge", "interface": "bond-old", "comment": "sharpwire"}
    )
    tagged = row(live, "interface/bridge/vlan", vlan_ids="10")
    tagged["tagged"] += ",bond-old"

    draft = plan_leaf(NETWORK, LEAF_A, live)

    assert any("the bridge port bond-old on the mgmt path" in v for v in draft.guard_violations)


def test_a_bgp_instance_change_is_a_warning() -> None:
    network = with_core_a(asn=4200000002)
    draft = plan_core(network, network.core_by_name["core-a"], core_live())
    assert [w.code for w in draft.warnings] == ["core_bgp_instance"]


def test_a_peer_link_bridge_port_or_a_disabled_peer_link_vlan_is_a_warning_and_the_port_a_guard() -> None:
    live = leaf_live()
    row(live, "interface/bridge/port", interface="peer-link")["frame-types"] = "admit-all"
    row(live, "interface/bridge/vlan", vlan_ids="300")["disabled"] = "true"

    draft = plan_leaf(NETWORK, LEAF_A, live)

    # The peer-link carries mgmt too, so its frame types are guarded as well as an MLAG warning.
    assert [v.split(",")[0] for v in draft.guard_violations] == [
        "leaf-a: the plan changes the bridge port peer-link on the mgmt path"
    ]
    assert [w.code for w in draft.warnings] == ["leaf_mlag", "leaf_peer_link_vlans"]
    assert draft.warnings[1].message == "leaf-a: the peer-link's VLANs change (300)."


def test_leaf_mlag_and_peer_link_vlan_changes_are_warnings() -> None:
    live = leaf_live()
    row(live, "interface/bridge", name="bridge")["mlag-peer-port"] = "sfp-sfpplus15"
    vlan = row(live, "interface/bridge/vlan", vlan_ids="300")
    vlan["tagged"] = vlan["tagged"].replace("peer-link,", "")

    draft = plan_leaf(NETWORK, LEAF_A, live)

    # The bridge carries mgmt too, so its change is a mgmt path warning as well.
    assert [w.code for w in draft.warnings] == ["mgmt_path", "leaf_mlag", "leaf_peer_link_vlans"]
    assert draft.warnings[2].message == "leaf-a: the peer-link's VLANs change (300)."
    assert_converges(draft, NETWORK, live, leaf=True)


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
    row(live, "interface/bonding", name="bond-pve1")["comment"] = " pve1-bond0 "

    draft = plan_leaf(NETWORK, LEAF_A, live)

    assert [op.fields for op in draft.ops] == [{"comment": "pve1-bond0 [sharpwire]"}]
    assert draft.warnings == () and draft.guard_violations == ()
    assert_converges(draft, NETWORK, live, leaf=True)


def test_adopting_a_row_warns_when_it_loses_a_hand_written_comment() -> None:
    live = leaf_live()
    row(live, "interface/bonding", name="peer-link")["comment"] = "interlink"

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
        assert [op.fields for op in draft.ops] == [{"comment": "pve1-eno1"}]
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
    row(live, "interface/ethernet", name="sfp-sfpplus1")["comment"] = "pve1-eno1"

    uncabled = _leaf_a_ports(far_device="", far_port="")
    network = NETWORK.model_copy(update={"leafs": (uncabled, *NETWORK.leafs[1:])})
    draft = plan_leaf(network, uncabled, live)
    # The cable is gone from NetBox, so its old far end is cleared, and put back on rollback.
    sfp1 = {"name": "sfp-sfpplus1"}
    assert [op.fields for op in draft.ops if op.key == sfp1] == [{"comment": ""}]
    assert [op.fields for op in draft.inverse_ops if op.key == sfp1] == [{"comment": "pve1-eno1"}]
    assert draft.warnings == ()
    assert_converges(draft, network, live, leaf=True)

    described = plan_leaf(NETWORK, _leaf_a_ports(far_device="", far_port="", description="spare"), live)
    assert [op.fields for op in described.ops if op.key == sfp1] == [{"comment": "spare"}]


def test_a_port_comment_doesnt_change_the_fingerprint() -> None:
    live = leaf_live()
    before = fingerprint(live, LEAF_MENUS)
    row(live, "interface/ethernet", name="sfp-sfpplus1")["comment"] = "by hand"
    assert fingerprint(live, LEAF_MENUS) == before
    row(live, "interface/bonding", name="bond-pve1")["comment"] = "by hand"
    assert fingerprint(live, LEAF_MENUS) != before


def test_a_row_marked_with_text_is_removed_once_its_not_rendered() -> None:
    live = leaf_live()
    live["interface/vlan"].append(
        {".id": "*B1", "name": "old", "interface": "bridge", "vlan-id": "77", "comment": "old vlan [sharpwire]"}
    )
    draft = plan_leaf(NETWORK, LEAF_A, live)
    assert [(op.action, op.key) for op in draft.ops] == [("remove", {"name": "old"})]


# --- Fingerprint, scope and the field table ----------------------------------------------------------------------------


def test_the_fingerprint_ignores_fields_sharpwire_doesnt_manage() -> None:
    live = core_live()
    before = fingerprint(live, CORE_MENUS)
    row(live, "interface/vlan", name="vlan101")["running"] = "true"
    assert fingerprint(live, CORE_MENUS) == before
    row(live, "interface/vlan", name="vlan101")["mtu"] = "1500"
    assert fingerprint(live, CORE_MENUS) != before


def test_the_fingerprint_counts_order_only_within_a_chain() -> None:
    live = core_live()
    before = fingerprint(live, CORE_MENUS)
    live["routing/bgp/connection"].reverse()
    rules = live["routing/filter/rule"]
    live["routing/filter/rule"] = [
        *(r for r in rules if r["chain"] == "pub-in"),
        *(r for r in rules if r["chain"] != "pub-in"),
    ]
    link(live)
    assert fingerprint(live, CORE_MENUS) == before

    pub_in = [r for r in live["routing/filter/rule"] if r["chain"] == "pub-in"]
    live["routing/filter/rule"] = [*reversed(pub_in), *live["routing/filter/rule"][len(pub_in) :]]
    link(live)
    assert fingerprint(live, CORE_MENUS) != before


def test_removing_the_interface_mgmt_sits_on_violates_the_hard_guard() -> None:
    live = core_live()
    live["interface/bonding"].append({".id": "*93", "name": "bond-old", "slaves": "ether9", "comment": "sharpwire"})
    vlan10 = row(live, "interface/vlan", name="vlan10")
    vlan10["interface"] = "bond-old"
    link(live)

    draft = plan_core(NETWORK, CORE_A, live)

    # Moving vlan10 back to bond-leafs, and removing bond-old from under it, both touch the session.
    assert [v.split(",")[0] for v in draft.guard_violations] == [
        "core-a: the plan changes the mgmt interface vlan10",
        "core-a: the plan changes bond-old",
    ]


def test_menus_outside_the_role_are_never_read() -> None:
    live = core_live()
    live["interface/bridge"] = [{".id": "*1", "name": "stray", "comment": "sharpwire"}]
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
    row(live, "interface/bridge", name="bridge")["mlag-peer-port"] = "none"

    draft = plan_leaf(NETWORK, LEAF_A, live)

    assert [op.fields for op in draft.ops] == [{"mlag-peer-port": "peer-link"}]
    assert [op.fields for op in draft.inverse_ops] == [{"mlag-peer-port": "none"}]
    assert_converges(draft, NETWORK, live, leaf=True)

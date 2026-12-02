from ipaddress import IPv6Interface, IPv6Network
from pathlib import Path

import pytest

from app.drivers.routeros.render import render_core, render_leaf
from app.drivers.routeros.resources import Resource, item, ordered, to_rsc
from app.intent.models import Network, VlanInterface
from tests.fixtures.example_network import example_network

GOLDEN = Path(__file__).parent.parent / "golden" / "routeros"


@pytest.mark.parametrize("name", ["core-a", "core-b"])
def test_core_matches_golden(name: str) -> None:
    network = example_network()
    rendered = to_rsc(render_core(network, network.core_by_name[name]))
    assert rendered == (GOLDEN / f"{name}.rsc").read_text()


def test_leaf_a_matches_golden() -> None:
    network = example_network()
    rendered = to_rsc(render_leaf(network, network.leafs[0]))
    assert rendered == (GOLDEN / "leaf-a.rsc").read_text()


def test_leaf_b_differs_only_in_mgmt_address_and_port_comments() -> None:
    network = example_network()
    a = to_rsc(render_leaf(network, network.leafs[0]))
    b = to_rsc(render_leaf(network, network.leafs[1]))
    a = a.replace("2001:db8:100::21/64", "2001:db8:100::22/64").replace("leaf-b-bonding1", "leaf-a-bonding1")

    def without_port_comments(rsc: str) -> list[str]:
        return [line.split(" comment=")[0] if line.startswith("set [find") else line for line in rsc.splitlines()]

    assert without_port_comments(b) == without_port_comments(a)
    assert "comment=leaf-a-sfp-sfpplus15" in b and "comment=leaf-b-sfp-sfpplus15" in a


@pytest.mark.parametrize("device", ["core-a", "core-b", "leaf-a", "leaf-b"])
def test_identities_are_unique(device: str) -> None:
    network = example_network()
    resources = (
        render_core(network, network.core_by_name[device])
        if device.startswith("core")
        else render_leaf(network, next(leaf for leaf in network.leafs if leaf.name == device))
    )
    identities = [r.identity for r in resources]
    assert len(identities) == len(set(identities))


def test_a_core_has_vrrp_for_every_gateway_with_netbox_priority() -> None:
    network = example_network()
    for core, priority in (("core-a", "200"), ("core-b", "100")):
        vrrp = [dict(r.fields) for r in render_core(network, network.core_by_name[core]) if r.path == "interface/vrrp"]
        assert [(v["name"], v["interface"], v["vrid"], v["v3-protocol"], v["priority"]) for v in vrrp] == [
            ("vrrp10-v6", "vlan10", "10", "ipv6", priority),
            ("vrrp200-v4", "vlan200", "1", "ipv4", priority),
            ("vrrp200-v6", "vlan200", "2", "ipv6", priority),
        ]
        assert all(v["preemption-mode"] == "no" and v["version"] == "3" for v in vrrp)


def test_virtual_addresses_carry_the_subnet_mask() -> None:
    network = example_network()
    rendered = {
        (dict(r.fields)["interface"], dict(r.fields)["address"])
        for r in render_core(network, network.core_by_name["core-a"])
        if r.path in ("ip/address", "ipv6/address")
    }
    assert {("vrrp200-v4", "198.51.100.1/26"), ("vrrp200-v6", "2001:db8:70:200::1/64")} <= rendered
    assert ("vrrp10-v6", "2001:db8:100::1/64") in rendered


def test_a_new_public_vlan_changes_only_the_cores() -> None:
    network = example_network()
    vlan = network.fabric.vlans[1].model_copy(
        update={"vlan_id": 201, "name": "lab-public-201", "prefixes": (IPv6Network("2001:db8:70:201::/64"),)}
    )
    gateway = next(g for g in network.fabric.gateways if g.vlan_id == 200 and g.version == 6)
    gateway = gateway.model_copy(
        update={
            "name": "vlan201-lab-public-201-v6",
            "vlan_id": 201,
            "virtual": IPv6Interface("2001:db8:70:201::1/64"),
            "members": tuple(m.model_copy(update={"interface": "vlan201"}) for m in gateway.members),
        }
    )
    fabric = network.fabric.model_copy(
        update={"vlans": (*network.fabric.vlans, vlan), "gateways": (*network.fabric.gateways, gateway)}
    )
    cores = tuple(
        c.model_copy(
            update={"vlan_interfaces": (*c.vlan_interfaces, VlanInterface(name="vlan201", vlan_id=201, mtu=1500))}
        )
        for c in network.cores
    )
    bigger = Network(fabric=fabric, cores=cores, leafs=network.leafs, nodes=network.nodes)
    before = {r.identity for r in render_core(network, network.cores[0])}
    after = {r.identity for r in render_core(bigger, bigger.cores[0])}
    assert after - before == {
        ("interface/vlan", (("name", "vlan201"),)),
        ("interface/vrrp", (("name", "vrrp201-v6"),)),
        ("ipv6/address", (("address", "2001:db8:70:201::1/64"), ("interface", "vrrp201-v6"))),
    }
    assert to_rsc(render_leaf(bigger, bigger.leafs[0])) == to_rsc(render_leaf(network, network.leafs[0]))


def test_the_leafs_carry_the_public_range_as_one_row() -> None:
    network = example_network()
    rows = {
        dict(r.fields)["vlan-ids"]: dict(r.fields)["tagged"]
        for r in render_leaf(network, network.leafs[0])
        if r.path == "interface/bridge/vlan"
    }
    assert rows["200-299"] == "bonding1,bonding11,bonding12,bonding101,bonding102,bonding103"
    assert rows["4000"] == "bonding1,bonding11,bonding12"


def test_leaf_vlans_follow_netbox_tagged_vlans() -> None:
    # A VLAN added to a bond's tagged VLANs in NetBox shows up in the bridge VLAN table, with no code change.
    network = example_network()
    leaf = network.leafs[0]
    bonds = tuple(
        b.model_copy(update={"tagged_vlans": (*b.tagged_vlans, 999)}) if b.name == "bonding101" else b
        for b in leaf.bonds
    )
    peer_link = leaf.peer_link.model_copy(update={"tagged_vlans": (*leaf.peer_link.tagged_vlans, 999)})
    changed = leaf.model_copy(update={"bonds": bonds, "peer_link": peer_link})
    vlans = {
        dict(r.fields)["vlan-ids"]: dict(r.fields)["tagged"]
        for r in render_leaf(network, changed)
        if r.path == "interface/bridge/vlan"
    }
    assert vlans["999"] == "bonding1,bonding101"


def test_rsc_quotes_values_with_spaces_and_dollar() -> None:
    rendered = to_rsc([item("system/script", ("name", "x"), ("source", 'say "$hi"'))])
    assert rendered == '/system script\nadd name=x source="say \\"\\$hi\\"" comment=sharpwire\n'


def test_resource_rejects_missing_key_field() -> None:
    with pytest.raises(ValueError, match="key fields"):
        Resource(path="interface/vlan", fields=(("vlan-id", "10"),))


def test_ordered_rules_are_keyed_by_chain_and_comment_not_position() -> None:
    first = ordered("routing/filter/rule", "ul-out", "reject", 1, ("rule", "reject"))
    moved = ordered("routing/filter/rule", "ul-out", "reject", 5, ("rule", "reject"))
    assert first.identity == ("routing/filter/rule", (("chain", "ul-out"), ("comment", "sharpwire:ul-out:reject")))
    assert first.identity == moved.identity
    assert (first.position, moved.position) == (1, 5)

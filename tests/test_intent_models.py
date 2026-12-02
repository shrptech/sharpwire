"""The model's cross-target validation (docs/03-pipeline-and-validation.md#validation)."""

from ipaddress import IPv4Interface, IPv4Network, IPv6Interface, IPv6Network
from typing import Any

import pytest
from pydantic import ValidationError

from app.intent.models import Core, Gateway, Leaf, Network, VlanInterface
from tests.fixtures.example_network import CORES, FABRIC, LEAFS, NODES, example_network


def _network(**overrides: object) -> Network:
    parts: dict[str, object] = {"fabric": FABRIC, "cores": CORES, "leafs": LEAFS, "nodes": NODES}
    parts.update(overrides)
    return Network.model_validate(parts)


def _rejected(match: str, **overrides: object) -> None:
    with pytest.raises(ValidationError, match=match):
        _network(**overrides)


def _core_a(**update: Any) -> tuple[Core, ...]:
    return (CORES[0].model_copy(update=update), CORES[1])


def _vlan_iface(core: Core, vid: int, **update: Any) -> tuple[VlanInterface, ...]:
    return tuple(v.model_copy(update=update) if v.vlan_id == vid else v for v in core.vlan_interfaces)


def _gateways(index: int, **update: Any) -> tuple[Gateway, ...]:
    return tuple(g.model_copy(update=update) if i == index else g for i, g in enumerate(FABRIC.gateways))


def _fabric(**update: Any) -> Any:
    return FABRIC.model_copy(update=update)


def _bond_vlans(leaf: Leaf, bond_name: str, vlans: tuple[int, ...]) -> Leaf:
    bonds = tuple(b.model_copy(update={"tagged_vlans": vlans}) if b.name == bond_name else b for b in leaf.bonds)
    return leaf.model_copy(update={"bonds": bonds})


def test_example_network_is_valid() -> None:
    network = example_network()
    assert [g.name for g, _ in network.gateways_on(network.cores[0])] == [
        "vlan10-lab-infra-mgmt-v6",
        "vlan200-lab-public-200-v4",
        "vlan200-lab-public-200-v6",
    ]


# --- Cores -----------------------------------------------------------------------------------------------------


def test_a_core_address_on_mgmt_is_rejected() -> None:
    ifaces = _vlan_iface(CORES[0], 10, addresses=(IPv6Interface("2001:db8:100::2/64"),))
    _rejected(
        r"vlan10 has an address of its own on VLAN 10 \(2001:db8:100::2/64\)", cores=_core_a(vlan_interfaces=ifaces)
    )


def test_a_public_address_of_the_cores_own_is_rejected() -> None:
    ifaces = _vlan_iface(CORES[0], 200, addresses=(IPv4Interface("198.51.100.2/26"),))
    _rejected("vlan200 has an address of its own on VLAN 200", cores=_core_a(vlan_interfaces=ifaces))


def test_ipv4_vrrp_needs_a_link_local_source() -> None:
    ifaces = _vlan_iface(CORES[0], 200, addresses=())
    _rejected(r"needs a link-local IPv4 /32 \(in 169.254.0.0/16\)", cores=_core_a(vlan_interfaces=ifaces))


def test_a_link_local_address_must_be_a_32() -> None:
    ifaces = _vlan_iface(CORES[0], 200, addresses=(IPv4Interface("169.254.100.1/24"),))
    _rejected("has an address of its own", cores=_core_a(vlan_interfaces=ifaces))


def test_a_core_needs_an_interface_on_each_gatewayed_vlan() -> None:
    ifaces = tuple(v for v in CORES[0].vlan_interfaces if v.vlan_id != 200)
    _rejected(r"Core core-a has no interface on VLAN 200 \(lab-public-200\)", cores=_core_a(vlan_interfaces=ifaces))


def test_a_loopback_outside_the_loopback_prefix_is_rejected() -> None:
    lo = CORES[0].loopback.model_copy(update={"address": IPv6Interface("2001:db8:fe::1/128")})
    _rejected("loopback 2001:db8:fe::1/128 must be a /128 inside 2001:db8:ff::/64", cores=_core_a(loopback=lo))


def test_the_direct_link_must_reach_the_other_core() -> None:
    port = CORES[0].direct.port.model_copy(update={"far_device": "leaf-a"})
    direct = CORES[0].direct.model_copy(update={"port": port})
    _rejected("direct link sfp-sfpplus4 must be cabled to core-b", cores=_core_a(direct=direct))


def test_core_link_addresses_must_share_a_subnet() -> None:
    direct = CORES[0].direct.model_copy(update={"addresses": (IPv6Interface("2001:db8:10:2::/127"),)})
    _rejected("addresses on the direct link", cores=_core_a(direct=direct))


def test_the_core_bond_carries_mgmt_and_the_core_link() -> None:
    lag = CORES[0].lag.model_copy(update={"tagged_vlans": (10,)})
    _rejected(r"bonding1 must carry VLANs \[10, 4000\], not \[10\]", cores=_core_a(lag=lag))


def test_two_cores_are_needed() -> None:
    _rejected("exactly two cores", cores=CORES[:1])


# --- Gateways --------------------------------------------------------------------------------------------------


def test_equal_priorities_are_rejected() -> None:
    members = tuple(m.model_copy(update={"priority": 100}) for m in FABRIC.gateways[0].members)
    _rejected("gives both cores priority 100", fabric=_fabric(gateways=_gateways(0, members=members)))


def test_a_priority_of_255_is_rejected() -> None:
    members = (FABRIC.gateways[0].members[0].model_copy(update={"priority": 255}), FABRIC.gateways[0].members[1])
    _rejected("priority 255. Use 1-254", fabric=_fabric(gateways=_gateways(0, members=members)))


def test_a_gateway_on_one_core_only_is_rejected() -> None:
    _rejected(
        "must be assigned to each core once",
        fabric=_fabric(gateways=_gateways(0, members=FABRIC.gateways[0].members[:1])),
    )


def test_a_family_with_a_subnet_needs_a_gateway() -> None:
    gateways = tuple(g for g in FABRIC.gateways if not (g.vlan_id == 200 and g.version == 4))
    _rejected("VLAN 200 .* has no IPv4 FHRP group for 198.51.100.0/26", fabric=_fabric(gateways=gateways))


def test_a_virtual_address_outside_the_subnet_is_rejected() -> None:
    _rejected(
        "address 198.51.100.65 isn't inside 198.51.100.0/26",
        fabric=_fabric(gateways=_gateways(1, virtual=IPv4Interface("198.51.100.65/26"))),
    )


def test_a_virtual_address_on_a_device_is_rejected() -> None:
    _rejected(
        "address 2001:db8:100::21 is also assigned to a device",
        fabric=_fabric(gateways=_gateways(0, virtual=IPv6Interface("2001:db8:100::21/64"))),
    )


def test_two_gateways_for_one_family_are_rejected() -> None:
    extra = FABRIC.gateways[1].model_copy(update={"name": "second", "vrid": 3})
    _rejected("VLAN 200 has 2 IPv4 FHRP groups", fabric=_fabric(gateways=(*FABRIC.gateways, extra)))


# --- Public VLANs ------------------------------------------------------------------------------------------------


def test_a_public_vlan_outside_the_group_range_is_rejected() -> None:
    group = FABRIC.public_group.model_copy(update={"first": 201})
    _rejected("Public VLAN 200 is outside the public VLAN group's range 201-299", fabric=_fabric(public_group=group))


def test_the_public_range_must_exclude_mgmt() -> None:
    group = FABRIC.public_group.model_copy(update={"first": 1})
    _rejected("includes the mgmt VLAN 10", fabric=_fabric(public_group=group))


def test_a_public_subnet_outside_the_public_ranges_is_rejected() -> None:
    ranges = (IPv4Network("203.0.113.0/24"), IPv6Network("2001:db8:70::/48"))
    _rejected(
        "Public subnet 198.51.100.0/26 on VLAN 200 isn't inside a public range", fabric=_fabric(public_ranges=ranges)
    )


def test_overlapping_public_subnets_are_rejected() -> None:
    second = FABRIC.vlans[1].model_copy(update={"vlan_id": 201, "name": "lab-public-201"})
    _rejected("overlap", fabric=_fabric(vlans=(*FABRIC.vlans, second)))


# --- Leafs -------------------------------------------------------------------------------------------------------


def test_mlag_id_mismatch_between_leafs_is_rejected() -> None:
    leaf_a, leaf_b = LEAFS
    bonds = tuple(b.model_copy(update={"mlag_id": 99}) if b.name == "bonding101" else b for b in leaf_b.bonds)
    _rejected("same mlag-id", leafs=(leaf_a, leaf_b.model_copy(update={"bonds": bonds})))


def test_a_node_bond_carries_mgmt_only() -> None:
    leafs = tuple(_bond_vlans(leaf, "bonding101", (10, 4000)) for leaf in LEAFS)
    _rejected(r"bonding101 must carry VLANs \[10\], not \[10, 4000\]", leafs=leafs)


def test_a_core_bond_carries_the_core_link() -> None:
    leafs = tuple(_bond_vlans(leaf, "bonding11", (10,)) for leaf in LEAFS)
    _rejected(r"bonding11 must carry VLANs \[10, 4000\]", leafs=leafs)


def test_the_peer_link_carries_mgmt_and_the_core_link() -> None:
    leaf_a, leaf_b = LEAFS
    short = leaf_a.peer_link.model_copy(update={"tagged_vlans": (10,)})
    _rejected(
        r"peer-link bonding1 must carry VLANs \[10, 4000\]",
        leafs=(leaf_a.model_copy(update={"peer_link": short}), leaf_b),
    )


def test_port_l2mtu_must_fit_a_tagged_frame() -> None:
    leaf_a, leaf_b = LEAFS
    small = leaf_a.peer_link.members[0].model_copy(update={"l2mtu": 9216})
    peer_link = leaf_a.peer_link.model_copy(update={"members": (small, leaf_a.peer_link.members[1])})
    _rejected("needs l2mtu of at least 9220", leafs=(leaf_a.model_copy(update={"peer_link": peer_link}), leaf_b))


def test_every_problem_is_its_own_line() -> None:
    ifaces = _vlan_iface(CORES[0], 10, addresses=(IPv6Interface("2001:db8:100::2/64"),))
    group = FABRIC.public_group.model_copy(update={"first": 201})
    with pytest.raises(ValidationError) as exc:
        _network(cores=_core_a(vlan_interfaces=ifaces), fabric=_fabric(public_group=group))
    lines = str(exc.value.errors()[0]["msg"]).splitlines()
    assert any("vlan10 has an address" in line for line in lines)
    assert any("outside the public VLAN group's range" in line for line in lines)


# --- Rules added after the branch review -------------------------------------------------------------------------


def test_each_leaf_needs_a_bond_to_each_core() -> None:
    leafs = tuple(
        leaf.model_copy(update={"bonds": tuple(b for b in leaf.bonds if b.name != "bonding11")}) for leaf in LEAFS
    )
    _rejected("Leaf leaf-a needs exactly one bond to core-a; it has none", leafs=leafs)


def test_a_core_bond_must_reach_both_leafs() -> None:
    lag = CORES[0].lag.model_copy(update={"members": CORES[0].lag.members[:1]})
    _rejected("must have a member cabled to each leaf .* it reaches leaf-a", cores=_core_a(lag=lag))


def test_a_virtual_address_needs_the_subnets_mask() -> None:
    _rejected(
        r"address 198.51.100.1/32 must have the subnet's mask: 198.51.100.1/26",
        fabric=_fabric(gateways=_gateways(1, virtual=IPv4Interface("198.51.100.1/32"))),
    )


def test_a_leaf_needs_an_active_mgmt_address() -> None:
    leaf_a, leaf_b = LEAFS
    mgmt = leaf_a.mgmt.model_copy(update={"addresses": ()})
    _rejected("vlan10 needs an active IPv6 address", leafs=(leaf_a.model_copy(update={"mgmt": mgmt}), leaf_b))


def test_mlag_ids_are_unique_on_a_leaf() -> None:
    leafs = tuple(
        leaf.model_copy(
            update={
                "bonds": tuple(
                    b.model_copy(update={"mlag_id": 101}) if b.name == "bonding102" else b for b in leaf.bonds
                )
            }
        )
        for leaf in LEAFS
    )
    _rejected("uses mlag-id 101 on 2 bonds", leafs=leafs)


def test_mtus_fit_their_bond_and_l2mtu() -> None:
    ifaces = _vlan_iface(CORES[0], 200, mtu=9999)
    _rejected("vlan200 has MTU 9999, larger than its bond's 9216", cores=_core_a(vlan_interfaces=ifaces))
    port = CORES[0].direct.port.model_copy(update={"l2mtu": 1500})
    _rejected(
        "port sfp-sfpplus4 needs l2mtu of at least 9220",
        cores=_core_a(direct=CORES[0].direct.model_copy(update={"port": port})),
    )


def test_a_core_address_on_a_public_vlan_without_a_subnet_is_rejected() -> None:
    bare = FABRIC.vlans[1].model_copy(update={"vlan_id": 201, "name": "lab-public-201", "prefixes": ()})
    ifaces = (
        *CORES[0].vlan_interfaces,
        VlanInterface(name="vlan201", vlan_id=201, addresses=(IPv4Interface("203.0.113.1/24"),)),
    )
    _rejected(
        "vlan201 has an address of its own on VLAN 201, which has no subnet",
        fabric=_fabric(vlans=(*FABRIC.vlans, bare)),
        cores=_core_a(vlan_interfaces=ifaces),
    )

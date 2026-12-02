"""The network doc's example network (docs/network/proxmox-evpn-ipv6-underlay.md), phase 1: three nodes.

Shaped like NetBox data: interfaces with their MTUs, LAG members, tagged VLANs, and IP addresses with masks.
Values come from the doc's addressing plan and Appendix A. The cores' own mgmt addresses aren't in the doc; this
fixture picks ::2/::3.

It's also what the intent builder must produce from the NetBox snapshot of the same network
(tests/fixtures/netbox/example_network.json), so it's in the builder's canonical order: interfaces by name,
VLANs by ID, IPv6 addresses first.
"""

from ipaddress import IPv4Address, IPv4Interface, IPv4Network, IPv6Interface, IPv6Network

from app.intent.models import (
    Core,
    Fabric,
    Lag,
    Leaf,
    Network,
    Node,
    Port,
    PublicHandoff,
    PublicRange,
    UnderlayVlan,
    VlanInterface,
)

MGMT, UL_A, UL_B, PUB = 10, 101, 102, 300
FABRIC_VLANS = (MGMT, UL_A, UL_B, PUB)


def v6(address: str) -> IPv6Interface:
    return IPv6Interface(address)


def sfp(n: int, far_device: str, far_port: str) -> Port:
    return Port(name=f"sfp-sfpplus{n}", mtu=9216, l2mtu=9500, far_device=far_device, far_port=far_port)


FABRIC = Fabric(
    overlay_asn=65000,
    vlan_names=((MGMT, "mgmt"), (UL_A, "underlay-a"), (UL_B, "underlay-b"), (PUB, "public-handoff")),
    mgmt_vlan_id=MGMT,
    vtep_prefix=IPv6Network("2001:db8:ffff::/64"),
    underlay=(
        UnderlayVlan(vlan_id=UL_A, prefix=IPv6Network("2001:db8:101::/64")),
        UnderlayVlan(vlan_id=UL_B, prefix=IPv6Network("2001:db8:102::/64")),
    ),
    handoff=PublicHandoff(
        vlan_id=PUB,
        prefix4=IPv4Network("10.250.0.0/24"),
        prefix6=IPv6Network("2001:db8:250::/64"),
        asn=4200000100,
        public_ranges=(
            PublicRange(prefix=IPv4Network("198.51.100.0/24"), max_len=28),
            PublicRange(prefix=IPv6Network("2001:db8:70::/48"), max_len=64),
        ),
    ),
)


def node(i: int) -> Node:
    return Node(
        name=f"pve{i}",
        managed=True,
        asn=4200000010 + i,
        router_id=IPv4Address(f"10.255.0.{10 + i}"),
        loopback=v6(f"2001:db8:ffff::{10 + i}/128"),
        vlan_interfaces=(
            VlanInterface(name=f"bond0.{MGMT}", vlan_id=MGMT, mtu=1500, addresses=(v6(f"2001:db8:100::{10 + i}/64"),)),
            VlanInterface(name=f"bond0.{UL_A}", vlan_id=UL_A, mtu=9216, addresses=(v6(f"2001:db8:101::{10 + i}/64"),)),
            VlanInterface(name=f"bond0.{UL_B}", vlan_id=UL_B, mtu=9216, addresses=(v6(f"2001:db8:102::{10 + i}/64"),)),
            VlanInterface(
                name=f"bond0.{PUB}",
                vlan_id=PUB,
                mtu=9216,
                addresses=(v6(f"2001:db8:250::{10 + i}/64"), IPv4Interface(f"10.250.0.{10 + i}/24")),
            ),
        ),
    )


NODES = tuple(node(i) for i in (1, 2, 3))


def core(name: str, asn: int, router_id: str, mgmt: str, underlay: tuple[int, str], pub4: str, pub6: str) -> Core:
    ul_vlan, ul_address = underlay
    leaf_port = 13 if name == "core-a" else 14
    ports = (sfp(1, "leaf-a", f"sfp-sfpplus{leaf_port}"), sfp(2, "leaf-b", f"sfp-sfpplus{leaf_port}"))
    return Core(
        name=name,
        managed=True,
        asn=asn,
        router_id=IPv4Address(router_id),
        lag=Lag(name="bond-leafs", members=ports, mtu=9216, tagged_vlans=(MGMT, ul_vlan, PUB)),
        vlan_interfaces=(
            VlanInterface(name=f"vlan{MGMT}", vlan_id=MGMT, mtu=1500, addresses=(v6(mgmt),)),
            VlanInterface(name=f"vlan{ul_vlan}", vlan_id=ul_vlan, mtu=9216, addresses=(v6(ul_address),)),
            VlanInterface(name=f"vlan{PUB}", vlan_id=PUB, mtu=9216, addresses=(v6(pub6), IPv4Interface(pub4))),
        ),
    )


CORES = (
    core(
        "core-a", 4200000001, "10.255.255.1", "2001:db8:100::2/64", (UL_A, "2001:db8:101::1/64"),
        "10.250.0.1/24", "2001:db8:250::1/64",
    ),
    core(
        "core-b", 4200000002, "10.255.255.2", "2001:db8:100::3/64", (UL_B, "2001:db8:102::1/64"),
        "10.250.0.2/24", "2001:db8:250::2/64",
    ),
)  # fmt: skip


def leaf_bonds(leaf: str) -> tuple[Lag, ...]:
    nic = 1 if leaf == "a" else 2

    def bond(name: str, peer: str, port: int, mlag_id: int, vlans: tuple[int, ...]) -> Lag:
        # NetBox describes the node bonds only (`<device>-<bond>`), so the goldens cover rows with and without one.
        is_node = peer.startswith("pve")
        text = f"{peer}-bond0" if is_node else ""
        far_port = f"eno{nic}" if is_node else f"sfp-sfpplus{nic}"
        return Lag(
            name=name,
            members=(sfp(port, peer, far_port),),
            mtu=9216,
            peer=peer,
            mlag_id=mlag_id,
            tagged_vlans=vlans,
            description=text,
        )

    return (
        bond("bond-coreA", "core-a", 13, 21, (MGMT, UL_A, PUB)),
        bond("bond-coreB", "core-b", 14, 22, (MGMT, UL_B, PUB)),
        *(bond(f"bond-pve{i}", f"pve{i}", i, 10 + i, FABRIC_VLANS) for i in (1, 2, 3)),
    )


LEAFS = tuple(
    Leaf(
        name=f"leaf-{x}",
        managed=True,
        bridge="bridge",
        peer_link=Lag(
            name="peer-link",
            members=(sfp(15, f"leaf-{other}", "sfp-sfpplus15"), sfp(16, f"leaf-{other}", "sfp-sfpplus16")),
            mtu=9216,
            peer=f"leaf-{other}",
            tagged_vlans=FABRIC_VLANS,
        ),
        bonds=leaf_bonds(x),
        mgmt=VlanInterface(name="mgmt", vlan_id=MGMT, addresses=(v6(f"2001:db8:100::{suffix}/64"),)),
    )
    for x, other, suffix in (("a", "b", "f1"), ("b", "a", "f2"))
)


def example_network() -> Network:
    return Network(fabric=FABRIC, cores=CORES, leafs=LEAFS, nodes=NODES)

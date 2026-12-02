"""The network doc's example network (docs/network/public-vlan-vrrp.md): two cores, the leaf pair, three nodes.

Shaped like NetBox data: interfaces with their MTUs, LAG members, tagged VLANs, and IP addresses with masks.
Values come from the doc's addressing plan and Steps 1 and 2. Names follow the site standard
(docs/10-site-standard.md) for the site `lab`; the devices keep the doc's core A and B, leaf A and B.

It's also what the intent builder must produce from the NetBox snapshot of the same network
(tests/fixtures/netbox/example_network.json, seeded by netbox-plugin/testing/seed_example_network.py), so it's in
the builder's canonical order: interfaces by name, VLANs by ID, IPv6 first.
"""

from ipaddress import IPv4Address, IPv4Interface, IPv4Network, IPv6Interface, IPv6Network

from app.intent.models import (
    Core,
    DirectLink,
    Fabric,
    FabricVlan,
    Gateway,
    GatewayMember,
    Lag,
    Leaf,
    Loopback,
    Network,
    Node,
    Port,
    PublicGroup,
    VlanInterface,
)

MGMT, LINK, PUB = 10, 4000, 200
MGMT_NAME, LINK_NAME, PUB_NAME = "lab-infra-mgmt", "lab-infra-link-core-a-core-b", "lab-public-200"


def v6(address: str) -> IPv6Interface:
    return IPv6Interface(address)


def gateway(vid: int, name: str, vrid: int, virtual: IPv4Interface | IPv6Interface) -> Gateway:
    members = tuple(
        GatewayMember(device=c, interface=f"vlan{vid}", priority=p) for c, p in (("core-a", 200), ("core-b", 100))
    )
    return Gateway(
        name=f"vlan{vid}-{name}-v{virtual.version}", vlan_id=vid, vrid=vrid, virtual=virtual, members=members
    )


FABRIC = Fabric(
    mgmt_vlan_id=MGMT,
    core_link_vlan_id=LINK,
    vlans=(
        FabricVlan(vlan_id=MGMT, name=MGMT_NAME, role="mgmt", prefixes=(IPv6Network("2001:db8:100::/64"),)),
        FabricVlan(
            vlan_id=PUB,
            name=PUB_NAME,
            role="public",
            prefixes=(IPv6Network("2001:db8:70:200::/64"), IPv4Network("198.51.100.0/26")),
        ),
        FabricVlan(vlan_id=LINK, name=LINK_NAME, role="core-link", prefixes=(IPv6Network("2001:db8:10::/64"),)),
    ),
    public_group=PublicGroup(name="lab-public", first=200, last=299),
    public_ranges=(IPv4Network("198.51.100.0/24"), IPv6Network("2001:db8:70::/48")),
    loopback_prefix=IPv6Network("2001:db8:ff::/64"),
    public_addresses_in_use=(IPv4Address("198.51.100.10"),),
    gateways=(
        gateway(MGMT, MGMT_NAME, 10, v6("2001:db8:100::1/64")),
        gateway(PUB, PUB_NAME, 1, IPv4Interface("198.51.100.1/26")),
        gateway(PUB, PUB_NAME, 2, v6("2001:db8:70:200::1/64")),
    ),
)


def sfp(n: int, far_device: str = "", far_port: str = "") -> Port:
    return Port(name=f"sfp-sfpplus{n}", mtu=9216, l2mtu=9500, far_device=far_device, far_port=far_port)


def core(name: str, n: int, leaf_port: int) -> Core:
    other = "core-b" if name == "core-a" else "core-a"
    return Core(
        name=name,
        managed=True,
        lag=Lag(
            name="bonding1",
            members=(sfp(1, "leaf-a", f"sfp-sfpplus{leaf_port}"), sfp(2, "leaf-b", f"sfp-sfpplus{leaf_port}")),
            mtu=9216,
            peer=None,
            tagged_vlans=(MGMT, LINK),
            description="lab-leaf1-leaf2",
        ),
        bridge="bridge1",
        bridge_description="bridge",
        loopback=Loopback(interface="lo", address=v6(f"2001:db8:ff::{n + 1}/128"), description=f"{name}-loopback"),
        direct=DirectLink(
            port=sfp(4, other, "sfp-sfpplus4").model_copy(update={"description": LINK_NAME + "-direct"}),
            addresses=(v6(f"2001:db8:10:1::{n}/127"),),
            description=LINK_NAME + "-direct",
        ),
        vlan_interfaces=(
            VlanInterface(name="vlan10", vlan_id=MGMT, mtu=1500, description=MGMT_NAME),
            VlanInterface(
                name="vlan200",
                vlan_id=PUB,
                mtu=1500,
                addresses=(IPv4Interface(f"169.254.100.{n + 1}/32"),),
                description=PUB_NAME,
            ),
            VlanInterface(
                name="vlan4000", vlan_id=LINK, mtu=9216, addresses=(v6(f"2001:db8:10::{n}/127"),), description=LINK_NAME
            ),
        ),
    )


CORES = (core("core-a", 0, 13), core("core-b", 1, 14))


def node(i: int) -> Node:
    return Node(name=f"pve{i}", managed=True)


NODES = tuple(node(i) for i in (1, 2, 3))


def leaf_bonds(leaf: str) -> tuple[Lag, ...]:
    nic = 0 if leaf == "a" else 1

    def bond(name: str, peer: str, port: int, mlag_id: int, vlans: tuple[int, ...], text: str) -> Lag:
        # NetBox describes some bonds only, so the goldens cover rows with and without a description.
        far_port = f"nic{nic}" if peer.startswith("pve") else "sfp-sfpplus" + ("1" if leaf == "a" else "2")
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
        bond("bonding11", "core-a", 13, 11, (MGMT, LINK), "core-a-bonding1"),
        bond("bonding12", "core-b", 14, 12, (MGMT, LINK), ""),
        *(bond(f"bonding10{i}", f"pve{i}", i, 100 + i, (MGMT,), f"pve{i}-bond0") for i in (1, 2, 3)),
    )


LEAFS = tuple(
    Leaf(
        name=f"leaf-{x}",
        managed=True,
        bridge="bridge1",
        bridge_description="bridge",
        peer_link=Lag(
            name="bonding1",
            members=(sfp(15, f"leaf-{other}", "sfp-sfpplus15"), sfp(16, f"leaf-{other}", "sfp-sfpplus16")),
            mtu=9216,
            peer=f"leaf-{other}",
            tagged_vlans=(MGMT, LINK),
            description=f"leaf-{other}-bonding1",
        ),
        bonds=leaf_bonds(x),
        mgmt=VlanInterface(
            name="vlan10", vlan_id=MGMT, addresses=(v6(f"2001:db8:100::{host}/64"),), description=MGMT_NAME
        ),
    )
    for x, other, host in (("a", "b", 21), ("b", "a", 22))
)


def example_network() -> Network:
    return Network(fabric=FABRIC, cores=CORES, leafs=LEAFS, nodes=NODES)

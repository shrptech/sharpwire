"""Render the desired RouterOS state for cores and leafs from the intent model.

Values (names, MTUs, VLANs, addresses, priorities) come from the intent, which comes from NetBox. The fixed shapes
below are the named rules listed in docs/02-intent-model.md ("Rules"); change one there and here together.

v1 scope (docs/04-drivers.md): sharpwire owns exactly the rows rendered here. Upstream and core-to-core BGP (until
build step 6), the firewall and system services are hand-configured and never touched.
"""

from ipaddress import IPv6Interface

from app.drivers.routeros.resources import Resource, baseline, item
from app.intent.models import Address, Core, Gateway, GatewayMember, Lag, Leaf, Network, Port, VlanInterface

# Named rules (docs/02-intent-model.md, "Rules").
LACP = (("mode", "802.3ad"), ("lacp-rate", "1sec"))
BOND_HASH = ("transmit-hash-policy", "layer-3-and-4")
TAGGED_ONLY = ("frame-types", "admit-only-vlan-tagged")
CORE_BRIDGE_VLANS = "1-4094"
VRRP = (("version", "3"), ("interval", "1s"), ("preemption-mode", "no"))


def vrrp_name(gateway: Gateway) -> str:
    """Rule: `vrrp<vid>-v4` or `vrrp<vid>-v6`, by the family of the group's virtual address."""
    return f"vrrp{gateway.vlan_id}-v{gateway.version}"


def port_comment(p: Port) -> str:
    """Rule: a port's comment is the far end of its cable, `<device>-<port>`; without a cable, its NetBox
    description, or nothing (docs/10-site-standard.md). Ports carry no ownership marker: this text is derived.
    """
    return f"{p.far_device}-{p.far_port}" if p.far_device else p.description


def _ports(ports: tuple[Port, ...]) -> list[Resource]:
    return [
        baseline(
            "interface/ethernet",
            ("name", p.name),
            ("l2mtu", str(p.l2mtu)),
            ("mtu", str(p.mtu)),
            ("comment", port_comment(p)),
            # Rule: a port NetBox has disabled is disabled; an enabled one is wanted at the default, enabled.
            *((("disabled", "yes"),) if not p.enabled else ()),
        )
        for p in ports
    ]


def _bond(lag: Lag) -> Resource:
    fields: list[tuple[str, str]] = [
        ("name", lag.name),
        ("slaves", ",".join(p.name for p in lag.members)),
        *LACP,
        BOND_HASH,
    ]
    if lag.mlag_id is not None:
        fields.append(("mlag-id", str(lag.mlag_id)))
    fields.append(("mtu", str(lag.mtu)))
    return item("interface/bonding", *fields, text=lag.description)


def _vlan_interface(iface: VlanInterface, parent: str) -> Resource:
    fields = [("name", iface.name), ("interface", parent), ("vlan-id", str(iface.vlan_id))]
    if iface.mtu is not None:
        fields.append(("mtu", str(iface.mtu)))
    return item("interface/vlan", *fields, text=iface.description)


def _address(address: Address, interface: str, text: str) -> Resource:
    key = ("address", "interface")
    if isinstance(address, IPv6Interface):
        return item(
            "ipv6/address", ("address", str(address)), ("interface", interface), ("advertise", "no"), key=key, text=text
        )
    return item("ip/address", ("address", str(address)), ("interface", interface), key=key, text=text)


def _addresses(ifaces: list[VlanInterface]) -> list[Resource]:
    return [_address(a, i.name, i.description) for i in ifaces for a in i.addresses]


def _vrrp(gateway: Gateway, member: GatewayMember) -> Resource:
    return item(
        "interface/vrrp",
        ("name", vrrp_name(gateway)),
        ("interface", member.interface),
        ("vrid", str(gateway.vrid)),
        *VRRP[:1],
        ("v3-protocol", f"ipv{gateway.version}"),
        ("priority", str(member.priority)),
        *VRRP[1:],
        text=gateway.name,
    )


def render_core(network: Network, core: Core) -> list[Resource]:
    ifaces = sorted(core.vlan_interfaces, key=lambda v: v.vlan_id)
    gateways = network.gateways_on(core)

    out = _ports((*core.lag.members, core.direct.port))
    out.append(_bond(core.lag))
    # Rule: the core bridge filters VLANs and admits tagged frames only; the bond is its only port, and one bridge
    # VLAN row carries every VLAN, tagged on the bridge and the bond.
    out.append(
        item(
            "interface/bridge",
            ("name", core.bridge),
            ("vlan-filtering", "yes"),
            TAGGED_ONLY,
            text=core.bridge_description,
        )
    )
    out.append(
        item(
            "interface/bridge/port",
            ("bridge", core.bridge),
            ("interface", core.lag.name),
            TAGGED_ONLY,
            key=("bridge", "interface"),
            text=core.lag.description,
        )
    )
    out.append(
        item(
            "interface/bridge/vlan",
            ("bridge", core.bridge),
            ("vlan-ids", CORE_BRIDGE_VLANS),
            ("tagged", f"{core.bridge},{core.lag.name}"),
            key=("bridge", "vlan-ids"),
            text=core.bridge_description,
        )
    )
    out += [_vlan_interface(i, core.bridge) for i in ifaces]
    out += [_vrrp(g, m) for g, m in gateways]

    lo = core.loopback
    addresses = [
        _address(lo.address, lo.interface, lo.description),
        *(_address(a, core.direct.port.name, core.direct.description) for a in core.direct.addresses),
        *_addresses(ifaces),
        # Rule: the virtual address carries the subnet's mask, so the master has the route onto the VLAN.
        *(_address(g.virtual, vrrp_name(g), g.name) for g, _ in gateways),
    ]
    # IPv6 first, as the network doc lists them.
    out += [r for r in addresses if r.path == "ipv6/address"] + [r for r in addresses if r.path == "ip/address"]
    return out


def render_leaf(network: Network, leaf: Leaf) -> list[Resource]:
    lags = (leaf.peer_link, *leaf.bonds)
    out = _ports(tuple(p for lag in lags for p in lag.members))
    out += [_bond(lag) for lag in lags]

    # RouterOS 7.25 has no /interface/bridge/mlag menu: MLAG is set on the bridge itself (checked on a CRS317, 7.25.2).
    out.append(
        item(
            "interface/bridge",
            ("name", leaf.bridge),
            ("vlan-filtering", "yes"),
            ("mlag-peer-port", leaf.peer_link.name),
            text=leaf.bridge_description,
        )
    )

    port_key = ("bridge", "interface")
    out.append(
        item(
            "interface/bridge/port",
            ("bridge", leaf.bridge),
            ("interface", leaf.peer_link.name),
            TAGGED_ONLY,
            key=port_key,
            text=leaf.peer_link.description,
        )
    )
    for bond in leaf.bonds:
        # Rule: every bridge port admits tagged frames only, the peer-link included.
        out.append(
            item(
                "interface/bridge/port",
                ("bridge", leaf.bridge),
                ("interface", bond.name),
                TAGGED_ONLY,
                key=port_key,
                text=bond.description,
            )
        )

    # Bridge VLANs come straight from the LAGs' tagged VLANs in NetBox. The bridge itself is tagged only where the
    # leaf has its own VLAN interface (mgmt).
    vlan_ids = sorted({v for lag in lags for v in lag.tagged_vlans})
    for vlan_id in vlan_ids:
        cpu = [leaf.bridge] if vlan_id == leaf.mgmt.vlan_id else []
        tagged = [*cpu, *(lag.name for lag in lags if vlan_id in lag.tagged_vlans)]
        out.append(
            item(
                "interface/bridge/vlan",
                ("bridge", leaf.bridge),
                ("vlan-ids", str(vlan_id)),
                ("tagged", ",".join(tagged)),
                key=("bridge", "vlan-ids"),
                text=network.fabric.vlan_name(vlan_id),
            )
        )

    # Rule: the whole public range is one row, tagged on the peer-link and every bond.
    group = network.fabric.public_group
    out.append(
        item(
            "interface/bridge/vlan",
            ("bridge", leaf.bridge),
            ("vlan-ids", f"{group.first}-{group.last}"),
            ("tagged", ",".join(lag.name for lag in lags)),
            key=("bridge", "vlan-ids"),
            text=group.name,
        )
    )

    out.append(_vlan_interface(leaf.mgmt, leaf.bridge))
    out += _addresses([leaf.mgmt])
    return out

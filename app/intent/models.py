"""The vendor-neutral intent model for phase 1: public VLANs with VRRP gateways on two cores.

Every value here comes from NetBox: the intent builder reads it, and tests build it from fixtures shaped like NetBox
data. docs/02-intent-model.md maps each field to its NetBox object. Nothing in this module invents network values;
the only rules here are validation rules (docs/03-pipeline-and-validation.md).

Addresses are NetBox IP addresses with their mask, assigned to interfaces. An interface's IPv4 and IPv6 addresses
are independent, and nothing is derived from a shared host number.
"""

from collections import Counter
from ipaddress import IPv4Address, IPv4Interface, IPv4Network, IPv6Address, IPv6Interface, IPv6Network
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, model_validator

type Prefix = IPv4Network | IPv6Network
type Address = IPv4Interface | IPv6Interface

# Validation rule: IPv4 VRRP on RouterOS 7.25 needs an address of the router's own on the VLAN interface, and a
# link-local /32 is enough (spikes/routeros/FINDINGS.md, 2026-12-02). It gives the backup no route onto the VLAN.
VRRP_SOURCE4 = IPv4Network("169.254.0.0/16")


def is_vrrp_source(address: Address) -> bool:
    return isinstance(address, IPv4Interface) and address.network.prefixlen == 32 and address.ip in VRRP_SOURCE4


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


def inside(a: Prefix, b: Prefix) -> bool:
    if isinstance(a, IPv4Network) and isinstance(b, IPv4Network):
        return a.subnet_of(b)
    if isinstance(a, IPv6Network) and isinstance(b, IPv6Network):
        return a.subnet_of(b)
    return False


# --- Fabric-wide intent: VLANs, prefixes and gateways, found in NetBox by role or tag -----------------------------


class FabricVlan(_Frozen):
    """A NetBox VLAN tagged sharpwire-managed, by role, with its active prefixes (at most one per family)."""

    vlan_id: int
    name: str
    role: Literal["mgmt", "core-link", "public"]
    prefixes: tuple[Prefix, ...] = ()

    def prefix(self, version: int) -> Prefix | None:
        return next((p for p in self.prefixes if p.version == version), None)


class PublicGroup(_Frozen):
    """The NetBox VLAN group tagged sharpwire-managed: the public VLAN range the leafs carry as one row."""

    name: str
    first: int
    last: int


class GatewayMember(_Frozen):
    """An FHRP group assignment: a core's VLAN interface and its VRRP priority."""

    device: str
    interface: str
    priority: int


class Gateway(_Frozen):
    """A NetBox FHRP group: VRRPv3 for one VLAN and one address family.

    The VRID is the group ID, `virtual` its one IP address with NetBox's mask, `name` the group's name (the VRRP
    interface's comment). `vlan_id` is the VLAN of the interfaces it's assigned to.
    """

    name: str
    vlan_id: int
    vrid: int
    virtual: Address
    members: tuple[GatewayMember, ...]

    @property
    def version(self) -> int:
        return self.virtual.version

    def member(self, device: str) -> GatewayMember | None:
        return next((m for m in self.members if m.device == device), None)


class Fabric(_Frozen):
    mgmt_vlan_id: int
    core_link_vlan_id: int
    vlans: tuple[FabricVlan, ...]
    public_group: PublicGroup
    # NetBox prefixes with role `public`: the aggregates the public subnets come from.
    public_ranges: tuple[Prefix, ...]
    # The NetBox prefix with role `loopback`.
    loopback_prefix: IPv6Network
    gateways: tuple[Gateway, ...]
    # Every address NetBox has in the public ranges, other than the gateways' virtual ones: VMs, reservations.
    public_addresses_in_use: tuple[IPv4Address | IPv6Address, ...] = ()

    @property
    def vlan_by_id(self) -> dict[int, FabricVlan]:
        return {v.vlan_id: v for v in self.vlans}

    def vlan_name(self, vlan_id: int) -> str:
        vlan = self.vlan_by_id.get(vlan_id)
        return vlan.name if vlan else ""

    @property
    def public_vlans(self) -> tuple[FabricVlan, ...]:
        return tuple(v for v in self.vlans if v.role == "public")

    @property
    def gatewayed_vlans(self) -> tuple[FabricVlan, ...]:
        """The VLANs the cores are the gateway for: mgmt and every public VLAN."""
        return tuple(v for v in self.vlans if v.role in ("mgmt", "public"))


# --- Device interfaces, as NetBox models them --------------------------------------------------------------------


class Port(_Frozen):
    """A physical interface: NetBox `mtu`, `enabled`, the `l2mtu` custom field and the description.

    `far_device` and `far_port` are the other end of its cable, empty when there isn't exactly one.
    """

    name: str
    mtu: int
    l2mtu: int
    description: str = ""
    far_device: str = ""
    far_port: str = ""
    # NetBox's `enabled`: a port disabled in NetBox is disabled on the device.
    enabled: bool = True


class Lag(_Frozen):
    """A NetBox LAG interface with its member ports.

    `peer` is the device at the other end of the members' cables. `mlag_id` is a custom field, set on MLAG bonds
    only. `tagged_vlans` are the LAG's 802.1Q tagged VLANs (the public range isn't listed: it's a rule).
    """

    name: str
    members: tuple[Port, ...]
    mtu: int
    peer: str | None = None
    mlag_id: int | None = None
    tagged_vlans: tuple[int, ...] = ()
    description: str = ""


class VlanInterface(_Frozen):
    """A NetBox virtual interface on a VLAN, with its assigned addresses."""

    name: str
    vlan_id: int
    mtu: int | None = None
    addresses: tuple[Address, ...] = ()
    description: str = ""

    @model_validator(mode="after")
    def _one_address_per_family(self) -> Self:
        for version, count in Counter(a.version for a in self.addresses).items():
            if count > 1:
                raise ValueError(f"{self.name} has {count} IPv{version} addresses; it can have one.")
        return self

    def address(self, version: int) -> Address | None:
        return next((a for a in self.addresses if a.version == version), None)


class Loopback(_Frozen):
    """A core's loopback: the IPv6 /128 with role `loopback` on `lo`, the device's primary IPv6."""

    interface: str
    address: IPv6Interface
    description: str = ""


class DirectLink(_Frozen):
    """A core's port cabled to the other core, with its addresses: the first core link."""

    port: Port
    addresses: tuple[Address, ...]
    description: str = ""


# --- Devices ----------------------------------------------------------------------------------------------------


class Node(_Frozen):
    """A Proxmox node, as the leafs see it: the far end of a bond.

    `managed` (the `sharpwire_managed` custom field) says whether sharpwire may change the device. Every active
    device is in the model either way.
    """

    name: str
    managed: bool


class Core(_Frozen):
    """A CCR2116 core: a bond to the leafs under a bridge, VLAN interfaces on the bridge, a loopback, a direct link."""

    name: str
    managed: bool
    lag: Lag
    bridge: str
    bridge_description: str = ""
    loopback: Loopback
    direct: DirectLink
    vlan_interfaces: tuple[VlanInterface, ...]

    def vlan_interface(self, vlan_id: int) -> VlanInterface | None:
        return next((v for v in self.vlan_interfaces if v.vlan_id == vlan_id), None)


class Leaf(_Frozen):
    """A CRS317 leaf in the MLAG pair: L2 only, apart from its mgmt interface on the bridge."""

    name: str
    managed: bool
    bridge: str
    peer_link: Lag
    bonds: tuple[Lag, ...]
    mgmt: VlanInterface
    bridge_description: str = ""


class Network(_Frozen):
    """The whole phase-1 network. Cross-target rules live here (docs/03-pipeline-and-validation.md)."""

    fabric: Fabric
    cores: tuple[Core, ...]
    leafs: tuple[Leaf, ...]
    nodes: tuple[Node, ...]

    @property
    def node_by_name(self) -> dict[str, Node]:
        return {n.name: n for n in self.nodes}

    @property
    def core_by_name(self) -> dict[str, Core]:
        return {c.name: c for c in self.cores}

    def gateways_on(self, core: Core) -> list[tuple[Gateway, GatewayMember]]:
        """The core's VRRP memberships, by VLAN and then family (IPv4 first, as RouterOS lists them)."""
        out = [(g, m) for g in self.fabric.gateways if (m := g.member(core.name)) is not None]
        return sorted(out, key=lambda gm: (gm[0].vlan_id, gm[0].version))

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        errors = [
            *self._vlan_errors(),
            *self._core_errors(),
            *self._gateway_errors(),
            *self._address_errors(),
            *self._leaf_errors(),
        ]
        if errors:
            # One problem per line, so callers can list them (app/intent/builder.py).
            raise ValueError("\n".join(errors))
        return self

    def _vlan_errors(self) -> list[str]:
        """The public VLAN group, the public subnets and the public ranges, which stay clear of the infra prefixes."""
        f = self.fabric
        g = f.public_group
        errors: list[str] = []
        for vid, what in ((f.mgmt_vlan_id, "mgmt"), (f.core_link_vlan_id, "core link")):
            if g.first <= vid <= g.last:
                errors.append(f"The public VLAN group {g.name} ({g.first}-{g.last}) includes the {what} VLAN {vid}.")
        subnets: list[tuple[FabricVlan, Prefix]] = []
        for v in f.public_vlans:
            if not g.first <= v.vlan_id <= g.last:
                errors.append(f"Public VLAN {v.vlan_id} is outside the public VLAN group's range {g.first}-{g.last}.")
            subnets += [(v, p) for p in v.prefixes]
        for v, p in subnets:
            if not any(inside(p, r) for r in f.public_ranges):
                errors.append(f"Public subnet {p} on VLAN {v.vlan_id} isn't inside a public range.")
        for i, (va, a) in enumerate(subnets):
            for vb, b in subnets[i + 1 :]:
                if a.overlaps(b):
                    errors.append(f"Public subnets {a} (VLAN {va.vlan_id}) and {b} (VLAN {vb.vlan_id}) overlap.")
        # A public prefix that covers an infra one would put mgmt or the core links on a VLAN the VMs are on.
        infra: dict[Prefix, str] = {f.loopback_prefix: "the loopback prefix"}
        for vid, what in ((f.mgmt_vlan_id, "the mgmt subnet"), (f.core_link_vlan_id, "the core link subnet")):
            vlan = f.vlan_by_id.get(vid)
            infra.update(dict.fromkeys(vlan.prefixes if vlan else (), what))
        infra.update({a.network: "the cores' direct link" for c in self.cores for a in c.direct.addresses})
        public = [
            *((f"Public range {r}", r) for r in f.public_ranges),
            *((f"Public subnet {p} on VLAN {v.vlan_id}", p) for v, p in subnets),
        ]
        for label, p in public:
            for other, what in infra.items():
                if p.overlaps(other):
                    errors.append(f"{label} overlaps {what} {other}.")
        return errors

    def _core_errors(self) -> list[str]:
        """What the core renderer needs: an interface on every gatewayed VLAN and the core link, a loopback,
        a direct link to the other core, and no address of its own where VRRP is the gateway, apart from the
        link-local /32 IPv4 VRRP needs."""
        f = self.fabric
        errors: list[str] = []
        if len(self.cores) != 2:
            errors.append(f"The network needs exactly two cores; it has {len(self.cores) or 'none'}.")
        needed = [v for v in f.gatewayed_vlans if v.role == "mgmt" or v.prefixes]
        for c in self.cores:
            for vid, count in Counter(v.vlan_id for v in c.vlan_interfaces).items():
                if count > 1:
                    errors.append(f"Core {c.name} has {count} interfaces on VLAN {vid}. It needs exactly one.")
            for v in needed:
                iface = c.vlan_interface(v.vlan_id)
                if iface is None:
                    errors.append(f"Core {c.name} has no interface on VLAN {v.vlan_id} ({v.name}).")
                else:
                    own = [a for a in iface.addresses if not is_vrrp_source(a)]
                    if own:
                        errors.append(
                            f"Core {c.name}'s {iface.name} has an address of its own on VLAN {v.vlan_id} ({own[0]}). "
                            "Remove it: the gateway is the VRRP address only."
                        )
                    if v.prefix(4) is not None and iface.address(4) is None:
                        errors.append(
                            f"Core {c.name}'s {iface.name} needs a link-local IPv4 /32 (in {VRRP_SOURCE4}) for IPv4 "
                            f"VRRP on VLAN {v.vlan_id}."
                        )
            link = c.vlan_interface(f.core_link_vlan_id)
            if link is None:
                errors.append(f"Core {c.name} has no interface on the core link VLAN {f.core_link_vlan_id}.")
            elif link.address(6) is None:
                errors.append(f"Core {c.name}'s {link.name} needs an IPv6 address on the core link VLAN.")
            lo = c.loopback.address
            if lo.network.prefixlen != 128 or lo.ip not in f.loopback_prefix:
                errors.append(f"Core {c.name}'s loopback {lo} must be a /128 inside {f.loopback_prefix}.")
            others = [o for o in self.cores if o is not c]
            if others and c.direct.port.far_device != others[0].name:
                errors.append(f"Core {c.name}'s direct link {c.direct.port.name} must be cabled to {others[0].name}.")
            if not any(a.version == 6 for a in c.direct.addresses):
                errors.append(f"Core {c.name}'s direct link {c.direct.port.name} needs an IPv6 address.")
            reached = {p.far_device for p in c.lag.members}
            leaf_names = {lf.name for lf in self.leafs}
            if reached != leaf_names:
                errors.append(
                    f"Core {c.name}'s {c.lag.name} must have a member cabled to each leaf "
                    f"({', '.join(sorted(leaf_names))}); it reaches {', '.join(sorted(reached - {''})) or 'none'}."
                )
            for p, mtu in (*((m, max(m.mtu, c.lag.mtu)) for m in c.lag.members), (c.direct.port, c.direct.port.mtu)):
                if p.l2mtu < mtu + 4:
                    errors.append(f"Core {c.name} port {p.name} needs l2mtu of at least {mtu + 4}.")
            if c.lag.mlag_id is not None:
                errors.append(
                    f"Core {c.name}'s {c.lag.name} has an mlag-id. Remove it: only the leafs' bonds have one."
                )
            for iface in c.vlan_interfaces:
                if iface.mtu is not None and iface.mtu > c.lag.mtu:
                    errors.append(
                        f"Core {c.name}'s {iface.name} has MTU {iface.mtu}, larger than its bond's {c.lag.mtu}."
                    )
                on = f.vlan_by_id.get(iface.vlan_id)
                if on is not None and on.role == "public" and not on.prefixes and iface.addresses:
                    errors.append(
                        f"Core {c.name}'s {iface.name} has an address of its own on VLAN {iface.vlan_id}, which has "
                        "no subnet. Remove it: the gateway is the VRRP address only."
                    )
            if set(c.lag.tagged_vlans) != {f.mgmt_vlan_id, f.core_link_vlan_id}:
                expected = sorted({f.mgmt_vlan_id, f.core_link_vlan_id})
                errors.append(
                    f"Core {c.name}'s {c.lag.name} must carry VLANs {expected}, not {sorted(c.lag.tagged_vlans)}."
                )
        if len(self.cores) == 2:
            a, b = self.cores
            for what, (x, y) in (
                ("direct link", (_ipv6(a.direct.addresses), _ipv6(b.direct.addresses))),
                (
                    "core link VLAN",
                    (
                        _ipv6(_addresses(a.vlan_interface(f.core_link_vlan_id))),
                        _ipv6(_addresses(b.vlan_interface(f.core_link_vlan_id))),
                    ),
                ),
            ):
                if x is not None and y is not None and x.network != y.network:
                    errors.append(f"The cores' addresses on the {what}, {x} and {y}, must be in the same subnet.")
        return errors

    def _gateway_errors(self) -> list[str]:
        """One VRRP group per gatewayed VLAN and family with a subnet, on both cores, with distinct priorities and,
        within a VLAN, distinct VRIDs."""
        f = self.fabric
        errors: list[str] = []
        by_vlan_family = Counter((g.vlan_id, g.version) for g in f.gateways)
        for (vid, version), count in by_vlan_family.items():
            if count > 1:
                errors.append(f"VLAN {vid} has {count} IPv{version} FHRP groups. It can have one.")
        for (vid, vrid), count in Counter((g.vlan_id, g.vrid) for g in f.gateways).items():
            if count > 1:
                errors.append(f"VLAN {vid} has {count} FHRP groups with group ID {vrid}. Give each its own VRID.")
        for v in f.gatewayed_vlans:
            for p in v.prefixes:
                if (v.vlan_id, p.version) not in by_vlan_family:
                    errors.append(f"VLAN {v.vlan_id} ({v.name}) has no IPv{p.version} FHRP group for {p}.")
        device_addresses = {
            a.ip
            for c in self.cores
            for a in (
                *(x for v in c.vlan_interfaces for x in v.addresses),
                *c.direct.addresses,
                c.loopback.address,
            )
        } | {a.ip for lf in self.leafs for a in lf.mgmt.addresses}
        cores = {c.name for c in self.cores}
        for g in f.gateways:
            vlan = f.vlan_by_id.get(g.vlan_id)
            if vlan is None or vlan.role == "core-link":
                errors.append(f"FHRP group {g.name} must be on mgmt or a public VLAN, not VLAN {g.vlan_id}.")
                continue
            subnet = vlan.prefix(g.version)
            if subnet is None:
                errors.append(
                    f"FHRP group {g.name} is IPv{g.version}, but VLAN {g.vlan_id} has no IPv{g.version} subnet."
                )
            elif g.virtual.ip not in subnet:
                errors.append(f"FHRP group {g.name}'s address {g.virtual.ip} isn't inside {subnet}.")
            elif g.virtual.network != subnet:
                # Without the subnet's mask the master has no route onto the VLAN (spikes/routeros/FINDINGS.md).
                errors.append(
                    f"FHRP group {g.name}'s address {g.virtual} must have the subnet's mask: "
                    f"{g.virtual.ip}/{subnet.prefixlen}."
                )
            if g.virtual.ip in device_addresses:
                errors.append(f"FHRP group {g.name}'s address {g.virtual.ip} is also assigned to a device.")
            if not 1 <= g.vrid <= 255:
                errors.append(f"FHRP group {g.name} has group ID {g.vrid}. A VRID is 1-255.")
            members = {m.device for m in g.members}
            if members != cores or len(g.members) != len(cores):
                errors.append(f"FHRP group {g.name} must be assigned to each core once.")
            for m in g.members:
                core = self.core_by_name.get(m.device)
                iface = core.vlan_interface(g.vlan_id) if core else None
                if iface is not None and iface.name != m.interface:
                    errors.append(
                        f"FHRP group {g.name} is assigned to {m.device}'s {m.interface}, not its {iface.name}."
                    )
                if not 1 <= m.priority <= 254:
                    errors.append(f"FHRP group {g.name} gives {m.device} priority {m.priority}. Use 1-254.")
            priorities = [m.priority for m in g.members]
            if len(set(priorities)) != len(priorities):
                errors.append(f"FHRP group {g.name} gives both cores priority {priorities[0]}. They must differ.")
        return errors

    def _address_errors(self) -> list[str]:
        """Every address on a fabric VLAN lies inside its prefix of that family, and no address is used twice."""
        f = self.fabric
        errors: list[str] = []
        seen: dict[object, list[str]] = {}
        owners: list[tuple[str, VlanInterface]] = [
            *((c.name, v) for c in self.cores for v in c.vlan_interfaces),
            *((leaf.name, leaf.mgmt) for leaf in self.leafs),
        ]
        for owner, iface in owners:
            vlan = f.vlan_by_id.get(iface.vlan_id)
            for address in iface.addresses:
                seen.setdefault(address.ip, []).append(owner)
                # A public VLAN without a subnet is reported with the cores: no address belongs there at all.
                if vlan is None or (vlan.role == "public" and not vlan.prefixes):
                    continue
                prefix = vlan.prefix(address.version)
                if is_vrrp_source(address):
                    if prefix is None:
                        errors.append(
                            f"{owner} has the link-local {address} on VLAN {iface.vlan_id}, which has no IPv4 subnet. "
                            "Remove it: only IPv4 VRRP needs one."
                        )
                elif prefix is None:
                    errors.append(
                        f"{owner} has {address} on VLAN {iface.vlan_id}, which has no IPv{address.version} prefix."
                    )
                elif not inside(address.network, prefix):
                    errors.append(f"{owner} has {address} on VLAN {iface.vlan_id}, which isn't inside {prefix}.")
        for c in self.cores:
            for address in (*c.direct.addresses, c.loopback.address):
                seen.setdefault(address.ip, []).append(c.name)
        for ip, names in seen.items():
            if len(names) > 1:
                errors.append(f"Address {ip} is used more than once ({', '.join(names)}).")
        return errors

    def _leaf_errors(self) -> list[str]:
        """MLAG pair consistency and the VLAN membership rule (docs/03-pipeline-and-validation.md)."""
        f = self.fabric
        errors: list[str] = []
        if len(self.leafs) == 2:
            a, b = ({(bd.name, bd.peer, bd.mlag_id, bd.tagged_vlans) for bd in leaf.bonds} for leaf in self.leafs)
            if a != b:
                errors.append("The two leafs must have the same bonds, with the same mlag-id, peer and VLANs on each.")
        mgmt, link = f.mgmt_vlan_id, f.core_link_vlan_id
        for leaf in self.leafs:
            if leaf.mgmt.vlan_id != mgmt:
                errors.append(f"Leaf {leaf.name}'s {leaf.mgmt.name} must be on mgmt VLAN {mgmt}.")
            if leaf.mgmt.address(6) is None:
                errors.append(
                    f"Leaf {leaf.name}'s {leaf.mgmt.name} needs an active IPv6 address: sharpwire reaches it there."
                )
            # Every leaf carries every core: a leaf without its bond to a core leaves that core without mgmt and VLANs.
            for core in self.cores:
                to_core = [bd.name for bd in leaf.bonds if bd.peer == core.name]
                if len(to_core) != 1:
                    has = ", ".join(to_core) or "none"
                    errors.append(f"Leaf {leaf.name} needs exactly one bond to {core.name}; it has {has}.")
            for mlag_id, count in Counter(bd.mlag_id for bd in leaf.bonds if bd.mlag_id is not None).items():
                if count > 1:
                    errors.append(f"Leaf {leaf.name} uses mlag-id {mlag_id} on {count} bonds. Each bond needs its own.")
            smallest = min(lag.mtu for lag in (leaf.peer_link, *leaf.bonds))
            if leaf.mgmt.mtu is not None and leaf.mgmt.mtu > smallest:
                errors.append(
                    f"Leaf {leaf.name}'s {leaf.mgmt.name} has MTU {leaf.mgmt.mtu}, larger than its smallest bond's "
                    f"{smallest}."
                )
            for bd in leaf.bonds:
                if bd.mlag_id is None:
                    errors.append(f"Leaf {leaf.name} bond {bd.name} has no mlag-id.")
                if bd.peer in self.core_by_name:
                    expected = {mgmt, link}
                elif bd.peer in self.node_by_name:
                    expected = {mgmt}
                else:
                    errors.append(f"Leaf {leaf.name} bond {bd.name} points at unknown device {bd.peer}.")
                    continue
                if set(bd.tagged_vlans) != expected:
                    errors.append(
                        f"Leaf {leaf.name} bond {bd.name} must carry VLANs {sorted(expected)}, "
                        f"not {sorted(bd.tagged_vlans)}."
                    )
            if set(leaf.peer_link.tagged_vlans) != {mgmt, link}:
                errors.append(
                    f"Leaf {leaf.name}'s peer-link {leaf.peer_link.name} must carry VLANs {sorted({mgmt, link})}, "
                    f"not {sorted(leaf.peer_link.tagged_vlans)}."
                )
            if leaf.peer_link.mlag_id is not None:
                errors.append(f"Leaf {leaf.name}'s peer-link must not be an MLAG bond.")
            ports = [p.name for lag in (leaf.peer_link, *leaf.bonds) for p in lag.members]
            for port, count in Counter(ports).items():
                if count > 1:
                    errors.append(f"Leaf {leaf.name} uses port {port} more than once.")
            for lag in (leaf.peer_link, *leaf.bonds):
                for p in lag.members:
                    mtu = max(p.mtu, lag.mtu)
                    if p.l2mtu < mtu + 4:
                        errors.append(f"Leaf {leaf.name} port {p.name} needs l2mtu of at least {mtu + 4}.")
        return errors


def _addresses(iface: VlanInterface | None) -> tuple[Address, ...]:
    return iface.addresses if iface else ()


def _ipv6(addresses: tuple[Address, ...]) -> IPv6Interface | None:
    return next((a for a in addresses if isinstance(a, IPv6Interface)), None)

"""The intent builder: a NetBox GraphQL snapshot in, the intent model out (docs/02-intent-model.md#netbox-mapping).

Pure: the snapshot is what `app.services.netbox.fetch_intent_snapshot()` returns, fetched elsewhere or loaded from a
fixture. Every value comes from the snapshot. When NetBox is missing something or holds it in the wrong shape, the
builder says what to fix in NetBox, all problems at once (BuildError), then the model's own cross-target validation
adds its problems.

Collections are sorted (devices and interfaces by natural name, VLANs by ID, addresses IPv6 first), so the same
NetBox data always builds the same model and renders the same config.
"""

import logging
import re
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, field
from ipaddress import (
    IPv4Interface,
    IPv4Network,
    IPv6Interface,
    IPv6Network,
    ip_interface,
    ip_network,
)
from typing import Any

from pydantic import ValidationError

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
    inside,
)

logger = logging.getLogger(__name__)

Snapshot = Mapping[str, Any]
Obj = Mapping[str, Any]

# Device role → the platform its driver handles (docs/02-intent-model.md: the driver is chosen by platform).
PLATFORMS = {"core": "routeros", "leaf": "routeros", "pve-node": "proxmox"}

# The interface a core's loopback must be on (docs/02-intent-model.md#netbox-mapping).
LOOPBACK = "lo"


class BuildError(ValueError):
    """NetBox doesn't describe a valid network. `problems` are plain sentences saying what to fix."""

    def __init__(self, problems: list[str]) -> None:
        super().__init__(" ".join(problems))
        self.problems = problems


def natural_key(name: str) -> tuple[Any, ...]:
    """`sfp-sfpplus2` before `sfp-sfpplus13`, as NetBox orders interfaces."""
    return tuple(int(part) if part.isdigit() else part for part in re.split(r"(\d+)", name))


@dataclass
class _Builder:
    snapshot: Snapshot
    problems: list[str] = field(default_factory=list)
    # NetBox VLAN id → VID, for the fabric VLANs only.
    fabric_vlans: dict[str, int] = field(default_factory=dict)

    def fail(self, problem: str) -> None:
        if problem not in self.problems:
            self.problems.append(problem)

    def one[T](self, values: list[T], what: str) -> T | None:
        if len(values) == 1:
            return values[0]
        self.fail(f"Expected one {what}, found {len(values) or 'none'}.")
        return None

    # --- Fabric ---------------------------------------------------------------------------------------------------

    def fabric(self) -> Fabric | None:
        group = self.public_group()
        for vlan in self.snapshot["vlan_list"]:
            self.fabric_vlans[str(vlan["id"])] = vlan["vid"]
        for vid, count in Counter(self.fabric_vlans.values()).items():
            if count > 1:
                self.fail(f"{count} fabric VLANs have ID {vid}. Tag only one of them sharpwire-managed.")

        by_vlan: dict[int, list[IPv4Network | IPv6Network]] = {}
        for p in self.snapshot["vlan_prefixes"]:
            if p.get("vlan") is None:
                self.fail(f"Prefix {p['prefix']}'s VLAN isn't visible. Let the NetBox token view VLANs.")
                continue
            on_vid = self.fabric_vlans.get(str(p["vlan"]["id"]))
            if on_vid is None:
                self.fail(f"Prefix {p['prefix']} is on a VLAN that isn't tagged sharpwire-managed.")
                continue
            by_vlan.setdefault(on_vid, []).append(ip_network(p["prefix"]))

        vlans: list[FabricVlan] = []
        for vlan in sorted(self.snapshot["vlan_list"], key=lambda v: v["vid"]):
            role = vlan["role"]["slug"]
            prefixes = sorted(by_vlan.get(vlan["vid"], []), key=_net_key, reverse=True)
            for version, count in Counter(p.version for p in prefixes).items():
                if count > 1:
                    self.fail(f"VLAN {vlan['vid']} has {count} active IPv{version} prefixes. Keep one.")
            if role == "public":
                in_group = group is not None and str((vlan.get("group") or {}).get("id")) == group[0]
                if not in_group:
                    self.fail(f"Public VLAN {vlan['vid']} isn't in the public VLAN group. Move it there.")
            vlans.append(FabricVlan(vlan_id=vlan["vid"], name=vlan["name"], role=role, prefixes=tuple(prefixes)))
        mgmt = self.one([v for v in vlans if v.role == "mgmt"], "VLAN with role mgmt")
        link = self.one([v for v in vlans if v.role == "core-link"], "VLAN with role core-link")
        if mgmt is not None and (mgmt.prefix(4) is not None or mgmt.prefix(6) is None):
            self.fail(f"The mgmt VLAN {mgmt.vlan_id} needs one IPv6 prefix, and no IPv4 one: mgmt is IPv6-only.")
        if link is not None and link.prefix(6) is None:
            self.fail(f"The core link VLAN {link.vlan_id} needs an IPv6 prefix.")

        by_role: dict[str, list[Obj]] = {}
        for p in self.snapshot["role_prefixes"]:
            by_role.setdefault(p["role"]["slug"], []).append(p)
        loopback = self.one([ip_network(p["prefix"]) for p in by_role.get("loopback", [])], "prefix with role loopback")
        if loopback is not None and not isinstance(loopback, IPv6Network):
            self.fail(f"The loopback prefix {loopback} must be IPv6.")
            loopback = None
        public_ranges = self.public_ranges(by_role.get("public", []))
        gateways = self.gateways()

        if group is None or mgmt is None or link is None or loopback is None:
            return None
        # The FHRP groups' own addresses are the gateways, not addresses in use. Any other address counts, VIPs too.
        virtual = {g.virtual.ip for g in gateways}
        listed = {ip_interface(a["address"]).ip for a in self.snapshot["public_addresses"]}
        # NetBox hides what the token can't view. A gateway's own address is in the public ranges, so when it's
        # missing from them the list is incomplete, and the in-use guard would pass on addresses it can't see.
        for g in gateways:
            if g.virtual.ip not in listed and any(g.virtual.ip in r for r in public_ranges):
                self.fail(
                    f"FHRP group {g.name}'s address {g.virtual.ip} isn't among the IP addresses NetBox lists in the "
                    "public ranges. Let the NetBox token view every IP address."
                )
        in_use = sorted(listed - virtual, key=lambda ip: (ip.version, int(ip)))
        return Fabric(
            public_addresses_in_use=tuple(in_use),
            mgmt_vlan_id=mgmt.vlan_id,
            core_link_vlan_id=link.vlan_id,
            vlans=tuple(vlans),
            public_group=group[1],
            public_ranges=tuple(public_ranges),
            loopback_prefix=loopback,
            gateways=tuple(gateways),
        )

    def public_group(self) -> tuple[str, PublicGroup] | None:
        """The one VLAN group tagged sharpwire-managed, with its NetBox id. It must have a single VID range."""
        group = self.one(list(self.snapshot["vlan_group_list"]), "VLAN group tagged sharpwire-managed")
        if group is None:
            return None
        ranges = group.get("vid_ranges") or []
        if len(ranges) != 1:
            self.fail(f"VLAN group {group['name']} needs exactly one VID range, it has {len(ranges) or 'none'}.")
            return None
        first, last = _vid_range(ranges[0])
        return str(group["id"]), PublicGroup(name=group["name"], first=first, last=last)

    def gateways(self) -> list[Gateway]:
        """The FHRP groups tagged sharpwire-managed, with their assignments to the cores' VLAN interfaces."""
        assignments: dict[str, list[Obj]] = {}
        for a in self.snapshot["fhrp_assignments"]:
            assignments.setdefault(str(a["group"]["id"]), []).append(a)
        out = []
        named = []
        for g in self.snapshot["fhrp_group_list"]:
            if not g.get("name"):
                self.fail(f"The FHRP group with group ID {g.get('group_id')} has no name. Name it.")
            else:
                named.append(g)
        for g in sorted(named, key=lambda g: g["name"]):
            if g.get("protocol") != "vrrp3":
                self.fail(f"FHRP group {g['name']} must use protocol VRRPv3.")
                continue
            addresses = [a for a in g.get("ip_addresses") or [] if a.get("status") == "active"]
            virtual = self.one(
                [ip_interface(a["address"]) for a in addresses], f"active IP address on FHRP group {g['name']}"
            )
            members: list[GatewayMember] = []
            vids: set[int] = set()
            for a in assignments.get(str(g["id"]), []):
                iface = a.get("interface") or {}
                if not iface.get("device") or iface.get("untagged_vlan") is None:
                    self.fail(f"FHRP group {g['name']} must be assigned to the cores' VLAN interfaces only.")
                    continue
                if not iface["device"].get("name"):
                    self.fail(f"FHRP group {g['name']} is assigned to a device with no name. Name it.")
                    continue
                vid = self.fabric_vlans.get(str(iface["untagged_vlan"]["id"]))
                if vid is None:
                    self.fail(f"FHRP group {g['name']} is assigned to {iface['name']}, which isn't on a fabric VLAN.")
                    continue
                vids.add(vid)
                if not _is_int(a.get("priority")):
                    self.fail(
                        f"Set the priority of FHRP group {g['name']}'s assignment to "
                        f"{iface['device']['name']}'s {iface['name']}."
                    )
                    continue
                members.append(
                    GatewayMember(device=iface["device"]["name"], interface=iface["name"], priority=a["priority"])
                )
            if len(vids) > 1:
                self.fail(f"FHRP group {g['name']} is assigned to interfaces on different VLANs.")
                continue
            if not vids:
                self.fail(f"FHRP group {g['name']} isn't assigned to any interface. Assign it to both cores.")
                continue
            if virtual is None:
                continue
            out.append(
                Gateway(
                    name=g["name"],
                    vlan_id=vids.pop(),
                    vrid=g["group_id"],
                    virtual=virtual,
                    members=tuple(sorted(members, key=lambda m: natural_key(m.device))),
                )
            )
        return sorted(out, key=lambda g: (g.vlan_id, g.version))

    def public_ranges(self, prefixes: list[Obj]) -> list[IPv4Network | IPv6Network]:
        if not prefixes:
            self.fail("No prefix has role public. Add the public ranges.")
        ranges = sorted((ip_network(p["prefix"]) for p in prefixes), key=_net_key)
        for a in ranges:
            for b in ranges:
                if a is not b and inside(a, b):
                    self.fail(f"Public prefix {a} is inside public prefix {b}. Keep only one.")
        return ranges

    # --- Devices --------------------------------------------------------------------------------------------------

    def devices(self) -> tuple[list[Core], list[Leaf], list[Node]]:
        named = []
        for device in self.snapshot["device_list"]:
            if not device.get("name"):
                self.fail(f"A device with role {device['role']['slug']} has no name. Name it.")
            else:
                named.append(device)
        active = [d for d in named if d.get("status", "active") == "active"]
        leaf_names = {d["name"] for d in active if d["role"]["slug"] == "leaf"}
        core_names = {d["name"] for d in active if d["role"]["slug"] == "core"}
        cores: list[Core] = []
        leafs: list[Leaf] = []
        nodes: list[Node] = []
        for device in sorted(named, key=lambda d: natural_key(d["name"])):
            role = device["role"]["slug"]
            platform = (device.get("platform") or {}).get("slug")
            if platform != PLATFORMS[role]:
                self.fail(f"{device['name']} has role {role}, so its platform must be {PLATFORMS[role]}.")
                continue
            d = _Device(self, device)
            # Only active routers and switches are planned. A node of any status stays a far end of its leaf bonds:
            # setting it offline or decommissioning in NetBox mustn't stop planning for the whole network.
            if role != "pve-node" and device.get("status", "active") != "active":
                continue
            if role == "core":
                cores += [c for c in [d.core(core_names - {device["name"]})] if c is not None]
            elif role == "leaf":
                leafs += [lf for lf in [d.leaf(leaf_names - {device["name"]})] if lf is not None]
            else:
                nodes.append(d.node())
        return cores, leafs, nodes


@dataclass
class _Lag:
    """A LAG as read, before deciding what its peer must be. `lag` is None when it can't be built."""

    lag: Lag | None
    peers: set[str]


@dataclass
class _Device:
    builder: _Builder
    device: Obj

    @property
    def name(self) -> str:
        return str(self.device["name"])

    @property
    def managed(self) -> bool:
        return bool((self.device.get("custom_fields") or {}).get("sharpwire_managed"))

    @property
    def interfaces(self) -> list[Obj]:
        return sorted(self.device["interfaces"], key=lambda i: natural_key(i["name"]))

    def fail(self, problem: str) -> None:
        self.builder.fail(f"{self.name}: {problem}")

    def vid(self, iface: Obj, vlan: Obj) -> int | None:
        """The VID of a VLAN an interface uses, which must be a fabric VLAN."""
        vid = self.builder.fabric_vlans.get(str(vlan["id"]))
        if vid is None:
            self.fail(f"{iface['name']} uses VLAN {vlan['vid']}, which isn't a fabric VLAN tagged sharpwire-managed.")
        return vid

    def addresses(self, iface: Obj) -> tuple[IPv4Interface | IPv6Interface, ...] | None:
        """The interface's active addresses, at most one per family."""
        active = [ip_interface(a["address"]) for a in _active(iface)]
        for version, count in Counter(a.version for a in active).items():
            if count > 1:
                self.fail(f"{iface['name']} has {count} active IPv{version} addresses. Keep one active.")
                return None
        return tuple(sorted(active, key=_address_key))

    def vlan_interfaces(self, *, parent: str | None = None) -> list[VlanInterface] | None:
        """Virtual interfaces with an untagged VLAN (the VLAN they're on), optionally only those under `parent`."""
        out = []
        ok = True
        for i in self.interfaces:
            if i["type"] != "virtual" or i.get("untagged_vlan") is None:
                continue
            if parent is not None and (i.get("parent") or {}).get("name") != parent:
                continue
            vid = self.vid(i, i["untagged_vlan"])
            addresses = self.addresses(i)
            if vid is None or addresses is None:
                ok = False
                continue
            out.append(
                VlanInterface(
                    name=i["name"],
                    vlan_id=vid,
                    mtu=i.get("mtu"),
                    addresses=addresses,
                    description=i.get("description") or "",
                )
            )
        if not ok:
            return None
        return sorted(out, key=lambda v: (v.vlan_id, natural_key(v.name)))

    def off_bridge(self, bridge: str) -> list[str]:
        """Reports the VLAN interfaces that aren't on the bridge: they'd be left out of the config unnoticed."""
        elsewhere = [
            i["name"]
            for i in self.interfaces
            if i["type"] == "virtual"
            and i.get("untagged_vlan") is not None
            and (i.get("parent") or {}).get("name") != bridge
        ]
        if elsewhere:
            self.fail(f"set the parent of {', '.join(elsewhere)} to the bridge {bridge}.")
        return elsewhere

    def far_ends(self, i: Obj) -> list[Obj]:
        """The interfaces at the far end of a port's cable. A cable to a circuit or a power port has no device and
        name, so it doesn't count. A device without a name is reported."""
        ends = []
        for e in i.get("connected_endpoints") or []:
            if not e or not e.get("name") or not e.get("device"):
                continue
            if not e["device"].get("name"):
                self.fail(f"{i['name']} is cabled to a device with no name. Name it.")
                continue
            ends.append(e)
        return ends

    def lags(self) -> list[_Lag]:
        """Every LAG, with the devices its members connect to (across patch panels)."""
        out = []
        for i in self.interfaces:
            if i["type"] != "lag":
                continue
            members = [m for m in self.interfaces if (m.get("lag") or {}).get("name") == i["name"]]
            peers = {e["device"]["name"] for m in members for e in self.far_ends(m)}
            ok = True
            if not members:
                self.fail(f"LAG {i['name']} has no member interfaces.")
                ok = False
            if i.get("mtu") is None:
                self.fail(f"set the MTU of LAG {i['name']}.")
                ok = False
            if i.get("mode") != "tagged":
                self.fail(f"set the 802.1Q mode of LAG {i['name']} to tagged.")
                ok = False
            if i.get("untagged_vlan") is not None:
                self.fail(f"remove the untagged VLAN from LAG {i['name']}: fabric bonds carry tagged VLANs only.")
                ok = False
            mlag_id = (i.get("custom_fields") or {}).get("mlag_id")
            if mlag_id is not None and not _is_int(mlag_id):
                self.fail(f"the mlag_id custom field of LAG {i['name']} must be a whole number, not {mlag_id!r}.")
                ok = False
            ports = [self.port(m) for m in members]
            vids = [self.vid(i, v) for v in i.get("tagged_vlans") or []]
            if not ok or None in ports or None in vids:
                out.append(_Lag(None, peers))
                continue
            lag = Lag(
                name=i["name"],
                members=tuple(p for p in ports if p is not None),
                mtu=i["mtu"],
                peer=next(iter(peers)) if len(peers) == 1 else None,
                mlag_id=mlag_id,
                tagged_vlans=tuple(sorted(v for v in vids if v is not None)),
                description=i.get("description") or "",
            )
            out.append(_Lag(lag, peers))
        return out

    def port(self, i: Obj) -> Port | None:
        l2mtu = (i.get("custom_fields") or {}).get("l2mtu")
        if i.get("mtu") is None or l2mtu is None:
            self.fail(f"set the MTU and the l2mtu custom field on {i['name']}.")
            return None
        if not _is_int(l2mtu):
            self.fail(f"the l2mtu custom field on {i['name']} must be a whole number, not {l2mtu!r}.")
            return None
        ends = self.far_ends(i)
        far_device, far_port = (ends[0]["device"]["name"], ends[0]["name"]) if len(ends) == 1 else ("", "")
        return Port(
            name=i["name"],
            mtu=i["mtu"],
            l2mtu=l2mtu,
            description=i.get("description") or "",
            far_device=far_device,
            far_port=far_port,
            enabled=i.get("enabled", True) is not False,
        )

    def core(self, other_cores: set[str]) -> Core | None:
        lags = [lag for lag in self.lags() if not lag.peers & other_cores]
        if len(lags) != 1:
            self.fail(f"a core needs exactly one LAG to the leafs, found {len(lags) or 'none'}.")
            return None
        lag = lags[0].lag
        if lag is not None and len(lags[0].peers) == 0:
            self.fail(f"cable the members of LAG {lag.name} to the leafs.")
        bridge = self.bridge(lag.name if lag else None)
        loopback = self.loopback()
        direct = self.direct_link(other_cores)
        if lag is None or bridge is None:
            return None
        on_bridge = self.vlan_interfaces(parent=bridge["name"])
        elsewhere = self.off_bridge(bridge["name"])
        if on_bridge is None or elsewhere or loopback is None or direct is None:
            return None
        return Core(
            name=self.name,
            managed=self.managed,
            lag=lag,
            bridge=bridge["name"],
            bridge_description=bridge.get("description") or "",
            loopback=loopback,
            direct=direct,
            vlan_interfaces=tuple(on_bridge),
        )

    def bridge(self, lag: str | None) -> Obj | None:
        """The core's one bridge, which its LAG is a port of."""
        bridges = [i for i in self.interfaces if i["type"] == "bridge"]
        if len(bridges) != 1:
            self.fail(f"a core needs exactly one bridge interface, found {len(bridges) or 'none'}.")
            return None
        lag_iface = next((i for i in self.interfaces if i["name"] == lag), None)
        if lag_iface is not None and (lag_iface.get("bridge") or {}).get("name") != bridges[0]["name"]:
            self.fail(f"set the bridge of LAG {lag} to {bridges[0]['name']}.")
            return None
        return bridges[0]

    def loopback(self) -> Loopback | None:
        """The one active IPv6 address with role loopback, a /128, which must be the device's primary IPv6."""
        found = [
            (i, ip_interface(a["address"])) for i in self.interfaces for a in _active(i) if a.get("role") == "loopback"
        ]
        if len(found) != 1:
            self.fail(f"a core needs exactly one active IPv6 address with role loopback, found {len(found) or 'none'}.")
            return None
        iface, address = found[0]
        if not isinstance(address, IPv6Interface):
            self.fail(f"its loopback {address} must be an IPv6 address.")
            return None
        if iface["name"] != LOOPBACK:
            self.fail(f"move its loopback {address} to the interface {LOOPBACK}.")
            return None
        primary = (self.device.get("primary_ip6") or {}).get("address")
        if primary is None or ip_interface(primary) != address:
            self.fail(f"make its loopback {address} the device's primary IPv6.")
            return None
        return Loopback(interface=iface["name"], address=address, description=iface.get("description") or "")

    def direct_link(self, other_cores: set[str]) -> DirectLink | None:
        """The one physical port cabled to the other core, outside any LAG, with its addresses."""
        ports = [
            i
            for i in self.interfaces
            if i["type"] not in ("virtual", "lag", "bridge")
            and i.get("lag") is None
            and any(
                e and (e.get("device") or {}).get("name") in other_cores for e in i.get("connected_endpoints") or []
            )
        ]
        if len(ports) != 1:
            self.fail(f"a core needs exactly one port cabled to the other core, found {len(ports) or 'none'}.")
            return None
        port, addresses = self.port(ports[0]), self.addresses(ports[0])
        if port is None or addresses is None:
            return None
        return DirectLink(port=port, addresses=addresses, description=ports[0].get("description") or "")

    def leaf(self, other_leafs: set[str]) -> Leaf | None:
        bridge_interfaces = [i for i in self.interfaces if i["type"] == "bridge"]
        bridges = [i["name"] for i in bridge_interfaces]
        if len(bridges) != 1:
            self.fail(f"a leaf needs exactly one bridge interface, found {len(bridges) or 'none'}.")
        lags = self.lags()
        peer_links = [lag for lag in lags if lag.peers & other_leafs]
        if len(peer_links) != 1:
            self.fail(f"a leaf needs exactly one LAG cabled to the other leaf, found {len(peer_links) or 'none'}.")
        bonds = [lag for lag in lags if lag not in peer_links]
        for bond in bonds:
            if bond.lag is not None and len(bond.peers) != 1:
                reached = ", ".join(sorted(bond.peers)) or "no device"
                self.fail(f"LAG {bond.lag.name}'s members must connect to one device; they reach {reached}.")
        mgmt = self.vlan_interfaces(parent=bridges[0]) if len(bridges) == 1 else None
        if mgmt is not None and len(mgmt) != 1:
            self.fail(f"a leaf needs exactly one VLAN interface on its bridge (mgmt), found {len(mgmt) or 'none'}.")
        elsewhere = self.off_bridge(bridges[0]) if len(bridges) == 1 else []
        if (
            len(bridges) != 1
            or elsewhere
            or len(peer_links) != 1
            or peer_links[0].lag is None
            or any(b.lag is None or len(b.peers) != 1 for b in bonds)
            or mgmt is None
            or len(mgmt) != 1
        ):
            return None
        return Leaf(
            name=self.name,
            managed=self.managed,
            bridge=bridges[0],
            peer_link=peer_links[0].lag,
            bonds=tuple(b.lag for b in bonds if b.lag is not None),
            mgmt=mgmt[0],
            bridge_description=bridge_interfaces[0].get("description") or "",
        )

    def node(self) -> Node:
        return Node(name=self.name, managed=self.managed)


def build_network(snapshot: Snapshot) -> Network:
    """The intent model for the network NetBox describes. Raises BuildError with everything to fix."""
    builder = _Builder(snapshot)
    try:
        fabric = builder.fabric()
        cores, leafs, nodes = builder.devices()
        if builder.problems or fabric is None:
            raise BuildError(builder.problems)
        return Network(fabric=fabric, cores=tuple(cores), leafs=tuple(leafs), nodes=tuple(nodes))
    except BuildError:
        raise
    except ValidationError as exc:
        raise BuildError([*builder.problems, *_messages(exc)]) from exc
    except (LookupError, TypeError, ValueError, AttributeError) as exc:
        # Data in a shape no check above names: a missing key, a null where a value belongs, text for a number.
        logger.warning("The NetBox snapshot couldn't be built into intent", exc_info=True)
        raise BuildError(
            [
                *builder.problems,
                "NetBox holds a fabric object sharpwire can't read: a value is missing or has the wrong type. "
                "Check the objects tagged sharpwire-managed and what's attached to them. "
                "The controller's log names the value.",
            ]
        ) from exc


def _active(iface: Obj) -> list[Obj]:
    return [a for a in iface.get("ip_addresses") or [] if a.get("status") == "active"]


def _vid_range(r: Any) -> tuple[int, int]:
    """A VLAN group's VID range as GraphQL returns it: `[first, last]`, or Postgres's `[first,last+1)` as text."""
    if isinstance(r, str):
        first, last = (int(x) for x in r.strip("[]()").split(","))
        return first, last - 1 if r.endswith(")") else last
    return int(r[0]), int(r[1])


def _is_int(value: Any) -> bool:
    """A whole number as JSON has it. NetBox returns a decimal custom field as a float, a text one as a string."""
    return isinstance(value, int) and not isinstance(value, bool)


def _net_key(net: IPv4Network | IPv6Network) -> tuple[int, int, int]:
    return (net.version, int(net.network_address), net.prefixlen)


def _address_key(address: IPv4Interface | IPv6Interface) -> tuple[int, int]:
    # IPv6 first: the fabric is IPv6-first, and the network docs list addresses that way.
    return (-address.version, int(address.ip))


def _messages(exc: ValidationError) -> list[str]:
    """One sentence per problem. The model's validators put one problem on each line."""
    return [
        line
        for error in exc.errors()
        for line in str(error["msg"]).removeprefix("Value error, ").splitlines()
        if line.strip()
    ]

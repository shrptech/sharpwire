"""Plans for cores and leafs: the diff, its inverse, the hard guards and the warnings.

The mgmt hard guard (docs/03-pipeline-and-validation.md#hard-guards) covers what the controller's session depends on:
- the mgmt VLAN interface and its addresses, and what it sits on, now and once applied: the bridge, the bridge VLAN
  rows carrying the mgmt VLAN, and the bridge ports, bonds and ports that carry it. On a leaf only the peer-link and
  the bonds to the cores carry the session; a node's bond doesn't;
- on a core also the loopback, the core links (the direct port and the core link VLAN interface) with their
  addresses, and the VRRP interface and virtual address of every gateway on the mgmt VLAN, one per family.

A plan may not remove any of those, change their addresses, change a bond's mode or members, disable any of them,
turn off a bridge's VLAN filtering, change a carrying bridge port, the mgmt VRRP's interface, VRID, version or
protocol, or the mgmt bridge VLAN other than adding or removing bonds off the path in its tagged list. Other changes
there (MTU, LACP rate, VRRP priority, an address's `advertise`) are warnings. A set that only adds sharpwire's
marker (adopting a hand-bootstrapped row) is neither.

The in-use guard: a plan may not remove a public subnet's gateway, move it to another VLAN or interface, or remove
the leafs' public range, while NetBox has addresses in use there.

Warnings (docs/02-intent-model.md#plan-warnings): the mgmt path as above; a gateway that can move (VRRP priority,
interval or preemption); a leaf's MLAG config, the peer-link and its VLANs; hand-written comments that adoption
replaces. Each kind of warning appears once per plan.
"""

import hashlib
import json
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from ipaddress import IPv4Address, IPv4Network, IPv6Address, IPv6Network, ip_interface

from app.drivers.routeros import diff as routeros_diff
from app.drivers.routeros.diff import MENUS, LiveState
from app.drivers.routeros.fabric import BGP_CONNECTIONS, unpinned_connections
from app.drivers.routeros.fabric import vlan_ids as _vlan_ids
from app.drivers.routeros.fields import FIELDS, is_true, names, normalise
from app.drivers.routeros.render import render_core, render_leaf, vrrp_name
from app.drivers.routeros.resources import Resource, comment_text, owned
from app.intent.models import Core, Leaf, Network, inside
from app.schemas.plan import Op, PlanDraft, PlanWarning

CORE_MENUS = (
    "interface/ethernet",
    "interface/bonding",
    "interface/bridge",
    "interface/bridge/port",
    "interface/bridge/vlan",
    "interface/vlan",
    "interface/vrrp",
    "ipv6/address",
    "ip/address",
)
LEAF_MENUS = (
    "interface/ethernet",
    "interface/bonding",
    "interface/bridge",
    "interface/bridge/port",
    "interface/bridge/vlan",
    "interface/vlan",
    "ipv6/address",
    "ip/address",
)
ADDRESS_MENUS = ("ipv6/address", "ip/address")
# Read on cores for the checks against live state and the local.address guard, never diffed.
CORE_READ_ONLY = (BGP_CONNECTIONS,)


def fingerprint(live: LiveState, menus: Iterable[str]) -> str:
    """A hash of the managed fields of every row in the device's menus, for the stale check.

    Counters and other fields sharpwire doesn't manage are left out, so only a change that could alter the plan
    changes the fingerprint. Order counts only where RouterOS evaluates it: within each chain of an ordered menu.
    A port's comment is left out: it's derived from cabling, so a hand edit shouldn't void an approved plan.
    """
    canonical: dict[str, list[dict[str, str | None]]] = {}
    scope = set(menus)
    for path, menu in MENUS.items():
        if path not in scope:
            continue
        rows = [
            {
                name: normalise(spec, row.get(name, spec.default))
                for name, spec in FIELDS[path].items()
                if not (path == "interface/ethernet" and name == "comment")
            }
            for row in routeros_diff.live_rows(live, path)
        ]
        if menu.ordered:
            rows.sort(key=lambda r: r["chain"] or "")
        else:
            rows.sort(key=lambda r: [r[k] or "" for k in menu.key])
        canonical[path] = rows
    return hashlib.sha256(json.dumps(canonical, sort_keys=True).encode()).hexdigest()


def _adoption_only(op: Op) -> bool:
    return op.action == "set" and set(op.fields) == {"comment"}


def _interface_of(op: Op) -> set[str | None]:
    return {op.key.get("interface"), op.fields.get("interface"), op.before.get("interface")} - {None}


def _rows(desired: Sequence[Resource], live: LiveState, path: str) -> list[dict[str, str]]:
    """Every rendered and live row of a menu: the mgmt path is what it is now and what it will be."""
    return [dict(r.fields) for r in desired if r.path == path] + [dict(r) for r in routeros_diff.live_rows(live, path)]


@dataclass
class MgmtPath:
    interface: str
    vlan_id: int
    parents: set[str] = field(default_factory=set)
    bonds: set[str] = field(default_factory=set)
    ports: set[str] = field(default_factory=set)
    bridge_ports: set[str] = field(default_factory=set)


def mgmt_path(
    desired: Sequence[Resource], live: LiveState, mgmt: str, vlan_id: int, carriers: set[str] | None = None
) -> MgmtPath:
    """The rows the session to `mgmt` depends on. `carriers`, when given, are the only bonds that carry it."""
    path = MgmtPath(interface=mgmt, vlan_id=vlan_id)
    path.parents = {
        r["interface"] for r in _rows(desired, live, "interface/vlan") if r.get("name") == mgmt and r.get("interface")
    }
    bridges = path.parents & {r.get("name") for r in _rows(desired, live, "interface/bridge")}
    tagged: set[str] = set()
    for r in _rows(desired, live, "interface/bridge/vlan"):
        if r.get("bridge") in bridges and vlan_id in _vlan_ids(r.get("vlan-ids")):
            tagged |= names(r.get("tagged")) - bridges
    path.bridge_ports = tagged if carriers is None else tagged & carriers
    bond_names = {r.get("name") for r in _rows(desired, live, "interface/bonding")}
    path.bonds = {n for n in (path.parents | path.bridge_ports) if n in bond_names}
    for r in _rows(desired, live, "interface/bonding"):
        if r.get("name") in path.bonds:
            path.ports |= names(r.get("slaves"))
    return path


def _violation(target: str, what: str) -> str:
    return (
        f"{target}: the plan changes {what}, which the controller's management session depends on. "
        "Make NetBox match the device instead."
    )


# What a set may change on an address and keep it where it is: anything else there (remove, add, disable) is guarded.
_ADDRESS_STAYS = {"advertise", "comment"}

# Changes on the mgmt path that can cut the session, per menu. Anything else there is a warning.
_STRUCTURE = {
    "interface/bonding": {"mode", "slaves", "disabled"},
    "interface/bridge": {"vlan-filtering", "disabled"},
    "interface/ethernet": {"disabled"},
    "interface/bridge/port": {"bridge", "frame-types", "disabled"},
}


def _mgmt_checks(
    target: str, ops: Sequence[Op], path: MgmtPath, core: CorePath | None = None
) -> tuple[list[str], list[PlanWarning]]:
    violations: list[str] = []
    warned: list[str] = []
    mgmt = path.interface

    def guard(what: str) -> None:
        violations.append(_violation(target, what))

    def on_path(op: Op) -> str | None:
        name = op.key.get("name")
        if op.path == "interface/bonding" and name in path.bonds:
            return f"the bond {name}"
        if op.path == "interface/bridge" and name in path.parents:
            return f"the bridge {name}"
        if op.path == "interface/ethernet" and name in path.ports:
            return f"the port {name}"
        if (
            op.path == "interface/bridge/port"
            and op.key.get("bridge") in path.parents
            and op.key.get("interface") in path.bridge_ports
        ):
            return f"the bridge port {op.key['interface']}"
        return None

    for op in ops:
        if _adoption_only(op):
            continue
        if op.path == "interface/vlan" and op.key == {"name": mgmt}:
            if op.action == "set" and set(op.fields) <= {"mtu", "comment"}:
                warned.append(f"the mgmt interface {mgmt}'s MTU")
            else:
                guard(f"the mgmt interface {mgmt}")
        elif op.path in ADDRESS_MENUS and mgmt in _interface_of(op):
            address = f"an address on the mgmt interface {mgmt} ({op.key['address']})"
            if op.action == "set" and set(op.fields) <= _ADDRESS_STAYS:
                # NetBox can't express `advertise`: "make NetBox match the device" couldn't be followed.
                warned.append(address)
            else:
                guard(address)
        elif op.path == "interface/bridge/vlan" and path.vlan_id in _vlan_ids(op.key.get("vlan-ids")):
            if op.key.get("bridge") in path.parents:
                changed = names(op.fields.get("tagged")) ^ names(op.before.get("tagged"))
                off_path = not changed & (path.bridge_ports | path.parents)
                if op.action == "set" and set(op.fields) <= {"tagged", "comment"} and off_path:
                    warned.append(f"the bonds tagged on mgmt VLAN {path.vlan_id}")
                else:
                    guard(f"the bridge VLAN carrying mgmt VLAN {path.vlan_id}")
        elif op.action == "remove" and op.path.startswith("interface/") and op.key.get("name") in path.parents:
            guard(f"{op.key['name']}, the interface {mgmt} sits on")
        elif (what := on_path(op)) is not None:
            if op.action == "remove" or set(op.fields) & _STRUCTURE.get(op.path, set()):
                guard(f"{what} on the mgmt path")
            elif op.action != "add":
                warned.append(what)
    if core is not None:
        core_violations, core_warned = _core_checks(target, ops, core)
        violations += core_violations
        warned += core_warned
    warnings = []
    if warned:
        warnings.append(PlanWarning(code="mgmt_path", message=f"{target}: the mgmt path changes: {', '.join(warned)}."))
    return violations, warnings


# VRRP fields that change which router is the gateway, and those that change the group itself.
_VRRP_MOVES = {"priority", "interval", "preemption-mode"}


@dataclass
class CorePath:
    """What a core's session depends on beyond the mgmt VLAN: names of rows, from the intent."""

    loopback: str
    direct_port: str
    link_vlan: str
    # Every gateway on the mgmt VLAN: one per address family.
    mgmt_vrrps: frozenset[str]

    @property
    def address_interfaces(self) -> set[str]:
        return {self.loopback, self.direct_port, self.link_vlan, *self.mgmt_vrrps}


def _core_checks(target: str, ops: Sequence[Op], path: CorePath) -> tuple[list[str], list[str]]:
    violations: list[str] = []
    warned: list[str] = []

    def guard(what: str) -> None:
        violations.append(_violation(target, what))

    for op in ops:
        if _adoption_only(op):
            continue
        name = op.key.get("name")
        on = sorted(i for i in _interface_of(op) & path.address_interfaces if i)
        if op.path in ADDRESS_MENUS and on:
            what = f"an address on {', '.join(on)} ({op.key['address']})"
            if op.action == "set" and set(op.fields) <= _ADDRESS_STAYS:
                warned.append(what)
            else:
                guard(what)
        elif op.path == "interface/vlan" and name == path.link_vlan:
            if op.action == "set" and set(op.fields) <= {"mtu", "comment"}:
                warned.append(f"the core link {name}'s MTU")
            else:
                guard(f"the core link {name}")
        elif op.path == "interface/ethernet" and name == path.direct_port:
            if op.action == "remove" or "disabled" in op.fields:
                guard(f"the direct core link {name}")
            else:
                warned.append(f"the direct core link {name}")
        elif op.path == "interface/vrrp" and name in path.mgmt_vrrps:
            if op.action == "set" and set(op.fields) <= _VRRP_MOVES | {"comment"}:
                warned.append(f"the mgmt gateway {name}")
            else:
                guard(f"the mgmt gateway {name}")
    return violations, warned


def _gateway_warnings(target: str, ops: Sequence[Op]) -> list[PlanWarning]:
    moved = [
        f"{op.key['name']}'s {', '.join(sorted(set(op.fields) & _VRRP_MOVES))}"
        for op in ops
        if op.path == "interface/vrrp" and op.action == "set" and set(op.fields) & _VRRP_MOVES
    ]
    if not moved:
        return []
    return [PlanWarning(code="gateway_moves", message=f"{target}: a gateway can move: {', '.join(moved)}.")]


type Address = IPv4Address | IPv6Address


def _covered(net: IPv4Network | IPv6Network, by: Iterable[IPv4Network | IPv6Network]) -> bool:
    return any(inside(net, other) for other in by)


def _leaves_its_vlan(op: Op) -> bool:
    """The op takes a gateway's interface off its VLAN: it removes the VLAN or VRRP interface, or a set moves a VLAN
    interface to another VLAN ID or parent, or a VRRP interface to another interface."""
    if op.action == "remove":
        return op.path in ("interface/vlan", "interface/vrrp")
    if op.action != "set":
        return False
    moved = {"interface/vlan": {"vlan-id", "interface"}, "interface/vrrp": {"interface"}}
    return bool(set(op.fields) & moved.get(op.path, set()))


def _in_use_violations(
    target: str,
    ops: Sequence[Op],
    live: LiveState,
    in_use: Sequence[Address],
    *,
    public_ranges: Sequence[IPv4Network | IPv6Network] = (),
    leaf: bool = False,
) -> list[str]:
    """Removing a public subnet's gateway, moving it to another VLAN or interface, or narrowing the leafs' public
    range, while NetBox has addresses in use there. Growing a subnet or widening the range isn't removing anything. A
    gateway outside every public range NetBox still has can't be checked at all, so removing it is refused too."""
    added = {ip_interface(op.key["address"]).network for op in ops if op.action == "add" and op.path in ADDRESS_MENUS}
    vrrps = routeros_diff.live_rows(live, "interface/vrrp")
    # Interface name -> "remove" or "set". A VRRP interface goes where its VLAN interface goes.
    leaving = {op.key["name"]: op.action for op in ops if _leaves_its_vlan(op)}
    for r in vrrps:
        if r.get("interface") in leaving:
            leaving.setdefault(r.get("name") or "", leaving[r["interface"]])
    gateways = {r.get("name") for r in vrrps}
    doomed: dict[IPv4Network | IPv6Network, tuple[bool, str]] = {}  # network -> whether it's a gateway's, the verb
    for op in ops:
        if op.action == "remove" and op.path in ADDRESS_MENUS:
            doomed[ip_interface(op.key["address"]).network] = (op.key.get("interface") in gateways, "remove")
    # An address on an interface that leaves isn't always named by an op (it stays on one that moves): it's found
    # on the device.
    for path in ADDRESS_MENUS:
        for r in routeros_diff.live_rows(live, path):
            how = leaving.get(r.get("interface") or "")
            if how is not None and r.get("address"):
                verb = "remove" if how == "remove" else "move"
                doomed[ip_interface(r["address"]).network] = (r.get("interface") in gateways, verb)
    violations = []
    for net, (gateway, verb) in sorted(doomed.items(), key=lambda item: str(item[0])):
        if net.prefixlen == net.max_prefixlen or _covered(net, added):
            continue
        used = [a for a in in_use if a in net]
        if used:
            fix = "put the subnet back in NetBox" if verb == "remove" else "move the gateway by hand"
            violations.append(
                f"{target}: the plan {verb}s the gateway of {net}, which NetBox still has {len(used)} addresses in "
                f"({used[0]} first). Remove those first, or {fix}."
            )
        elif gateway and not net.is_link_local and not _covered(net, public_ranges):
            violations.append(
                f"{target}: the plan {verb}s the gateway of {net}, outside every public range NetBox has, so whether "
                f"addresses are still in use there can't be checked. Put the range back in NetBox, or {verb} the "
                "gateway by hand once nothing uses it."
            )
    if leaf and in_use:
        # The public range is the one bridge VLAN row that is a range, and a narrower range is a remove and an add:
        # the range is the row's key, and no render disables a row. A wider row replacing it removes nothing.
        kept = [
            _vlan_ids(op.key.get("vlan-ids")) for op in ops if op.path == "interface/bridge/vlan" and op.action == "add"
        ]
        for op in ops:
            vlans = op.key.get("vlan-ids") or ""
            if op.path != "interface/bridge/vlan" or "-" not in vlans or op.action != "remove":
                continue
            if any(_vlan_ids(vlans) <= other for other in kept):
                continue
            violations.append(
                f"{target}: the plan removes or narrows the public VLAN range {vlans}, while NetBox has "
                f"{len(in_use)} public addresses in use. Remove those first, or put the range back in NetBox."
            )
    return violations


def _comment_warnings(target: str, ops: Sequence[Op]) -> list[PlanWarning]:
    """Adopting a row sets its comment from NetBox, which loses a hand-written one that NetBox doesn't have.

    Ports are left out: their comment is derived from cabling, never written by hand in NetBox.
    """
    lost = []
    norm = " ".join
    for op in ops:
        before = op.before.get("comment")
        # Ordered rules are keyed by their comment, so they're never adopted.
        if op.path == "interface/ethernet" or op.action != "set" or not before or "comment" not in op.fields:
            continue
        if owned(before):
            continue
        if norm(comment_text(op.fields["comment"]).split()) != norm(before.split()):
            lost.append(f'"{before}"')
    if not lost:
        return []
    text = ", ".join(dict.fromkeys(lost))
    return [
        PlanWarning(
            code="comment_replaced",
            message=f"{target}: hand-written comments are replaced: {text}. Put them in NetBox first to keep them.",
        )
    ]


def _draft(
    target: str,
    desired: list[Resource],
    live: LiveState,
    menus: Sequence[str],
    mgmt: str,
    mgmt_vlan_id: int,
    *,
    carriers: set[str] | None = None,
    core: CorePath | None = None,
    in_use: Sequence[Address] = (),
    public_ranges: Sequence[IPv4Network | IPv6Network] = (),
    leaf: bool = False,
) -> tuple[PlanDraft, list[Op]]:
    result = routeros_diff.diff(desired, live, menus)
    ops = list(result.ops)
    # The plan must converge (docs/03-pipeline-and-validation.md#pipeline): applied to the live state, it leaves
    # nothing to plan. One that doesn't would be applied, fail the engine's own check, and roll back.
    left = routeros_diff.diff(desired, routeros_diff.simulate(live, ops, menus), menus).ops
    if left:
        raise routeros_diff.LiveStateError(
            [
                f"The plan for {target} wouldn't make it match NetBox: {left[0].describe()} would still differ "
                f"({len(left)} in all). That's a fault in sharpwire's diff, not in the device, so nothing was planned."
            ]
        )
    violations, warnings = _mgmt_checks(target, ops, mgmt_path(desired, live, mgmt, mgmt_vlan_id, carriers), core)
    violations += _in_use_violations(target, ops, live, in_use, public_ranges=public_ranges, leaf=leaf)
    warnings += _gateway_warnings(target, ops)
    warnings += _comment_warnings(target, ops)
    draft = PlanDraft(
        target=target,
        ops=result.ops,
        inverse_ops=routeros_diff.inverse(live, result.ops, menus),
        fingerprint=fingerprint(live, menus),
        warnings=tuple(warnings),
        guard_violations=tuple(violations),
        unmanaged=result.unmanaged,
    )
    return draft, ops


def plan_core(network: Network, core: Core, live: LiveState) -> PlanDraft:
    f = network.fabric
    mgmt, link = core.vlan_interface(f.mgmt_vlan_id), core.vlan_interface(f.core_link_vlan_id)
    assert mgmt is not None and link is not None  # The model's validation requires them.
    path = CorePath(
        loopback=core.loopback.interface,
        direct_port=core.direct.port.name,
        link_vlan=link.name,
        mgmt_vrrps=frozenset(vrrp_name(g) for g, _ in network.gateways_on(core) if g.vlan_id == f.mgmt_vlan_id),
    )
    desired = render_core(network, core)
    draft, ops = _draft(
        core.name,
        desired,
        live,
        CORE_MENUS,
        mgmt.name,
        f.mgmt_vlan_id,
        core=path,
        in_use=f.public_addresses_in_use,
        public_ranges=f.public_ranges,
    )
    order = _order_warning(network, core, ops, live)
    if order is not None:
        draft = draft.model_copy(update={"warnings": (*draft.warnings, order)})
    unpinned = unpinned_connections(live) if BGP_CONNECTIONS in live else []
    if unpinned and any(op.action == "add" and op.path in ADDRESS_MENUS for op in ops):
        violation = (
            f"{core.name}: the plan adds an address while BGP connections {', '.join(unpinned)} have no local.address, "
            "so they could move to it and drop. Pin them by hand first."
        )
        return draft.model_copy(update={"guard_violations": (*draft.guard_violations, violation)})
    return draft


def _order_warning(network: Network, core: Core, ops: Sequence[Op], live: LiveState) -> PlanWarning | None:
    """The advised order for the core pair (docs/05-apply-and-rollout.md#rollout): a change to existing gateways goes to
    the backup first, a new gateway to the core with the higher priority first. Advised, not enforced."""
    other = next((c for c in network.cores if c.name != core.name), None)
    if other is None:
        return None
    vrrp = {vrrp_name(g): g for g, _ in network.gateways_on(core)}
    masters = {r.get("name") for r in routeros_diff.live_rows(live, "interface/vrrp") if is_true(r.get("master"))}
    changed: set[str] = set()
    added: set[str] = set()
    # A gateway also restarts when its VLAN interface's addresses or MTU change (docs/04-drivers.md).
    on_vlan: dict[str, set[str]] = {}
    for r in routeros_diff.live_rows(live, "interface/vrrp"):
        on_vlan.setdefault(r.get("interface") or "", set()).add(r.get("name") or "")
    for op in ops:
        if _adoption_only(op):
            continue
        if op.path == "interface/vrrp":
            (added if op.action == "add" else changed).add(op.key["name"])
        elif op.path in ADDRESS_MENUS and op.action != "add":
            for i in _interface_of(op):
                changed |= {i} if i and i.startswith("vrrp") else on_vlan.get(i or "", set())
        elif op.path == "interface/vlan" and op.action == "set":
            changed |= on_vlan.get(op.key.get("name", ""), set())
    first = [f"{core.name} is master of {name} now" for name in sorted(changed & masters)]
    higher = []
    for name in sorted(added):
        gateway = vrrp.get(name)
        mine, theirs = (gateway.member(core.name), gateway.member(other.name)) if gateway else (None, None)
        if mine is not None and theirs is not None and theirs.priority > mine.priority:
            higher.append(name)
    if not first and not higher:
        return None
    parts = []
    if first:
        parts.append(f"apply {other.name}'s plan first ({'; '.join(first)}), then this one")
    if higher:
        # This core can't see whether the other has the new gateway yet: say what must be true.
        parts.append(f"make sure {other.name} has {', '.join(higher)} first: it has the higher priority")
    return PlanWarning(code="core_order", message=f"{core.name}: {'; and '.join(parts)}.")


def plan_leaf(network: Network, leaf: Leaf, live: LiveState) -> PlanDraft:
    desired = render_leaf(network, leaf)
    # Only the peer-link and the bonds to the cores carry the session; a node's bond doesn't. A bond the device has
    # on the core link VLAN goes to a core whatever NetBox says now, so removing it is guarded too.
    carriers = {leaf.peer_link.name} | {b.name for b in leaf.bonds if b.peer in network.core_by_name}
    for r in routeros_diff.live_rows(live, "interface/bridge/vlan"):
        if r.get("bridge") == leaf.bridge and network.fabric.core_link_vlan_id in _vlan_ids(r.get("vlan-ids")):
            carriers |= names(r.get("tagged")) - {leaf.bridge}
    draft, ops = _draft(
        leaf.name,
        desired,
        live,
        LEAF_MENUS,
        leaf.mgmt.name,
        leaf.mgmt.vlan_id,
        carriers=carriers,
        in_use=network.fabric.public_addresses_in_use,
        leaf=True,
    )
    warnings = list(draft.warnings)
    peer_link = leaf.peer_link.name
    rendered_vlans = {r.key_dict["vlan-ids"]: dict(r.fields) for r in desired if r.path == "interface/bridge/vlan"}
    mlag = peer_vlans = False
    changed_vlans: list[str] = []
    for op in ops:
        if _adoption_only(op):
            continue
        bond = op.path == "interface/bonding" and (op.key == {"name": peer_link} or "mlag-id" in op.fields | op.before)
        port = op.path == "interface/bridge/port" and op.key.get("interface") == peer_link
        bridge = op.path == "interface/bridge" and "mlag-peer-port" in op.fields | op.before
        if bridge or bond or port:
            mlag = True
        elif op.path == "interface/bridge/vlan":
            vlan = op.key["vlan-ids"]
            if op.action == "set" and set(op.fields) <= {"tagged", "comment"}:
                # Only the peer-link joining or leaving the VLAN; other bonds coming and going don't count.
                touched = names(op.fields.get("tagged")) ^ names(op.before.get("tagged"))
            else:
                touched = names(op.fields.get("tagged")) | names(op.before.get("tagged"))
                touched |= names(rendered_vlans.get(vlan, {}).get("tagged"))
            if peer_link in touched:
                peer_vlans = True
                changed_vlans.append(vlan)
    if mlag:
        warnings.append(
            PlanWarning(code="leaf_mlag", message=f"{leaf.name}: the MLAG config or the peer-link changes.")
        )
    if peer_vlans:
        vlans = sorted(changed_vlans, key=_sort_vlan)
        warnings.append(
            PlanWarning(
                code="leaf_peer_link_vlans",
                message=f"{leaf.name}: the peer-link's VLANs change ({', '.join(vlans)}).",
            )
        )
    return draft.model_copy(update={"warnings": tuple(warnings)})


def _sort_vlan(value: str) -> tuple[int, str]:
    return (min(_vlan_ids(value), default=0), value)

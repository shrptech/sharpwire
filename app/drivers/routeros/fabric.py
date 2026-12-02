"""Checks across targets on live state (docs/03-pipeline-and-validation.md#against-live-state).

Drift shows a device that differs from NetBox. These show what drift can't: two devices that disagree with each
other, rows sharpwire doesn't manage, and runtime state. Pure: the intent and each readable target's live state in,
problems out. They never add ops to a plan.
"""

from collections.abc import Mapping

from app.drivers.routeros.diff import LiveState, live_rows
from app.intent.models import Network

# Check name -> what it's about, for the alert's topic (`fabric:<check>`).
CHECKS = ("vrrp-master", "leaf-vlans", "mlag", "bgp-local-address")

BGP_CONNECTIONS = "routing/bgp/connection"


def _true(value: str | None) -> bool:
    return value in ("true", "yes")


def _rows(live: LiveState, path: str) -> list[Mapping[str, str]]:
    return [r for r in live_rows(live, path) if r.get("dynamic") != "true"]


def vlan_ids(value: str | None) -> set[int]:
    """`10`, `10,20` or `200-299`, as RouterOS writes bridge VLAN IDs."""
    ids: set[int] = set()
    for part in (value or "").split(","):
        low, _, high = part.strip().partition("-")
        if low.isdigit() and (not high or high.isdigit()):
            ids.update(range(int(low), int(high or low) + 1))
    return ids


def live_problems(network: Network, live: Mapping[str, LiveState]) -> dict[str, list[str] | None]:
    """Each check's problems ([] when it passes), or None when a target it needs couldn't be read."""
    return {
        "vrrp-master": _vrrp_master(network, live),
        "leaf-vlans": _leaf_vlans(network, live),
        "mlag": _mlag(network, live),
        "bgp-local-address": _bgp_local_address(network, live),
    }


def _vrrp_master(network: Network, live: Mapping[str, LiveState]) -> list[str] | None:
    cores = [c.name for c in network.cores]
    if not cores or any(c not in live for c in cores):
        return None
    masters: dict[str, list[str]] = {}
    for core in cores:
        for r in _rows(live[core], "interface/vrrp"):
            name = r.get("name") or ""
            masters.setdefault(name, [])
            if _true(r.get("master")):
                masters[name].append(core)
    problems = []
    for name, on in sorted(masters.items()):
        if len(on) > 1:
            problems.append(f"Gateway {name} has {len(on)} masters ({', '.join(on)}): the cores can't hear each other.")
        elif not on:
            problems.append(f"Gateway {name} has no master: nothing answers for its address.")
    return problems


def _leaf_vlans(network: Network, live: Mapping[str, LiveState]) -> list[str] | None:
    if any(name not in live for name in (*(c.name for c in network.cores), *(lf.name for lf in network.leafs))):
        return None
    problems = []
    for leaf in network.leafs:
        tagged: dict[int, set[str]] = {}
        for r in _rows(live[leaf.name], "interface/bridge/vlan"):
            if r.get("bridge") != leaf.bridge or _true(r.get("disabled")):
                continue
            for vid in vlan_ids(r.get("vlan-ids")):
                tagged.setdefault(vid, set()).update(n for n in (r.get("tagged") or "").split(",") if n)
        for core in network.cores:
            bonds = [b.name for b in leaf.bonds if b.peer == core.name]
            needed = {leaf.peer_link.name, *bonds}
            # VLAN interfaces on the core's bridge only: one on another port (transit, say) isn't the leafs' to carry.
            vids = sorted(
                {
                    int(r["vlan-id"])
                    for r in _rows(live[core.name], "interface/vlan")
                    if r.get("vlan-id") and r.get("interface") == core.bridge and not _true(r.get("disabled"))
                }
            )
            for vid in vids:
                missing = sorted(needed - tagged.get(vid, set()))
                if missing:
                    problems.append(
                        f"{leaf.name} doesn't carry VLAN {vid} of {core.name} on {', '.join(missing)}: "
                        "VMs there have no gateway through that core."
                    )
    return problems


def _mlag(network: Network, live: Mapping[str, LiveState]) -> list[str] | None:
    if len(network.leafs) != 2 or any(leaf.name not in live for leaf in network.leafs):
        return None
    problems = []
    seen = []
    for leaf in network.leafs:
        bonds = {
            (r.get("name"), r.get("mlag-id"))
            for r in _rows(live[leaf.name], "interface/bonding")
            if r.get("mlag-id") not in (None, "", "none")
        }
        seen.append(bonds)
        bridge = next((r for r in _rows(live[leaf.name], "interface/bridge") if r.get("name") == leaf.bridge), None)
        if bridge is None or bridge.get("mlag-peer-port") in (None, "", "none"):
            problems.append(f"{leaf.name}'s bridge {leaf.bridge} has no MLAG peer port.")
    a, b = seen
    for name, mlag_id in sorted(a ^ b, key=str):
        on = network.leafs[0].name if (name, mlag_id) in a else network.leafs[1].name
        problems.append(f"Only {on} has MLAG bond {name} with mlag-id {mlag_id}: the pair doesn't form that LAG.")
    return problems


def _bgp_local_address(network: Network, live: Mapping[str, LiveState]) -> list[str] | None:
    cores = [c.name for c in network.cores]
    if any(c not in live or BGP_CONNECTIONS not in live[c] for c in cores):
        return None
    problems = []
    for core in cores:
        unpinned = unpinned_connections(live[core])
        if unpinned:
            problems.append(
                f"{core} has BGP connections without local.address ({', '.join(unpinned)}): adding an address can "
                "move them and drop them. Pin them by hand."
            )
    return problems


def unpinned_connections(live: LiveState) -> list[str]:
    """BGP connections on the device with no local.address: RouterOS picks their source, and picks again."""
    return sorted(
        r.get("name") or "?"
        for r in _rows(live, BGP_CONNECTIONS)
        if not r.get("local.address") and not _true(r.get("disabled"))
    )

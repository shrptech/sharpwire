# 3. Pipeline and validation

Dec 1, 2026 · Draft

Push and drift detection share one pipeline: a non-empty plan means the target differs from NetBox, whatever the cause.

## Pipeline

1. **Build intent.** Read NetBox into the intent model ([Intent model](02-intent-model.md)).
2. **Validate.** Per-target checks and cross-target checks on the intent. The hard guards run on the diff's ops (step 6).
3. **Render.** The driver turns intent into its own objects. For RouterOS: resources keyed by natural keys, never `.id`.
4. **Fetch live state.** Read via RouterOS REST. Normalize, then drop dynamic entries and the driver's baseline.
5. **Diff.** Object-level add, set and remove, plus move ops for ordered lists. Ops are sorted by dependency and make-before-break: adds and sets first, referenced objects before the objects that use them, then removes, dependents first. A `set`, `remove` or `move` names its row by the key as the device spells it (an IPv6 address, the order of a list), since a write finds its row by exact match. The inverse ops come from simulating the plan on the live state and diffing back to it. The same simulation checks that every plan converges: diffing its result against the render must give no ops, and a plan that doesn't is refused as a fault in the diff, since applying it could only end in a rollback.
6. **Plan.** Hashed. Its ops, inverse ops, diff and fingerprint never change once stored; its status, warnings and guard violations do ([lifecycle](#plan-lifecycle)). It holds the NetBox changelog position it was built from, a live-state fingerprint, ordered ops, inverse ops, a readable diff, and any [plan warnings](02-intent-model.md#plan-warnings).

Each driver pins the RouterOS versions it supports and refuses to plan against anything else.

## Plan lifecycle

- **One open plan per target.** A new plan supersedes the target's previous unapproved one. The same plan seen again (same hash: target, ops and live-state fingerprint) is kept, so drift seen every 5 minutes is one plan. An empty plan supersedes the open one with nothing: the target is back in sync.
- **One kind of plan.** sharpwire doesn't classify plans as intent or drift. The plan records the NetBox changelog position it was built from, so the approver can look up what changed in NetBox since; showing those entries in the plan comes [later](later.md).
- **Rejection.** A rejected plan is recorded by its hash, and the same hash isn't raised again while the device and NetBox stay as they were. Once the target is seen in any other state (in sync, or another plan), the rejection is over: the same drift coming back later is a new plan. A plan can't be rejected, or asked to apply again, while it's being applied.
- **Approved.** An approved plan stays the target's current plan while the same plan is seen again. A different one supersedes it, so an approval is for exactly one plan. After an apply it ends `applied` (kept) or `failed` (rolled back or interrupted); the runs that applied it are recorded with it. A run only ever ends an approved plan: one closed meanwhile keeps its status.
- **Stale.** If the device or NetBox changed before apply, the approval is void and the recomputed plan needs a fresh one ([Stale check](05-apply-and-rollout.md#stale-check)).
- **Mid-apply.** A reconcile doesn't plan a target with an apply in progress, and drops what it read if an apply started or ended while it was reading: the apply stores its run, and the reconcile its plan, under the same lock on the target's row.
- **Seen again.** A plan found again unchanged (same hash) takes the guard violations and warnings of today's draft: what the guards see (NetBox's addresses in use, the BGP connections, which core is master) can change without the ops changing. An approved plan that now breaks a guard goes back to open, its approval and apply request void. A new warning doesn't void the approval, but an apply that finds one the plan doesn't show yet stores it and is refused, so nobody applies past a warning they couldn't have read ([stale check](05-apply-and-rollout.md#stale-check)).

## Validation

### Per target

- Schema, and every address inside its VLAN's prefix of the same family. An address in a family the VLAN has no prefix for is rejected.
- No duplicate addresses or VLAN IDs.
- MTU: every port's `l2mtu` is at least its MTU + 4, and a bond member's at least its bond's MTU + 4; no VLAN interface has a larger MTU than its bond (on a leaf, than the smallest of its bonds).
- Each leaf's `mlag-id`s are unique; a fabric bond has no untagged VLAN; a core's loopback is on `lo`; every VLAN interface is on the device's bridge.
- NetBox data in the wrong shape is a problem to fix in NetBox like any other: a device or FHRP group without a name, an FHRP assignment without a priority, an `l2mtu` or `mlag_id` that isn't a whole number. Anything else the builder can't read is reported as one general problem, with the detail in the controller's log.

### Cross-target

These checks are the main reason to drive the whole network from one model. Each one guards a failure the network doc calls out, often one the devices can't detect. Most are implemented in `app/intent/models.py`.

| Rule | Guards against |
| --- | --- |
| Each core has exactly one interface on mgmt and on every public VLAN that has a subnet | A gateway with no backup |
| No core has an address of its own on mgmt or a public VLAN, only the virtual one ([why](network/public-vlan-vrrp.md#step-2-cores)). The exception is the link-local /32 IPv4 VRRP needs, which every core has on each VLAN with an IPv4 subnet, and nowhere else | Replies dropped by a stateful filter; mgmt traffic offloaded past the firewall |
| Each core has one loopback /128, its primary IPv6, inside the loopback prefix | No way to reach one core in particular |
| On each of those VLANs, both cores' interfaces are assigned to the same FHRP groups: one per family the VLAN has a subnet in, each with protocol `vrrp3`, a VRID 1–255 that no other group on the VLAN has, and exactly one virtual address. The VLAN's groups for one family never number more than one | Two masters for one gateway, or none |
| Every subnet has exactly one virtual address, inside it with the subnet's mask, that isn't also assigned to a device | No gateway, a master with no route onto the VLAN, or a duplicate address |
| The two priorities differ, and both are 1–254 | An undefined master; 255 means "owner", which ignores preemption |
| Public VLANs lie inside the VLAN group's range, and the range excludes the mgmt VLAN | VLANs the leafs don't carry; mgmt reachable from VMs |
| Public subnets fall inside a public range and don't overlap | Subnets that aren't announced upstream |
| No public subnet or public range overlaps the mgmt subnet, the core link VLAN's prefix, the direct link's subnet or the loopback prefix | Mgmt or a core link reachable from VMs |
| Every bond carries mgmt; the core link VLAN is on the core bonds and the peer-link only, and no leaf has an interface on it; the peer-link carries every VLAN any bond carries | Both cores master, or VMs without a gateway; a tenant on the core link |
| The same bonds, `mlag-id`s, peers and VLANs on both leafs; the peer-link is not an MLAG bond, and neither is a core's bond (no `mlag_id` on it) | MLAG not forming one LAG; an `mlag-id` on the bond that carries a core's mgmt |
| Each leaf has exactly one bond to each core, each core's bond has a member on each leaf, and each leaf has an active mgmt address | A NetBox edit taking a core's mgmt and VLANs away with only a warning; no way to reach a leaf |
| Exactly two cores, each with a direct cable to the other | No pair to fail over to |

### Against live state

The rules above check NetBox. Every reconcile also checks the network as the devices have it, once it has read every managed target: drift shows a device that differs from NetBox, but not two devices that disagree with each other, rows sharpwire doesn't manage, or runtime state. The checks read the rows they need read only, and never add ops to a plan.

| Check | Guards against |
| --- | --- |
| Each gateway (a VRRP interface name on the cores) has exactly one master | Two masters after a split, or no gateway |
| Every VLAN a core has a VLAN interface on, hand-made ones included, is in a bridge VLAN row on both leafs, tagged on the peer-link and on the bond to that core | A VLAN the leafs drop: VMs without a gateway, or both cores master |
| The leafs agree: the same MLAG bonds with the same `mlag-id`s, and both bridges' `mlag-peer-port` set | MLAG not forming one LAG |
| Every BGP connection on a core has `local.address` | A session moving to a new source address when an address is added, and dropping. A plan that adds an address to that core is also rejected ([hard guards](#hard-guards)) |

Each failing check is one alert (topic `fabric:<check>`), withdrawn when the check passes again. A check that needs a target that couldn't be read is skipped that run: the target has its own alert.

### Hard guards

A plan is rejected, with no way to override, if it:

- changes what the controller's management session depends on, now or once applied: the mgmt VLAN interface and its addresses; on a core **the loopback (`lo` and its /128, the address sharpwire connects to), the core-link interfaces and their addresses (the direct port and the core link VLAN interface, which carry the session to the core that isn't master)**, the bond under mgmt and the bond's member ports, **and the VRRP interface and virtual address of every gateway on the mgmt VLAN (one per family)**; on a leaf the bridge, the bridge VLAN rows carrying the mgmt VLAN, and the peer-link and the bonds to the cores, with their bridge ports and member ports. A node's bond carries mgmt too, but not the controller's session, so it isn't on the path. Removing any of those, changing a loopback or core-link address, changing a bond's mode or members, disabling one, a bridge's VLAN filtering, the mgmt bridge VLAN (other than only adding or removing a node's bond in its tagged list, which a new or removed node needs and is a warning), a carrying bridge port's bridge or frame types, or the mgmt VRRP's interface, VRID, version or protocol is rejected. Other changes on the path (MTU, LACP rate, VRRP priority, and `advertise` on an address, which NetBox can't express) are a [warning](02-intent-model.md#plan-warnings). Adopting one of these rows, by setting only sharpwire's marker, is allowed;
- would leave a redundancy group (the core pair, the leaf pair) with no healthy member, for example by touching both cores in one step. This one is enforced when an apply starts, by the pair check ([rollout](05-apply-and-rollout.md#rollout)), not on the plan;
- adds an address to a core that has a BGP connection without `local.address` on live state;
- removes a public VLAN that is still in use from a core or the leafs (its interface, addresses, VRRP or bridge VLAN row): NetBox holds IP addresses in the subnets on the device now, other than the cores' own and the virtual ones. The subnet comes from the device's gateway address that the plan removes, since NetBox may no longer have it; moving a gateway within its subnet isn't a removal. Growing a subnet isn't a removal either. Moving a gateway's VLAN interface to another VLAN ID or parent, or its VRRP interface to another interface, is guarded like a removal: its addresses go with it, off the VLAN the VMs are on. On a leaf, removing or narrowing the public range row is guarded while NetBox has any address in use in the public ranges; widening it isn't. A gateway whose subnet lies outside every public range NetBox still has can't be checked, so removing it is refused too: put the range back, or remove the gateway by hand. Without this, deleting a VLAN in NetBox would remove the gateway under running VMs.

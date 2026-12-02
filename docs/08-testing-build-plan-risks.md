# 8. Testing, build plan and risks

Dec 1, 2026 · Draft

## Testing

- **Unit and golden tests.**
  - Each driver's output is compared with golden files rendered from NetBox-shaped fixtures; the goldens follow the [network doc](network/public-vlan-vrrp.md)'s examples, in the builder's canonical order (`tests/golden/`).
  - Every cross-target rule has a failing fixture.
  - The intent builder is tested from a GraphQL snapshot captured from NetBox 4.7.5 with the plugin, seeded with the network doc's example (`tests/fixtures/netbox/`). It must build exactly the hand-written example network, and render the same golden files.
- **Containerlab in CI.** Two CHRs act as cores. Every driver change must pass:
  - render → apply → re-read gives an empty diff;
  - a withheld disarm makes the target revert;
  - VRRP: one master per VLAN and family, takeover when the master stops, no preemption when it returns.
- **Failover tests** on a site before it carries customers, and after a design change ([failover tests](11-failover-tests.md)).
- **Physical lab.** CRS hardware for MLAG, LACP, `l2mtu`, the range bridge VLAN row and the VRRP filter. RouterOS upgrades are validated here before a pinned version moves. The leaf tests have no capture of a real CRS317 yet: their live rows are built from the same defaults table the diff uses (`tests/drivers/routeros_device.py`), so they can't catch a wrong default. Capture a leaf, as `tests/fixtures/routeros/` does for a core, before leaf apply.

Until containerlab is in CI, the CHR lab in `spikes/routeros/` is run by hand.

## Build plan

The goal of phase 1 is getting config from NetBox to the MikroTik devices. Drift detection ships first, read-only, so the diff engine is proven before sharpwire writes anything.

**Done**, for the EVPN design, and kept: the NetBox plugin, the intent builder, the RouterOS render, diff, plan and REST fetch, and targets, plans, alerts, the job queue, reconcile and the JSON API. The node helper (`node/`) is done too, and waits for [Proxmox targets](later-proxmox.md).

1. **Spikes:**
   - on a CHR pair: the REST defaults. **Done:** IPv4 VRRP (it needs a link-local /32 of the core's own) and failover without preemption, and `mlag-peer-port`. **Done on hardware** for IPv6: a backup that takes no traffic, and the firewall on the VRRP route with L3 offload on;
   - on hardware: REST with MLAG, the range bridge VLAN row, the protocol 112 filter, STP edge settings, `l2mtu`;
   - on a PVE node: that the VLAN zone keeps VMs off VLAN 10, which `vmbr0` carries for mgmt.
2. **Intent rework (done):** public VLANs, one FHRP group per family, the VLAN group, the core bridge, the core loopbacks and both core links in the model, builder, GraphQL query, validation, provisioning and seed; the underlay, handoff, node ASNs and node loopbacks out. Re-capture the NetBox snapshot.
3. **RouterOS rework (done):** render the core bridge, VRRP, the loopback, the core links and the range row, and drop the BGP, BFD and filter rows from the render. The diff keeps its routing menus and everything for ordered menus (`move` ops, `.nextid` order, the chain checks) for step 6: no render emits a routing row and no role reads those menus for the diff, so only tests reach that code today. Extend the mgmt hard guard to VRRP, the loopback and the core links, let it accept a node's bond added to or removed from a leaf, and add the in-use guard (done).
4. **Cross-target validation against live state (done),** on every reconcile: one master per gateway, the leafs carrying every core VLAN, the MLAG pair agreeing, and `local.address` on every BGP connection ([checks](03-pipeline-and-validation.md#against-live-state)).
5. **Core apply (done):** the engine (stale check, export, armed rollback, health checks, guarded disarm; done, proven on the CHR lab), runs with the per-target lock, the pair check, the advised core order and crash recovery (done), approvals and the audit log, Kanidm login, and the server-rendered UI.
6. **BGP from NetBox:** upstream and core-to-core sessions with their filters, read from `netbox_bgp`, once core apply is proven ([later](later.md#core-intent-beyond-v1)). Until then they're by hand.
7. **Leaf apply**, after the hardware spikes.
8. **Bring up the public network** through sharpwire, in the lab and then in production.

What follows v1 is in [later](later.md).

## Risks

| Risk | Mitigation |
| --- | --- |
| A VM takes over a gateway with VRRP or ARP | The leaf VRRP filter, and the PVE firewall on every NIC ([Isolation](network/public-vlan-vrrp.md#isolation)) |
| A core keeps the gateways after losing its upstream | iBGP between the cores over a direct link, with VLAN 4000 over the leafs as a second path |
| RouterOS picks a new source address for a BGP session when an address is added | `local.address` on every connection, checked before the plan and after it |
| A change is kept although its rollback already fired | The change, the pending rollback and the time left are checked before disarming |
| A push to both cores breaks every gateway | One core at a time, with the pair checked in between |
| Proxmox is set up by hand, so a wrong `bridge-vids` or VNet tag goes unseen | Few objects and one procedure, until [Proxmox targets](later-proxmox.md) |
| RouterOS has no atomic commit; a one-shot rollback misses its time while the router is down; `/execute` returns 200 on errors | The rollback is armed before the first op, with a second `startup` entry; `ret` is checked every time; CI rollback tests |
| RouterOS REST and BGP behaviour change between 7.x releases | Pinned versions; hardware lab gate |
| A missing VLAN on the peer-link gives two masters, or VMs with no gateway | The leaf VLAN rule, checked continuously against live state |
| The operator applies a multi-target procedure in the wrong order | Each plan's validation rejects references to things that don't exist yet; the stale check |
| Nothing pages in v1 | Acceptable while changes are human-driven; Alertmanager comes first [later](later.md#alerting-and-credentials) |

## Open questions

- [ ] Whether MLAG's ICCP runs untagged on the peer-link: the render admits only tagged frames there, which may block it. Check on the CRS317 pair before leaf apply.
- [ ] Make-before-break that hasn't been tried on a device: a gateway address whose mask changes on the same interface (the new address is added while the old one is still there), the leafs' public range widening (two bridge VLAN rows overlap for a moment), and an `mlag-id` taken by a new bond before the old bond is removed. The simulation converges; RouterOS may refuse the add. Check on the CHR and the CRS317 pair.
- [ ] How a CRS317 shows a bond without an `mlag-id`, and that `unset` clears one ([drivers](04-drivers.md#routeros-cores-and-leafs)). And the rollback script's escape for control characters other than line breaks and tabs (`\XX`), which is from RouterOS's manual and not tried.
- [ ] Leaf STP priority, ICCP values and the VRRP filter, to be written into the [rules](02-intent-model.md#routeros) when the leafs are first configured.
- [ ] The cores' certificates name only their cloud DNS names: the driver needs a name override, or certificates that cover the loopbacks.
- [ ] The network doc's [open questions](network/public-vlan-vrrp.md#open-questions).
- [ ] A plan that changes BGP next hops re-sends full tables, and the other core takes several minutes to settle: longer than the fixed 5-minute rollback. A longer timer for such plans, before [build step 6](#build-plan).
- [ ] One operator identity: should sharpstack's platform admins also log in with Kanidm?
- [ ] A short CLI alias (`swire`?).

Phase 2 questions are in [later](later.md#phase-2-risks-and-open-questions).

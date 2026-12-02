# 5. Apply and rollout

Dec 1, 2026 · Draft

Every push that can affect the management path arms a rollback on the target before changing anything, so a lost session reverts itself. The rollback fires at T+N unless it's disarmed first: **5 minutes on RouterOS**. If health checks are still running at T+N, the rollback fires and the run is recorded as failed.

## Stale check

At apply time the controller rebuilds the intent from NetBox, re-reads the target and plans again. If the plan's hash changed, because the device or NetBox changed, the plan is stale: its approval is void and the recomputed plan needs a fresh one. The engine checks the live-state fingerprint once more right before it arms.

## RouterOS

RouterOS has no candidate config and no commit-confirm.

1. Take an export: `POST /rest/execute {"script":"/export","as-string":""}` returns it in `ret`.
2. Upload a rollback script built from the plan's inverse ops. Each op runs in its own `:do { } on-error={ }`, so it restores what it can after a partial apply. When it runs, the script removes both scheduler entries and leaves a marker (a comment).
3. Arm **two** scheduler entries: one-shot at T+N, and `start-time=startup`. A one-shot whose time passes while the router is down never fires; the `startup` entry covers a reboot.
4. Apply the ops via REST in plan order.
5. Open a new session to prove reachability, then run health checks.
6. Disarm by removing both entries.

Before disarming, the controller checks three things, and rolls back if any fails:
- **the change is there:** every field the plan set reads back as planned. Healthy isn't enough: a rollback that already fired leaves a healthy network without the change;
- **the rollback is still pending**, on the device;
- **there's time left.** Health checks have a deadline well inside T+N, and a check that overruns fails the run. Disarming is followed by one more look that the change is still there.

All three come from a run by hand where slow checks overran the timer, the rollback fired, and the run was reported as kept.

The rollback script is uploaded and parse-checked (`:parse`) before arming: if it doesn't parse, nothing is armed or changed. It isn't dry-run, since running it marks it as fired.

Whether a rollback fired is read from the marker, never from `run-count`, which resets at boot. All of this was verified on RouterOS 7.25.1 (`spikes/routeros/FINDINGS.md`).

**Known limit:** the inverse of a remove re-adds the row with only the fields sharpwire manages. Before applying, every row the plan removes is read in full and kept in the run's record with the export, so a person can restore its other fields (a hand-set hold-time, say), but the rollback doesn't.

The engine is `app/drivers/routeros/apply.py`. On the CHR lab (7.25.1) a kept run, a run whose third op RouterOS refused (rolled back by the real script), and a run left to its 40-second timer (the device reverted it on its own) all ended as planned.

## Health checks

Checks run from new connections, over every management path there is, and measure from inside the network: a device's own pings, not only the controller's. BGP sessions are compared by when they started and by their local address, not only by whether they're up, because a session that dropped and came back looks healthy. A drop is watched past BGP's hold time.

Pings come from the device itself (`/ping`), which needs the service account's `test` policy.

1. **Baseline.** Before applying, record the checks below.
2. **Must pass:** the management path (a new session works; the address sharpwire connects to is unchanged, a core's loopback or a leaf's mgmt address, and so are the mgmt gateway and the default route).
3. **No regressions:** nothing up in the baseline may go down, except what the plan removes.
4. **Everything else is reported, not gated.** New sessions the plan adds, and failures that were already there before the apply, appear in the run's result. They don't trigger the rollback. The operator checks new sessions at the end of a procedure.

| Target | Checked |
| --- | --- |
| Core | A new API session to the loopback; its rendered ports, bond, bridge and VLAN interfaces running; every rendered VRRP interface master or backup; pings from the core to the other core over both links and to the mgmt gateway; every BGP session still up and not restarted (read only). On each VLAN and family exactly one master across the pair: the next reconcile's [check](03-pipeline-and-validation.md#against-live-state) |
| Leaf | API; MLAG peer; bond members; bridge VLANs as rendered; both cores' VRRP still agreeing on one master |

The pair checks need the other core, so they read it too. A switched master isn't a failure in itself: with no preemption, it stays switched.

## Rollout

Each target has a lock: a session-level Postgres advisory lock (`pg_advisory_lock`) on the apply worker's own connection, released automatically if the worker dies. A reconcile doesn't re-plan a target with an apply in progress.

Redundant members roll out one at a time: for a change to existing gateways, the core that is backup now first, then the master; for new VLANs, the core with the higher priority first; leaf A, then leaf B once MLAG is back. **sharpwire advises this order and doesn't enforce it** (decided Dec 2, 2026): a core's plan that changes a gateway it's master of now, or adds one it has the lower priority for, carries the warning `core_order` naming the core to apply first.

**An apply to a core is refused while the pair isn't healthy** (decided Dec 2, 2026): the other core has an apply in progress, its last run wasn't kept, it can't be read, or a gateway has two masters or none. Fix the pair first. A failure halts the rollout and leaves the rest untouched.

## v1 procedures

Every target gets its own plan, and the operator applies them in this order. [Change sets](later.md#change-sets) will automate the order later.

**Add a public VLAN:**
1. NetBox: the VLAN in the public group, its prefixes, each core's VLAN interface and addresses, an FHRP group per family with its virtual address, and its assignments with priorities.
2. Cores: the one with the higher priority, then the other. With no preemption, the first core to bring the gateway up keeps it. The leafs need nothing, because they carry the whole range.
3. Check the gateway answers, then create the VNet in Proxmox by hand ([network doc Step 4](network/public-vlan-vrrp.md#step-4-sdn)).
4. Link the VLAN in sharpstack.

**Remove a public VLAN:** the reverse. The hard guard blocks the core plans until NetBox holds no VM addresses in its subnets.

**Remove a node:** NetBox first: its leaf bonds go, and the node's addresses. Then leaf A, then leaf B. Taking a node's bond out of the mgmt VLAN row is a plan warning, not a guard.

**Add a node:** NetBox: the node, its cabling and its leaf bonds with `mlag-id`. Then leaf A, leaf B, and the node itself by hand.

## Greenfield bring-up

Each device starts from a minimal hand bootstrap whose mgmt values match NetBox:

| Device | Bootstrap (by hand) | Then |
| --- | --- | --- |
| Leafs | The mgmt path, peer-link and MLAG, per [network doc Step 1](network/public-vlan-vrrp.md#step-1-leafs); the service account, REST over HTTPS | sharpwire adopts it and builds the rest |
| Cores | `/system reset-configuration no-defaults=yes`, the bridge and the bond under it, the loopback, the core link (direct port and VLAN interface, with their /127s), the mgmt VLAN interface with its VRRP and virtual address (no address of its own), the service account, REST over HTTPS. RAs off, the firewall, and upstream and core-to-core BGP (until build step 6) by hand | sharpwire adopts mgmt and builds the public VLANs |
| Proxmox nodes and SDN | By hand, per [network doc Steps 3 and 4](network/public-vlan-vrrp.md#step-3-nodes) | Not a sharpwire target in v1 |

## Crash recovery

On every worker tick (so a worker that died is noticed by another one):
1. Runs left in `applying` whose target lock nobody holds are marked interrupted, with a critical alert.
2. Live state is re-fetched, and whether a rollback fired is read from the RouterOS marker.
3. Re-plan. A run is never resumed.

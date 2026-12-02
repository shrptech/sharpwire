# 5. Apply and rollout

Dec 1, 2026 · Draft

Every push that can affect the management path arms a rollback on the target before changing anything, so a lost session reverts itself. The rollback fires at T+N unless it's disarmed first: **5 minutes on RouterOS**. If health checks are still running at T+N, the rollback fires and the run is recorded as failed.

## Stale check

At apply time the controller rebuilds the intent from NetBox, re-reads the target and plans again. If the plan's hash changed, because the device or NetBox changed, the plan is stale: its approval is void and the recomputed plan needs a fresh one. The engine checks the live-state fingerprint once more right before it arms.

**A warning the plan doesn't show yet refuses the run.** The same ops can carry a new [warning](02-intent-model.md#plan-warnings) when what the warnings look at has moved: the gateways failed over, so the advised order is now the other way round. Such a plan isn't stale. The run stores the new warnings on the plan and ends `refused`, with nothing written; the plan stays approved, and applying it again goes ahead. This is a refusal and not only advice, because a warning is there to be read before the change, and reading it costs one more click. It is not a new approval: the order itself stays [advised, not enforced](#rollout).

## RouterOS

RouterOS has no candidate config and no commit-confirm.

1. Refuse if the device still has any `sharpwire-rb-*` scheduler entry from an earlier run: one left armed would replay old inverse ops over newer config.
2. Take an export: `POST /rest/execute {"script":"/export","as-string":""}` returns it in `ret`. An export that doesn't come back refuses the run.
3. Upload a rollback script built from the plan's inverse ops, and parse-check it (`:parse`): if it doesn't parse, nothing is armed or changed. Each op runs in its own `:do { } on-error={ }`, so it restores what it can after a partial apply. When it runs, the script removes both scheduler entries and leaves a marker (its comment). It isn't dry-run, since running it marks it as fired.
4. Arm **two** scheduler entries: one-shot at T+N, and `start-time=startup`. A one-shot whose time passes while the router is down never fires; the `startup` entry covers a reboot. Read the one-shot's `next-run` back: it must be T+N on the device's clock, or a DST change or a clock step would move the rollback silently. A write that fails or times out while arming is cleaned up before the run says nothing changed.
5. Apply the ops via REST in plan order, each row named by its natural key. Before each op, check there's time left (the same deadline as the health checks) and the rollback is still pending, and roll back otherwise: with slow writes the timer could fire mid-way, and every op after it would be written with nothing armed.
6. Open a new session to prove reachability, then run health checks.
7. Disarm by removing both entries.

Before disarming, the controller checks three things, and rolls back if any fails:
- **the change is there:** the device, read again, diffs empty against the render. Healthy isn't enough: a rollback that already fired leaves a healthy network without the change;
- **the rollback is still pending**, on the device;
- **there's time left.** Health checks have a deadline 60 s inside T+N, counted from when the device's clock was read, and a check that overruns fails the run. Disarming is followed by one more look that the change is still there and the marker isn't set. **Once disarmed, nothing rolls back.** If that look can't read the device it's tried again, and after three failures the run ends `rollback_failed`, saying the change is applied and unconfirmed with nothing armed: rolling back a healthy change over a lost answer would be worse, and waiting for a timer that's gone is pointless.

All three come from a run by hand where slow checks overran the timer, the rollback fired, and the run was reported as kept.

**A run is `rolled_back` only when the device is as it was:** after the marker, the device's fingerprint must equal the one the plan was made from, and both entries must be gone. Otherwise it's `rollback_failed`, "rolled back only in part". **A device that can't be reached** (a change that cut sharpwire's own session) is waited for past T+N and read again: if its own rollback ran and it's as it was, the run is `rolled_back`. If it answers again and its rollback hasn't fired, the run says so. A spent rollback script is removed from the device once the run is `kept` or `rolled_back`; after a rollback in part it stays, for whoever checks the device.

Whether a rollback fired is read from the marker, never from `run-count`, which resets at boot. All of this was verified on RouterOS 7.25.1 (`spikes/routeros/FINDINGS.md`).

**Known limit:** the inverse of a remove re-adds the row with only the fields sharpwire manages. Before applying, every row the plan removes is read in full and kept in the run's record with the export, so a person can restore its other fields (a hand-set hold-time, say), but the rollback doesn't. A password or key in such a row is never kept: the record only notes that the row had one.

The engine is `app/drivers/routeros/apply.py`. On the CHR lab (7.25.1) a kept run, a run whose third op RouterOS refused (rolled back by the real script), and a run left to its 40-second timer (the device reverted it on its own) all ended as planned.

### Run statuses

| Status | Meaning | Then |
| --- | --- | --- |
| `kept` | Applied, healthy, disarmed | The plan is `applied` |
| `rolled_back` | The rollback ran and the device is as it was | The plan is `failed`; the run needs [settling](#rollout) |
| `rollback_failed` | The rollback didn't leave the device as it was, left no marker, or the device couldn't be checked (also after disarming, when the change is applied but unconfirmed) | Critical alert. Check the device now, from the run's export and removed rows; the run needs settling |
| `interrupted` | The worker died mid-run ([crash recovery](#crash-recovery)) | Critical alert, with what the device says about its rollback; needs settling |
| `stale` | The device or NetBox changed since approval | Nothing written; approve the new plan |
| `refused` | A rule or a check stopped it before anything was written | Nothing written; a warning alert says why |

## Health checks

Pings come from the device itself (`/ping`), which needs the service account's `test` policy. After the apply, the engine opens one new session to prove the device is still reachable, waits 15 s, then reads the checks below on its session, and repeats every 5 s until they match the baseline or the deadline passes. The wait is there so a BGP session the change broke has dropped by the first check. It assumes the cores' hold time of 9 s ([site standard](10-site-standard.md#routing)), which is set by hand and which sharpwire doesn't read: with a longer hold time, raise `SETTLE` in the engine to match. A BGP session is compared by its uptime, not only by whether it's up, because a session that dropped and came back looks healthy; an uptime it can't read only says the session is up.

1. **Baseline.** Before arming, record the checks below.
2. **Must pass:** a new session to the address sharpwire connects to (a core's loopback).
3. **No regressions:** nothing healthy in the baseline may be unhealthy after. The checks come from the render the plan leads to, so a row the plan removes is never among them. A gateway switching between master and backup isn't a regression.
4. **Everything else is reported, not gated.** Checks that were already failing in the baseline appear in the run's result and don't trigger the rollback.

| Target | Checked |
| --- | --- |
| Core | Its rendered ports, bond, bridge and VLAN interfaces running; every rendered VRRP interface master or backup; pings from the core to the other core over both links and to every gateway on the mgmt VLAN; every BGP session still up and not restarted (read only) |
| Leaf | Not applied until build step 7 |

The pair's VRRP agreement (one master per gateway) isn't read during the apply: it's the next reconcile's [check against live state](03-pipeline-and-validation.md#against-live-state), and a two-masters-or-none alert stops the next apply. Not built yet: comparing BGP sessions by local address, and checking the default route.

## Rollout

Each target has a lock: a session-level Postgres advisory lock (`pg_advisory_lock`) on the apply worker's own connection, released automatically if the worker dies. A reconcile doesn't re-plan a target with an apply in progress. **An apply job applies exactly the plan a person asked to apply**: the job carries the plan, and anything else approved for the target meanwhile isn't applied.

Redundant members roll out one at a time: for a change to existing gateways, the core that is backup now first, then the master; for new VLANs, the core with the higher priority first; leaf A, then leaf B once MLAG is back. **sharpwire advises this order and doesn't enforce it** (decided Dec 2, 2026): a core's plan that changes a gateway it's master of now (its VRRP, its address, or its VLAN interface's addresses or MTU), or adds one it has the lower priority for, carries the warning `core_order`.

**An apply to a core is refused while the pair isn't healthy** (decided Dec 2, 2026): the other core has an apply in progress, it can't be read, a gateway has two masters or none, or either core's last run that changed something (`rolled_back`, `rollback_failed`, `interrupted`) isn't settled. A run still `applying` whose worker died counts too, until crash recovery has marked it. Refused and stale runs changed nothing and don't count. **A run is settled** when its core reads in sync with NetBox afterwards and has no `sharpwire-rb-*` scheduler entry left (the reconcile settles it and withdraws its alert), or when a person who checked the device marks it settled on the run's page (`POST /api/runs/{id}/settle`, audited). The entries matter because the scheduler is outside the diff: a core whose worker died after writing the change reads in sync, and still reverts at T+N or at its next boot. The reconcile looks for them before it reads the menus, so a rollback that fires in between shows as drift. A failure halts the rollout and leaves the rest untouched.

## v1 procedures

Every target gets its own plan, and the operator applies them in this order. [Change sets](later.md#change-sets) will automate the order later.

**Add a public VLAN:**
1. NetBox: the VLAN in the public group, its prefixes, each core's VLAN interface and addresses, an FHRP group per family with its virtual address, and its assignments with priorities.
2. Cores: the one with the higher priority, then the other. With no preemption, the first core to bring the gateway up keeps it. The leafs need nothing, because they carry the whole range.
3. Check the gateway answers, then create the VNet in Proxmox by hand ([network doc Step 4](network/public-vlan-vrrp.md#step-4-sdn)).
4. Link the VLAN in sharpstack.

**Remove a public VLAN:** the reverse. The hard guard blocks the core plans until NetBox holds no VM addresses in its subnets.

**Remove a node:** NetBox first: its leaf bonds go, and the node's addresses. Then leaf A, then leaf B. Taking a node's bond out of the mgmt VLAN row is a plan warning, not a guard. Until leaf apply (build step 7), apply the leaf plans by hand, following their diffs.

**Add a node:** NetBox: the node, its cabling and its leaf bonds with `mlag-id`. Then leaf A, leaf B (by hand until build step 7), and the node itself by hand. A node may stay in NetBox as planned, offline or decommissioning: it's still the far end of its bonds.

## Greenfield bring-up

Each device starts from a minimal hand bootstrap whose mgmt values match NetBox:

| Device | Bootstrap (by hand) | Then |
| --- | --- | --- |
| Leafs | The mgmt path, peer-link and MLAG, per [network doc Step 1](network/public-vlan-vrrp.md#step-1-leafs); the service account, REST over HTTPS | sharpwire adopts it and builds the rest |
| Cores | `/system reset-configuration no-defaults=yes`, the bridge and the bond under it, the loopback, the core link (direct port and VLAN interface, with their /127s), the mgmt VLAN interface with its VRRP and virtual address (no address of its own), the service account, REST over HTTPS. RAs off, the firewall, and upstream and core-to-core BGP (until build step 6) by hand | sharpwire adopts mgmt and builds the public VLANs |
| Proxmox nodes and SDN | By hand, per [network doc Steps 3 and 4](network/public-vlan-vrrp.md#step-3-nodes) | Not a sharpwire target in v1 |

On every RouterOS device, by hand, before sharpwire can read it:
- **The service account** in its own group with `read`, `write`, `api`, `rest-api` and `test` ([target accounts](07-security-and-observability.md#target-accounts)), allowed to log in only from the controller's address.
- **REST over HTTPS** (`www-ssl`) with a certificate issued by the CA in `ROUTEROS_CA_FILE`, naming the address sharpwire connects to: a core's loopback, a leaf's mgmt address. The certificate is checked, hostname included.

## Crash recovery

On every worker tick (so a worker that died is noticed by another one):
1. Runs left in `applying` whose target lock nobody holds are marked interrupted, with a critical alert. A run that finishes after recovery marked it keeps the interrupted record and adds its own outcome to the log.
2. Live state is re-fetched, and whether a rollback fired is read from the RouterOS marker. As in the engine, the marker alone doesn't say the device is as it was (the script sets it even when its ops failed): the alert says so only when the fingerprint equals the plan's and no entry is left. The spent script is then removed.
3. Re-plan. A run is never resumed.

**Stopping the worker.** On SIGTERM the worker finishes the job it's running and then exits, so a deploy doesn't cut an apply off and leave it to its rollback. Whatever runs it must wait longer than an apply can last: 10 minutes (`TimeoutStopSec`, `stop_grace_period`). A second SIGTERM stops it at once, which interrupts the run.

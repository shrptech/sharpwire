# Proxmox targets

Dec 1, 2026 · Draft · **not in v1**

v1 pushes config to the MikroTik cores and leafs only. Proxmox nodes and SDN are set up by hand, following [network doc Steps 3 and 4](network/public-vlan-vrrp.md#step-3-nodes). This doc keeps the design of the Proxmox targets, moved here from docs 02, 04 and 05.

**It was written for the EVPN network**, and is kept because the PVE, ifupdown2 and helper findings still hold. Before it's built for the VLAN network, change:

| Here | On the VLAN network |
| --- | --- |
| EVPN controller, zone with a VRF and L3VNI, subnets | Zone `public` of type `vlan` on `vmbr0`, and VNets. No controller, no SDN subnets |
| `frr.conf.local`, the merge rules, the post-merge check, `--regenerate-frr` | Gone until phase 2: there's no FRR on the nodes |
| `dummy0`, underlay VLANs, `bond0.300` | Gone. `vmbr0` on `bond0` instead, with `bridge-vids` from the public VLAN group |
| Corosync link1 over the loopbacks | Gone: link0 only |
| Mgmt on `bond0.10`, outside the bridge | `vmbr0.10`, on the bridge. The hard guard on the mgmt path then covers `vmbr0` too, and an SDN apply can touch it |
| sysctl: forwarding on | Forwarding off |
| `vrf_public` first, so SDN before node files | `vmbr0` first, so node files before SDN |
| Health checks on BGP, BFD, EVPN and VNIs | Bond, bridge VLANs, the mgmt default route, corosync |

The plugin's Zone and VNet models are used only here. The VNet's VNI becomes a link to its VLAN, and the zone's VRF and L3VNI go.

## Rules

| Rule | Value |
| --- | --- |
| Node bond | `bond-mode 802.3ad`, `bond-xmit-hash-policy layer3+4`, `bond-lacp-rate fast`, `bond-miimon 100` |
| Static interfaces | `accept_ra 0`; no gateway on underlay VLANs |
| Mgmt VLAN | `egress-qos-map 0:6` (corosync priority) |
| `dummy0` | `hwaddress 02:00:` followed by the router-id's four bytes, which is how PVE derives the router-id (EVPN doc Step 2) |
| sysctl | the four lines in EVPN doc Step 2 |
| `frr.conf.local` | EVPN doc Steps 4a and 5c, filled from the node's ASN, loopback, underlay peers and the public ranges, following the merge rules in [Drivers](#node-targets-host-files) |
| `/etc/hosts` | every node's mgmt address and DNS name |
| SDN controller | `evpnctl`, ASN = overlay ASN, peers = every managed node's loopback |
| Zone `public` | `advertise-subnets 0`, `ipam pve`, no exit nodes, no SNAT |
| Corosync | link0 on the mgmt address, link1 on the loopback; `knet_link_priority` 20 on link0 and 10 on link1 |
| `datacenter.cfg` | `migration: secure,network=<mgmt prefix>` |

## Drivers

Proxmox is three kinds of target: the cluster's SDN, the cluster's files and firewall, and each node's files.

### Cluster target: SDN

**Transport.** The PVE API, authenticated with a token. Pinned to PVE 9.x with libpve-network-perl 1.6.

**Managed scope.** Everything under SDN: the controller (`evpnctl`), zones, VNets and subnets. sharpwire is the only SDN writer, so any SDN object not in NetBox is removed.

**Live state** is the running SDN config. A plan is only valid while the **pending** config is empty or exactly the plan's own staged ops, so changes someone staged in the GUI can never ride along.

**Apply** (`spikes/pve-sdn/FINDINGS.md`):
1. `POST /cluster/sdn/lock` returns a token. It refuses while anything is pending.
2. Stage the ops with the token. Compare `?pending=1` with the plan, and preview each node's FRR change with `GET /cluster/sdn/dry-run?node=<n>`.
3. `PUT /cluster/sdn` with the token and `release-lock=0`. PVE commits the new config **first**, then reloads the nodes **one at a time, in no fixed order, and carries on past failures**. The apply task reports success even if a node failed, so the controller reads each node's `srvreload` task and `/cluster/resources?type=sdn`.
4. Release the lock.

On each node, the reload:
- promotes `interfaces.new` and writes `interfaces.d/sdn`;
- runs `ifreload -a`; if that fails, FRR isn't regenerated on that node;
- regenerates `frr.conf`, merging `frr.conf.local`;
- reloads FRR with `frr-reload.py`, falling back to `systemctl restart frr` if the reload fails.

Things the controller works around:
- **The lock has no expiry**, so crash recovery force-releases it.
- **Subnets write to PVE IPAM immediately**, and `/rollback` doesn't undo that.
- **At boot, `pve-sdn-commit.service` commits anything pending**, ignoring the lock. Staged changes never outlive one apply.

### Cluster target: files and firewall (read-only in v1)

- **`/etc/pve/corosync.conf`:** the nodelist and both links with their priorities ([rules](#rules)). Corosync link1 is added by hand once, following EVPN doc Step 3.
- **`/etc/pve/datacenter.cfg`:** only the `migration` key.
- **Cluster firewall:** only the `enable` option, read from `/cluster/firewall/options`. Modelling rules comes [later](later.md#proxmox-targets). Per-VM firewall config and ipsets belong to sharpstack.

All three are read through the PVE API or the node helper, and only diffed. Applying them comes [later](later.md#proxmox-targets).

### Node targets: host files

**Transport.** SSH as a dedicated `sharpwire` user, with sudo restricted to one helper, `sharpwire-node`. The helper reads and writes the managed files, validates, arms and disarms the rollback, and reloads. A versioned bootstrap package (a tarball with an `install.sh`, [`node/`](../node/README.md)) installs the user, the helper, the sudoers rule and `sharpwire-restore.service`. An operator runs it once per node, passing the controller's public key and mgmt address (the key goes into `authorized_keys` as `restrict,from="<address>"`), and runs it again to upgrade the helper. The controller refuses to plan for a node whose helper is older than it supports. The helper holds no rules: `read` returns the managed files and the live state raw, and the controller decides what drifted.

**Managed scope.** Whole files, diffed by stanza:

| File | Contents |
| --- | --- |
| `/etc/network/interfaces` | `lo`, the NICs, `bond0`, `bond0.10`, the underlay VLAN interfaces, `dummy0` and `bond0.300` in `vrf_public` (EVPN doc Steps 2, 3, 5c). `interfaces.d/sdn` belongs to SDN |
| `/etc/sysctl.d/90-sdn.conf` | the sysctl rule |
| `/etc/frr/frr.conf.local` | `UL-IN`/`UL-OUT`, the underlay in `router bgp 65000`, and the `vrf_public` handoff (EVPN doc Steps 4a, 5c) |
| `/etc/hosts` | every node's mgmt address |

**Rules for `frr.conf.local`.** PVE's merge isn't a plain append (`spikes/pve-sdn/`, `spikes/node-linux/`):
- No top-level `bfd`, `ip route` or `ip nht` blocks; the merge drops them. BFD uses FRR's default timers.
- Never repeat a setting SDN generates. A duplicate `bgp router-id` or `advertise` line swaps with the generated one on every reload and resets every BGP session. The router-id comes from `dummy0`'s MAC, and zone `public` uses `advertise-subnets 0`.
- Write `no neighbor CORE6 activate`. FRR rejects `neighbor CORE6 deactivate`.

**Validate** with `ifreload -a -s` (`-n` is only a preview and exits 0 even on a broken file) and `frr-reload.py --test`. The helper creates `/run/network` first, because ifupdown2 fails with a misleading "another instance is running" error without it.

**Apply.** Write the files, run `sysctl -e --system` (with `-e`, as the restore and `systemd-sysctl` do: without it one key this kernel doesn't have fails the apply), then `pvesh set /nodes/<self>/network --regenerate-frr 1`. That runs the same per-node steps as an SDN apply. pvesh exits 0 even when the task fails, so the helper checks the task's status itself.

**`vrf_public` must exist first.** `bond0.300` needs `vrf_public`, which only exists once SDN has been applied on that node. If it's missing, ifupdown2 exits 1 but still brings `bond0.300` up in the default VRF. So the helper checks `ip link show vrf_public type vrf` before applying, and validation rejects the plan.

**Post-merge check**, after any SDN apply or `frr.conf.local` change:
- the router-id in every BGP instance is the one encoded in `dummy0`'s MAC (`show bgp vrf all summary json`);
- `update-source dummy0` is on the `VTEP` peer group, and `NO-DEFAULT` is on both `vrf_public` advertise lines;
- every rendered line is present, with route-maps compared by content, never by sequence number (the merge renumbers them);
- **reload-stable:** a second `frr-reload.py --reload` changes nothing and resets no session.

**Drift** is a normalised comparison of the rendered and live state. `ifquery --check -a` misses a deleted default route, interfaces running outside the file, and removed stanzas, so the controller checks those itself from the `ip` views the helper's `read` returns.

What the helper's `read` gets from ifupdown2 (checked on a PVE 9 node):
- `ifquery -a --format json` is a list with one entry per interface **and address family**: an interface with IPv4 and IPv6 addresses appears twice, so entries are merged by `name`. Each entry has `name`, `addr_method`, `addr_family`, `auto` (a boolean) and `config`, whose values are all strings. A multi-valued option stays one space-separated string (`"bond-slaves": "eno1 eno2"`). Without `-a` it fails.
- `ifquery -a --check --format json` has the same entries plus `config_status` (each checked attribute, `"pass"` or `"fail"`) and `status`. Its `config` holds only the attributes ifupdown2 can check against the running system, typically just `address`: `gateway` lines and other options don't appear at all, so a `"pass"` says nothing about them. It exits 0 when clean and 1 on drift.

## Apply: nodes

Through the `sharpwire-node` helper:

1. Snapshot the managed files **and the generated `/etc/frr/frr.conf`** to `/var/lib/sharpwire/rollback/<run>/`. FRR boots from the generated file, and nothing can regenerate it early at boot.
2. **Arm:** write the marker (the run and the boot it was armed in) atomically and sync it, then start a transient systemd timer at T+N that restores the snapshot and reloads. The persistent `sharpwire-restore.service` restores the snapshot at boot whenever the marker exists and was written before this boot.
3. Write the files, validate, and apply ([Drivers](#node-targets-host-files)).
4. Open a **new** SSH session to prove reachability, then run health checks.
5. Disarm: remove the marker, then stop the timer. A timer left behind finds nothing armed and does nothing; the other order could leave a marker that rolls a good apply back at the next boot. Disarm fails if the rollback has fired, even partly.

**When a restore fails**, the node stays armed. The timer's unit retries the restore every 30 s for as long as that unit exists. It doesn't survive a reboot: a boot restore runs once, and if it fails nothing retries it before the next boot, so the helper's error tells the controller to run `restore`.
- A file that can't be written fails the attempt, and is retried until it can be.
- Each reload needs only its own files back: `ifreload` the interfaces file, sysctl the sysctl file, FRR the two FRR files. So a file that can't be put back in `/etc/frr`, which the `frr` user can write, doesn't keep a restored interfaces file from being reloaded.
- Each reload is tried 5 times, counted from when its files are back, and not again once it has worked. With every file back and a reload out of attempts, the restore stops, recorded as incomplete, and the marker goes: what's left is the controller's alert and a reboot, which starts from the restored files. An FRR that's enabled but stopped (the bad config can leave it failed) is started.
- sysctl is reloaded with `sysctl -e --system`: every `sysctl.d` file in order, as at boot, skipping keys this kernel doesn't have, as `systemd-sysctl` does.
- At boot the only step is `systemd-sysctl`. If it fails, the restore is recorded as incomplete at once and the marker goes.

The restore syncs each file and directory it writes, and never calls a global `sync`, which would wait on a hung NFS or Ceph mount while the network is cut.

**Known limit:** a sysctl key the bad `90-sdn.conf` set, and the snapshot's doesn't mention, stays set after a restore, at boot too. That matters once node apply exists (after v1), which is when it gets fixed.

The boot-time restore matters because a node that loses corosync while running HA resources fences itself and reboots, and a transient timer doesn't survive that. `sharpwire-restore.service` was tested through a reboot and a hard power-off (`spikes/node-linux/`):
- `DefaultDependencies=no`, `RequiresMountsFor=/var/lib/sharpwire`, `ConditionPathExists=/var/lib/sharpwire/armed`, `WantedBy=sysinit.target`;
- `After=local-fs.target systemd-sysctl.service pvenetcommit.service systemd-journald.socket`;
- `Before=network-pre.target networking.service frr.service pve-sdn-commit.service pve-cluster.service corosync.service`;
- it re-runs `systemd-sysctl`, deletes `interfaces.new`, creates `/run/network`, removes the marker, and logs to the journal.

Before pushing to a node, the controller requires a quorate cluster, no other node mid-apply, and no SDN apply running.

## Apply: cluster SDN

SDN objects can't touch the management path, because mgmt is static on `bond0.10` outside SDN. But an SDN apply reloads networking and FRR on **every node**: it promotes any `interfaces.new` and runs `ifreload -a` on whatever each node's file holds. So an SDN apply takes every node's lock, and is refused while any node:
- has a pending `interfaces.new`;
- has a running state that differs from its files: `ifquery --check -a`, plus the controller's default-route and extra-interface checks on what the helper reads;
- has a managed file that differs from its rendered intent, or an armed rollback.

Under those conditions the per-node reload only re-applies what's already running. That's why the SDN rollback is driven by the controller rather than armed on the target:

1. Take the SDN lock and snapshot the running SDN config.
2. Stage, compare and apply ([Drivers](#cluster-target-sdn)).
3. Check every node's reload task, then run health checks on every managed node, including the post-merge check.
4. On failure, stage the snapshot back and apply again. PVE commits before reloading, so rolling back always takes a second apply. Subnets left in PVE IPAM are cleaned up by the next plan.
5. Release the lock.

## Procedures (EVPN design)

In v1 every target gets its own plan, and the operator applies them in this order. [Change sets](later.md#change-sets) will automate the order later.

**Bring up the public zone** (once):
1. leafs: VLAN 300 on the node bonds, the core bonds and the peer-link (by hand);
2. cores: VLAN 300, the `pub4`/`pub6` connections and filters;
3. cluster SDN: zone `public`;
4. nodes: `bond0.300` and the `vrf_public` FRR sessions, one node at a time;
5. re-run the core checks: one VLAN 300 session per node per family.

**Add public capacity:** cluster SDN only: the VNet and its subnets.

**Add a Proxmox node:**
1. NetBox: the node, its cabling, its bond with `mlag-id`, its addresses, ASN and router-id. Configure the leaf ports by hand; the leaf drift check confirms them.
2. Bootstrap by hand: install PVE, set static mgmt on `bond0.10`, run the bootstrap package, and join with `pvecm add … --link0 <mgmt>`.
3. Mark the node managed. Its first plan must not change the mgmt values the hard guard covers. If NetBox and the node disagree there, fix NetBox. Any other bootstrap differences show up as [plan warnings](02-intent-model.md#plan-warnings).

   Only a node on the designed layout can be marked managed: a Linux 802.3ad `bond0`, IPv6-only mgmt on `bond0.10`, and the underlay VLANs and `dummy0` ([EVPN doc](network/proxmox-evpn-ipv6-underlay.md)). A node on Open vSwitch, or on any other layout, would get a first plan that rewrites its whole network config, which the hard guard rejects. Existing nodes, on OVS today, aren't migrated: each is removed from the cluster and reinstalled, then added back with the steps above, so it joins greenfield.
4. Cores: the node's chain and connection, core A then core B.
5. Cluster SDN: the controller's peer list. This generates the new node's `vrf_public` and `frr.conf` before its own files need them.
6. The new node's host files.
7. The other nodes' `/etc/hosts`, one at a time.
8. Corosync link1 for the node, by hand.
9. Re-run the core and SDN checks.

Removing a node runs these steps in reverse.

## Apply: cluster files

- **Cluster files:**
  - `datacenter.cfg` is written through pmxcfs with no armed rollback.
  - `corosync.conf` changes one link at a time, never while the other link is down. The rollback is armed on every node: each helper restores its local `/etc/corosync/corosync.conf` and restarts corosync, which works even without quorum. This needs a spike.

## Validation

- MTU: zone MTU + 70 ≤ underlay MTU; every port's `l2mtu` is at least its bond's MTU + 4.
- Proxmox: no gateway on underlay VLANs, `accept_ra 0` on static interfaces, and `source /etc/network/interfaces.d/*` present.

## Hard guards

These come back with the Proxmox targets, and have no override. A plan is rejected if it:

- changes, on a node, the mgmt address, gateway and VLAN on `bond0.10`, the members of `bond0`, or the IPv6 default route;
- changes more than one corosync link (once corosync apply exists);
- leaves the PVE cluster with no healthy member;
- removes a VNet, subnet or zone that is still in use: NetBox holds IP addresses inside its prefixes, or a sharpstack `PlatformSubnet` references it. Without this, deleting a VNet in NetBox would remove the bridge under running VMs.

## Health checks

| Target | Checked |
| --- | --- |
| Proxmox node | New SSH session; IPv6 default via mgmt only; both underlay sessions; two next hops to every other loopback; BFD peers; every EVPN peer; the `vrf_public` sessions with one default per family; corosync quorate, every link up, no token loss |
| Cluster (SDN) | Every node's reload task OK; `show evpn vni` lists the expected VNIs on every node |

## Drift

Proxmox-specific sources of drift:
- SDN changes made in the GUI, including **pending** ones, which also block applies;
- edits made through the GUI's node network panel, which rewrites `/etc/network/interfaces` or leaves an `interfaces.new`;
- hand edits to `frr.conf.local`, `/etc/hosts` or `datacenter.cfg`;
- a merged FRR config that fails the post-merge check after an SDN apply.

## Target accounts

| Target | Account | Rights |
| --- | --- | --- |
| PVE API | Token for `sharpwire@pve` | `SDN.Allocate` and `SDN.Audit` on `/sdn`, `Sys.Audit` on `/` (firewall options, per-node tasks, dry-run). No VM, storage or user rights |
| Proxmox node | `sharpwire` user with an SSH key | Sudo restricted to the `sharpwire-node` helper. This is still **root-equivalent**, because the helper writes `/etc/network/interfaces`, whose `post-up` lines run as root. Protect the key accordingly |

## Alerts

| Event | Severity |
| --- | --- |
| Corosync lost quorum, or a node restored at boot during a run | critical |
| Cluster firewall disabled | critical |

## Crash recovery

- On the cluster: force-release the SDN lock and `POST /cluster/sdn/rollback`. If the apply had already gone through, restore the snapshot with a second apply.

## sharpstack prerequisites

- Remove all SDN writes: `create_sdn_vnet`, `create_sdn_subnet`, `delete_sdn_vnet`, `apply_sdn_config` (`app/services/proxmox.py`) and their callers (`app/tasks/subnet.py`)
- Remove its own VNI allocation: `vni_range`, `allocate_platform_vni` (`app/services/ipam.py`) and `vnet_id` (`app/services/proxmox_config.py`)
- Remove `SDN.*` rights from sharpstack's PVE token, apart from `SDN.Use` on the zones it attaches NICs to. Add a preflight check that fails if the token can still allocate SDN (`app/services/platform_preflight.py`)
- Drop the hand-built `evpn` and `vlan` zones from `scripts/integration_lab_setup.sh`, and run the integration lab on SDN applied by sharpwire

## Risks

| Risk | Mitigation |
| --- | --- |
| A bad SDN apply hits every node, and PVE keeps going past failures | Validation; the lab gate; pending must equal the plan; per-node task checks; controller-driven restore |
| A second SDN writer (sharpstack, or a person in the GUI) | sharpstack's SDN calls and rights removed; pending changes block applies; drift alerts |
| A host-networking push cuts mgmt and corosync, and HA fencing reboots the node onto the broken config | The armed timer plus the boot-time restore; the mgmt hard guard; one node at a time; IPMI |
| The `frr.conf.local` merge drops a line, or a duplicated setting resets BGP sessions cluster-wide on every apply | The `frr.conf.local` rules; the post-merge and reload-stability checks; golden tests of the merge |
| The SDN lock has no expiry, and `pve-sdn-commit` applies pending changes at boot | Crash recovery force-releases the lock; staged changes never outlive one apply |

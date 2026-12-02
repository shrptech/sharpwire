# sharpwire design docs

Dec 1, 2026 · Draft

sharpwire gets config from NetBox to the MikroTik cores and leafs. It renders config from NetBox, diffs it against live state, and applies approved plans with a rollback armed on the target before anything changes. Proxmox VE and VyOS come after that.

The network is described in [network/public-vlan-vrrp.md](network/public-vlan-vrrp.md) (the network doc). For an overview of the network and sharpwire together, without config, read the [high-level design](network/hld.md). Where these docs disagree with it, the network doc wins and these docs need fixing. The [EVPN doc](network/proxmox-evpn-ipv6-underlay.md) is the phase 2 network.

**Principles:**
- **NetBox holds the full state.** Every value on a device comes from a NetBox object or a named rule ([Intent model](02-intent-model.md)).
- **v1 is as small as possible.** Everything that isn't v1 lives in [later](later.md), so docs 01–11 describe only what v1 does. The site standard (10) also covers what is still configured by hand.

## Documents

| # | Doc | Covers |
| --- | --- | --- |
| 1 | [Overview](01-overview.md) | Goals, context, architecture |
| 2 | [Intent model](02-intent-model.md) | The NetBox mapping, named rules, plan warnings |
| 3 | [Pipeline and validation](03-pipeline-and-validation.md) | Pipeline, plan lifecycle, validation, hard guards |
| 4 | [Drivers](04-drivers.md) | RouterOS |
| 5 | [Apply and rollout](05-apply-and-rollout.md) | Armed rollback, health checks, v1 procedures, crash recovery |
| 6 | [Drift and approvals](06-drift-and-approvals.md) | Drift, approval, how sharpstack fits in |
| 7 | [Security and observability](07-security-and-observability.md) | Login, credentials, target accounts, alerts, audit |
| 8 | [Testing, build plan and risks](08-testing-build-plan-risks.md) | Labs, build order, risks, open questions |
| 9 | [sharpstack integration](09-sharpstack-integration.md) | Ownership, public VLAN handoff, sharpstack prerequisites |
| 10 | [Site standard](10-site-standard.md) | Naming, addressing, routing, firewall and services every site follows, and the rules for changing a device |
| 11 | [Failover tests](11-failover-tests.md) | Proving a site's redundancy, remotely and on site |
| — | [Proxmox targets](later-proxmox.md) | SDN, node and cluster files: designed, after v1 |
| — | [Later and phase 2](later.md) | Everything else designed but not in v1 |

## Phases

| Phase | Scope |
| --- | --- |
| **1: Public network** (v1 is its minimal slice) | Leaf pair and cores: public VLANs with VRRP gateways. Then the Proxmox nodes and SDN |
| **2: VPC** | Postponed: EVPN, per-customer NAT zones, a VyOS gateway pair ([later](later.md#phase-2-vpc)) |

## v1 in one table

| In v1 | Not in v1 ([later](later.md)) |
| --- | --- |
| Drift detection and apply on cores and leafs (the rows sharpwire renders), with armed rollback | [Proxmox targets](later-proxmox.md): SDN, node and cluster files, set up by hand in v1 |
| VRRP for the mgmt gateway and the public VLANs, then upstream and core-to-core BGP | Firewall and system services on the cores, modelled in NetBox |
| One plan per target; the operator follows the documented order | Change sets |
| A person approves every plan in a minimal UI; one Kanidm group | Change classes, the sharpstack API, freezes, overrides and roles |
| Alerts in Postgres, shown in the UI | Alertmanager, chat, metrics |
| Credentials from secret files | Credentials in Postgres |

## Decisions

The single record of decisions. Other docs link here rather than restate them.

| Decision | Choice |
| --- | --- |
| Goal of phase 1 | Config from NetBox to the MikroTik devices (Dec 1, 2026) |
| Public network | Plain VLANs over the leafs, with VRRP on the two cores. VPC, VRFs and EVPN are postponed to phase 2 (Dec 1, 2026) |
| VM attachment | A Proxmox SDN zone of type `vlan`, one VNet per VLAN, so a guest can't choose its tag |
| VRRP | Version 3, rendered from NetBox FHRP groups (one per address family), for the public VLANs and the mgmt gateway. No preemption. IPv4 needs a link-local /32 of the core's own on the VLAN (Dec 2, 2026). The mgmt hard guard covers it |
| Public VLANs | One NetBox VLAN group, 200–299, whose range the leafs carry as one row |
| Core link | Two iBGP sessions with equal preference: one over a direct cable, one over a VLAN across the leafs (L2 only there). `local.address` pinned on every connection |
| Core addresses | A loopback per core, the management address. Only the virtual address on mgmt and on every public VLAN: public traffic goes through the master's CPU, stateful filtering works (Dec 2, 2026) |
| Node mgmt | `vmbr0.<mgmt>`, on the bridge VMs use; permissions keep VMs off it |
| BGP from NetBox | In v1, right after VRRP: upstream and iBGP from `netbox_bgp`. By hand until then |
| Comments on devices | `<text from NetBox> [sharpwire]` marks owned rows; physical ports get the far end of their cable, unmarked |
| Corosync | One link, on mgmt. Accepted until token timeouts appear |
| Phase 1 order | MikroTik first; the Proxmox targets after it |
| Source of truth | NetBox core models plus custom fields `l2mtu`, `mlag_id`, `sharpwire_managed`. Fixed shapes are named rules ([Intent model](02-intent-model.md)) |
| Starting point | Greenfield. Devices start from a minimal hand bootstrap |
| Proxmox | By hand in v1. When it becomes a target, sharpwire is the only SDN writer ([Proxmox targets](later-proxmox.md)) |
| Node networking | Linux networking through ifupdown2: an 802.3ad bond, VLAN interfaces and Linux bridges. Open vSwitch isn't supported. Existing nodes (on OVS today) are reinstalled onto the designed layout rather than migrated |
| Proxmox rollback | A systemd timer on the node, plus a boot-time restore |
| RouterOS rollback | An inverse-op script with two schedulers (T+N and `startup`) |
| Rollback timer | RouterOS 5 min (Proxmox later: 10 min) |
| Reconcile interval | 5 minutes |
| Node access | A restricted sudo helper, installed and upgraded by a bootstrap package |
| Approval | A person approves every plan. Hard guards can't be overridden; other risky changes are plan warnings |
| Core scope in v1 | The rows sharpwire renders; other rows are reported, never removed |
| Alerting | A Postgres `alerts` table shown in the UI |
| Stack | sharpstack's baseline, but a Postgres job queue and a server-rendered UI |
| Phase 2 | VyOS gateways with BGP-preference failover; `customer-onboard` auto-apply ([later](later.md#phase-2-vpc)) |

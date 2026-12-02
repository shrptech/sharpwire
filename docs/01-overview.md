# 1. Overview and context

Dec 1, 2026 · Draft

sharpwire keeps the network matching the intent in NetBox. It renders config from NetBox, diffs it against live state, and applies approved plans with a rollback armed on the target.

## v1 goals

- Get config from NetBox to the MikroTik cores and leafs. This is the goal of phase 1.
- Detect drift on them and raise it for a person.
- Never lock a device out: arm a rollback before any change that can affect the management path.
- Roll out one device at a time, with health checks between steps.
- A person approves every plan, in a minimal web UI.

**Non-goals:**
- zero-touch provisioning;
- firmware and PVE upgrades;
- backups beyond pre-push snapshots;
- guests, storage, Ceph and HA groups;
- PVE users and ACLs;
- the per-VM firewall (sharpstack's);
- Proxmox nodes and SDN, which are set up by hand until [Proxmox targets](later-proxmox.md);
- vendors other than RouterOS (VyOS comes in phase 2);
- controller high availability.

## Context

The network is described in full in the [network doc](network/public-vlan-vrrp.md). In phase 1, sharpwire manages:

| Role | Hardware | Function |
| --- | --- | --- |
| Core | 2× CCR2116 | The gateways: VRRP for mgmt and every public VLAN. Upstream eBGP and iBGP between the cores: by hand until build step 6, then from NetBox. The firewall: by hand |
| Leaf | 2× CRS317 | L2-only MLAG pair, carrying mgmt and the public VLAN range |

Network facts the design relies on:
- **Public networks are VLANs.** One per public subnet, from the nodes over the leafs to both cores, in the default VRF. Customers are isolated by the PVE firewall.
- **Mgmt is IPv6-only,** on VLAN 10. Its gateway is VRRP on the cores too.
- **No EVPN, VRFs or routing on the nodes** until phase 2.
- **Out-of-band access** through serial console and the out-of-band gateway's VPN. The API runs in-band: to a core's loopback, and a leaf's mgmt address on VLAN 10.
- **Scale:** four RouterOS targets per site.

## Architecture

sharpwire has three parts: a NetBox plugin (custom fields, roles and tags in v1), one controller, and the controller's own Postgres. Only the controller talks to devices.

```
  admin / sharpstack ──▶ NetBox (+ plugin) ──GraphQL, event rules──▶ controller ──▶ Postgres (plans, runs, alerts, audit)
                                                                        │
                                                            RouterOS REST           web UI
                                                            (cores, leafs)
```

The stack is Python: a Django plugin, FastAPI, and a Postgres job queue (`SELECT … FOR UPDATE SKIP LOCKED`), with no Redis or Celery. Conventions follow sharpstack ([sharpstack integration](09-sharpstack-integration.md#reused-from-sharpstack)).

## Targets

A **target** is anything planned against with its own lock and live state. In v1 that is each RouterOS device.

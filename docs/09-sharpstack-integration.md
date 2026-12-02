# 9. sharpstack integration

Dec 1, 2026 · Draft

How sharpwire and sharpstack (`../sharpstack`) divide the work, what sharpstack must change before sharpwire v1 goes live, and what sharpwire reuses. sharpstack has no live customers and no deployed VPCs, so its networking code is changeable and nothing needs migrating. References below name files and functions rather than line numbers, so they don't go stale.

## Ownership

| Area | Owner |
| --- | --- |
| Proxmox SDN, node networking and cluster files | By hand in v1; sharpwire [later](later-proxmox.md). Never sharpstack |
| Public VLANs, subnet prefixes, gateway IPs and FHRP groups in NetBox | sharpwire (created by an admin) |
| Per-VM firewall, ipfilter, cluster ipsets | sharpstack (`app/services/proxmox.py`) |
| PVE users, roles, ACLs | sharpstack |
| Guests: VMs, NICs, cloud-init | sharpstack |
| NetBox tenants, VMs, their interfaces and IPs | sharpstack, tagged `sharpstack-managed` |
| NetBox devices, cabling, fabric VLANs, prefixes and FHRP groups | sharpwire, tagged `sharpwire-managed` |
| MikroTik cores and leafs | sharpwire |

## Public network handoff (v1)

Public VLANs are **shared platform capacity**, as sharpstack already treats them: it picks public subnets by headroom (`app/services/ipam.py`). Customers are isolated by the PVE firewall.

1. An admin creates the VLAN, subnets and gateway in NetBox ([procedure](05-apply-and-rollout.md#v1-procedures)).
2. A person approves the plans, and sharpwire applies them to the cores.
3. An admin creates the VNet in Proxmox, then links the VLAN in sharpstack. `PlatformSubnet` keeps its NetBox VLAN and bridge fields as they are today: the bridge is `vnetNNN`, with no tag on the NIC.

## sharpstack prerequisites

These must be done before customers use the public VLANs.

| # | Change in sharpstack |
| --- | --- |
| 1 | Every NIC on a public VLAN has `firewall=1`, with `macfilter` and `ipfilter` on, and IP protocol 112 dropped in both directions. A NIC without them can hijack its VLAN's gateway ([Isolation](network/public-vlan-vrrp.md#isolation)) |
| 2 | Use the FHRP group's virtual address as the gateway instead of reserving network+1 itself, and never hand it out to a VM |
| 3 | Keep the `vpc` feature off for every organization until phase 2 (`app/services/features.py`), so it makes no SDN writes |
| 4 | Reach the IPv6-only mgmt network: enable IPv6 on the compose network (`docker-compose.prod.yml`). `ssh_node_host_overrides` then holds IPv6 literals |

Removing sharpstack's SDN writes, VNI allocation and `SDN.*` rights comes with [Proxmox targets](later-proxmox.md), when sharpwire becomes the SDN writer.

## Reused from sharpstack

- **Stack and conventions:** Python 3.14, FastAPI, async SQLAlchemy with asyncpg, Alembic, pydantic-settings, ruff, mypy, uv, and pytest against a real Postgres. NetBox 4.7. The naming, error and config rules in sharpstack's `AGENTS.md` (see sharpwire's own `AGENTS.md`).
- **OIDC:** `app/services/oidc.py`, plus groups-claim handling.
- **Audit log:** the `audit_logs` shape and secret redaction.
- **Alerts:** the outbox's dedup key and topic semantics.

Deliberate differences:
- **A Postgres job queue instead of Celery and Redis.** There is one controller with low volume, and the apply gate lives with the plans.
- **A server-rendered operator UI instead of a SPA.** sharpstack's SPA is customer-facing.
- **Kanidm for staff login.** sharpstack's staff use passkeys.

## Deployment

sharpwire is to run as its own compose project (not built yet) with its own Postgres, behind the same outer TLS proxy as sharpstack. Its container network must be IPv6-enabled, because every target's mgmt address is IPv6.

Phase 2 (sharpstack's VPC model) is in [later](later.md#sharpstacks-vpc-model).

# High-level design: public network and sharpwire

Dec 1, 2026 · Draft

The phase 1 network and sharpwire, the controller that gets its config from NetBox to the MikroTik devices. It has no device config: the [network doc](public-vlan-vrrp.md) has that, and the [sharpwire design docs](../README.md) have the controller's detail. Where this HLD and those documents disagree, they win. The addresses are documentation examples.

## 1. Summary

- **Each public subnet is a VLAN,** carried from the Proxmox nodes over an L2-only MLAG leaf pair to two cores.
- **The cores are the gateways,** as a VRRPv3 pair, for the public VLANs and for mgmt.
- **VMs attach to an SDN VNet** per VLAN. The nodes don't route.
- **Mgmt is IPv6-only,** and the cores have only the virtual address on it. Each core is managed on a loopback. Public VLANs are dual-stack.
- **VPC is postponed.** EVPN, VRFs, the BGP underlay and the VyOS gateways are phase 2 ([EVPN doc](proxmox-evpn-ipv6-underlay.md)).
- **NetBox holds the intended state.** sharpwire renders the cores and leafs from it, detects drift, and applies only plans a person has approved, with a rollback armed first.

## 2. Scope

| sharpwire in v1 | By hand in v1 |
| --- | --- |
| Cores: bond, bridge, loopback, core link, mgmt and public VLAN interfaces, addresses, VRRP; upstream BGP and iBGP from build step 6 | Cores: upstream BGP and iBGP until build step 6, firewall, RAs off |
| Leafs: ports, bonds, MLAG, bridge, VLANs, mgmt | Proxmox host networking, SDN and cluster files ([later](../later-proxmox.md)) |
| | Guests and the per-VM firewall (sharpstack) |

## 3. Physical topology

![Physical topology](hld/physical.svg)

Two CCR2116 cores, two CRS317 leafs and Proxmox VE 9 nodes. Every node and each core has one LACP bond with a port on each leaf. The peer-link carries every VLAN. The cores also have a direct link to each other, not drawn (see Resilience). Out-of-band access through IPMI and serial console is required.

## 4. Logical topology

![Logical topology](hld/logical.svg)

| VLAN | Purpose | Members | Gateway |
| --- | --- | --- | --- |
| 10 | Management: GUI, SSH, API, corosync, migration | Nodes, cores, leafs | `2001:db8:100::1`, VRRP |
| 200–299 | Public, one per subnet pair | Nodes, cores | `.1`/`::1` of each subnet, VRRP |
| 4000 | Core link, the second path for iBGP next to the direct cable | Cores, over the leafs' peer-link (L2 only there) | None: a /127 |

Leafs carry the whole public range, so adding a public VLAN changes only NetBox, the cores and SDN.

## 5. Traffic

- **Same VLAN:** across the leafs.
- **Between VLANs, and outbound:** through the VRRP master.
- **Inbound:** either core, straight onto the VLAN. Public traffic is asymmetric, so stateful filtering needs care: whether public VLANs get the cores' own addresses and stateless filters is [open](public-vlan-vrrp.md#open-questions).

## 6. Resilience

| Failure | Recovery |
| --- | --- |
| A bond member or a leaf | LACP and MLAG, about 3 s at worst |
| The VRRP master | The other core, about 3.6 s. No preemption when it returns |
| The master's upstream, or a core's bond | iBGP between the cores, over a direct link. VRRP alone doesn't cover this |
| A node | HA restarts its VMs elsewhere |

Corosync has one link, on mgmt, because the second ran over the postponed underlay.

## 7. Security

- Public VLANs are shared L2 segments. A VM must not be able to speak VRRP or answer ARP for the gateway: the leafs drop VRRP from node ports, and the PVE firewall filters every NIC. **A NIC without the firewall can hijack its VLAN.** See [Isolation](public-vlan-vrrp.md#isolation).
- VMs are kept off mgmt by permissions, not by the bridge: mgmt is `vmbr0.10`, on the bridge VMs use. Guests can't choose their tag, VNets only use public tags, and only admins may attach NICs to `vmbr0` itself.

## 8. sharpwire

![sharpwire architecture](hld/sharpwire.svg)

1. **Build and validate** one model of the whole network from NetBox.
2. **Plan:** render each device, diff it against live state. Drift detection is the same, every 5 minutes.
3. **Approve:** a person approves every plan. Hard guards have no override.
4. **Apply** with a rollback armed on the device, check health, disarm. One device at a time.

In v1 the targets are the cores and leafs, over RouterOS REST. The PVE API and SSH in the figure come [later](../later-proxmox.md).

## 9. Key decisions

| Decision | Why |
| --- | --- |
| VLANs and VRRP instead of EVPN for public | VPC is postponed, and without it the public network needs no overlay |
| SDN zone of type `vlan` | Guests can't choose their VLAN, and EVPN zones can be added beside it |
| sharpwire renders VRRP, mgmt's included | One model for both cores; NetBox FHRP groups hold it |
| No VRRP preemption | A returning core doesn't take traffic before its upstream is up |
| MikroTik first, Proxmox later | Getting config from NetBox to the MikroTik devices is the goal of phase 1 |

**What it costs compared with EVPN:** all routed traffic goes through one core instead of spreading over nodes and cores, failover takes about 3.6 s instead of under 1 s, each IPv4 subnet spends three addresses on gateways, and customers share real L2 segments.

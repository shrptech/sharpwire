# Public network: VLANs with VRRP gateways on the cores

Dec 1, 2026 · Draft

## Overview

The phase 1 network. Each public subnet is a VLAN, carried from the Proxmox nodes over the leaf pair to both cores. The cores are the gateways, as a VRRP pair. VMs attach to a Proxmox SDN VNet, one per VLAN.

There's no EVPN, VXLAN, VRF, FRR or BGP towards the nodes. Those come with VPC in phase 2, designed in the [EVPN doc](proxmox-evpn-ipv6-underlay.md). Public networks are expected to stay on VLANs and VRRP then.

- **Leafs.** Two CRS317-1G-16S+ running MLAG, L2 only. Every node and each core has one LACP bond with a port on each leaf.
- **Cores.** Two CCR2116-12G-4S+. Each has a loopback, and an interface on every public VLAN and on mgmt, with VRRPv3 for the gateway addresses.
- **Nodes.** `bond0` is the only port of `vmbr0`, a VLAN-aware bridge used by both the host and the SDN zone. Mgmt is `vmbr0.10`. The host has no address on any public VLAN.

The examples use documentation prefixes. Items marked **(verify)** come from documentation and haven't been tested in a lab yet.

## Addressing plan

| Purpose | Example | Notes |
| --- | --- | --- |
| Mgmt, VLAN 10 | 2001:db8:100::/64 | Gateway `::1` (VRRP only: the cores have no address of their own here), nodes `::101`…, leafs `::21`/`::22` ([site standard](../10-site-standard.md#addressing)). MTU 1500 |
| Public VLANs | 200–299 | One per VNet. The range is a NetBox VLAN group |
| Public ranges | 198.51.100.0/24 + 2001:db8:70::/48 | Public subnets are carved from these |
| VLAN 200 | 198.51.100.0/26 + 2001:db8:70:200::/64 | Gateway `.1`/`::1`, VRRP only: the cores have no address of their own. MTU 1500 |
| VRRP IDs | mgmt IPv6 10; public IPv4 1, IPv6 2 | One FHRP group per family in NetBox. A VRID only has to be unique within its VLAN |
| Core loopbacks | 2001:db8:ff::/64 | Core A `::1`, core B `::2`, /128 on `lo` |
| Core link, direct | 2001:db8:10:1::/64 | A cable between `sfp-sfpplus4` on each core; core A `::/127`, core B `::1/127` |
| Core link, VLAN 4000 | 2001:db8:10::/64 | Over the leafs, L2 only there: the backup path. Core A `::/127`, core B `::1/127` |
| VRRP priority | core A 200, core B 100 | |

Each subnet spends one address on the gateway: the cores' own IPv4 addresses are link-local. VLANs 101, 102 and 310 are reserved for phase 2.

## Step 1: Leafs

```
/interface ethernet
set [find where name~"sfp-sfpplus"] l2mtu=9500 mtu=9216

/interface bonding
add name=bonding1 slaves=sfp-sfpplus15,sfp-sfpplus16 mode=802.3ad lacp-rate=1sec transmit-hash-policy=layer-3-and-4 mtu=9216
add name=bonding101 slaves=sfp-sfpplus1 mode=802.3ad lacp-rate=1sec transmit-hash-policy=layer-3-and-4 mlag-id=101 mtu=9216
add name=bonding102 slaves=sfp-sfpplus2 mode=802.3ad lacp-rate=1sec transmit-hash-policy=layer-3-and-4 mlag-id=102 mtu=9216
add name=bonding103 slaves=sfp-sfpplus3 mode=802.3ad lacp-rate=1sec transmit-hash-policy=layer-3-and-4 mlag-id=103 mtu=9216
add name=bonding11 slaves=sfp-sfpplus13 mode=802.3ad lacp-rate=1sec transmit-hash-policy=layer-3-and-4 mlag-id=11 mtu=9216
add name=bonding12 slaves=sfp-sfpplus14 mode=802.3ad lacp-rate=1sec transmit-hash-policy=layer-3-and-4 mlag-id=12 mtu=9216

/interface bridge
add name=bridge1 vlan-filtering=yes mlag-peer-port=bonding1

/interface bridge port
add bridge=bridge1 interface=bonding1 frame-types=admit-only-vlan-tagged
add bridge=bridge1 interface=bonding101 frame-types=admit-only-vlan-tagged
add bridge=bridge1 interface=bonding102 frame-types=admit-only-vlan-tagged
add bridge=bridge1 interface=bonding103 frame-types=admit-only-vlan-tagged
add bridge=bridge1 interface=bonding11 frame-types=admit-only-vlan-tagged
add bridge=bridge1 interface=bonding12 frame-types=admit-only-vlan-tagged

/interface bridge vlan
add bridge=bridge1 vlan-ids=10 tagged=bridge1,bonding1,bonding101,bonding102,bonding103,bonding11,bonding12
add bridge=bridge1 vlan-ids=4000 tagged=bonding1,bonding11,bonding12
add bridge=bridge1 vlan-ids=200-299 tagged=bonding1,bonding101,bonding102,bonding103,bonding11,bonding12

/interface vlan
add name=vlan10 interface=bridge1 vlan-id=10
/ipv6 address
add address=2001:db8:100::21/64 interface=vlan10 advertise=no
```

Leaf B is identical apart from its mgmt address (`::22`).

- **The whole public range is one bridge VLAN row**, so a new public VLAN needs no leaf change. **(verify)** that a range row works with MLAG on CRS hardware.
- **The peer-link carries every VLAN.** Without it, VMs behind one leaf lose the gateway, and both cores can become VRRP master.
- **Nodes must not be able to speak VRRP** ([Isolation](#isolation)). The ports to nodes drop IP protocol 112 with a hardware switch rule. Never put it on the core ports or the peer-link. **(verify)** the rule for IPv4 and IPv6.
- **STP:** a guest's BPDUs must not affect the leafs' tree. The edge setting (`restricted-role` or `bpdu-guard`) is chosen when the leafs are first configured.

Ports keep the 9216 MTU, which phase 2 needs. Public VLANs run at 1500.

## Step 2: Cores

Core A:

```
/interface ethernet
set sfp-sfpplus1,sfp-sfpplus2 l2mtu=9500 mtu=9216
set sfp-sfpplus4 l2mtu=9500 mtu=9216 comment=core-b-sfp-sfpplus4

/interface bonding
add name=bonding1 slaves=sfp-sfpplus1,sfp-sfpplus2 mode=802.3ad lacp-rate=1sec transmit-hash-policy=layer-3-and-4 mtu=9216

/interface bridge
add name=bridge1 vlan-filtering=yes frame-types=admit-only-vlan-tagged
/interface bridge port
add bridge=bridge1 interface=bonding1 frame-types=admit-only-vlan-tagged
/interface bridge vlan
add bridge=bridge1 vlan-ids=1-4094 tagged=bridge1,bonding1

/interface vlan
add name=vlan10   interface=bridge1 vlan-id=10   mtu=1500
add name=vlan200  interface=bridge1 vlan-id=200  mtu=1500
add name=vlan4000 interface=bridge1 vlan-id=4000 mtu=9216

/interface vrrp
add name=vrrp10-v6  interface=vlan10  vrid=10 version=3 v3-protocol=ipv6 priority=200 interval=1s preemption-mode=no
add name=vrrp200-v4 interface=vlan200 vrid=1  version=3 v3-protocol=ipv4 priority=200 interval=1s preemption-mode=no
add name=vrrp200-v6 interface=vlan200 vrid=2  version=3 v3-protocol=ipv6 priority=200 interval=1s preemption-mode=no

/ipv6 address
add address=2001:db8:ff::1/128      interface=lo          advertise=no
add address=2001:db8:10:1::/127     interface=sfp-sfpplus4 advertise=no
add address=2001:db8:10::/127       interface=vlan4000    advertise=no
add address=2001:db8:100::1/64      interface=vrrp10-v6   advertise=no
add address=2001:db8:70:200::1/64   interface=vrrp200-v6  advertise=no
/ip address
add address=169.254.100.1/32 interface=vlan200
add address=198.51.100.1/26 interface=vrrp200-v4
```

Core B has loopback `::2`, `::1/127` on both core links, `169.254.100.2/32` on VLAN 200 and `priority=100`. The virtual addresses are the same on both.

- **VLANs sit on a bridge over the bond,** which L3 hardware offload needs (CCR2116, on and in use).
- **Each core has a loopback** on `lo`, a /128 shared over iBGP. It's the core's management address: it doesn't depend on one link.
- **One VRRP interface per VLAN and family.** Verified on CCR2116 with RouterOS 7.25.2 for IPv6: a /64 virtual address, and no address of the core's own on the VLAN (advertisements use link-local).
- **IPv4 VRRP needs an address of the core's own on the VLAN interface** (a CHR pair on 7.25.1, Dec 2, 2026). Without one, the VRRP interface is invalid (`No IPv4 address!`), nothing is advertised and there's no master. A link-local /32 is enough: advertisements come from it, and the backup still has no route onto the VLAN. **The virtual address carries the subnet's mask:** with a /32 the master has no route onto the VLAN either.
- **Mgmt and the public VLANs have only the virtual address** (public VLANs decided Dec 2, 2026). **Never give a core its own address on a VLAN behind a stateful filter,** for two reasons:
  - the backup would have a connected route, deliver replies that arrive at it straight onto the VLAN, and drop them, because its connection tracking never saw the request. With only the VRRP address, a backup has no connected route and hands the traffic to the master;
  - a connected route on a VLAN interface can be hardware-offloaded, and offloaded traffic skips the firewall. The route on the VRRP interface isn't offloaded, and the forward filter was shown to drop outside traffic to mgmt with offload on.
- **No preemption** (decided again Dec 2, 2026). The first deployed cores still run with preemption on, and get `preemption-mode=no` as a planned change.
- **Public traffic goes through the master's CPU** as a result: it isn't offloaded, and the stateful filter sees both directions. Whether the CPU is enough is [open](#open-questions).

Done by hand on the cores, outside what sharpwire renders (BGP until [build step 6](../08-testing-build-plan-risks.md#build-plan)):

- **Router advertisements off** (`/ipv6 nd`, whose default row covers all interfaces). Otherwise VMs learn each core's own link-local address as a default router and bypass VRRP.
- **Firewall:** accept VRRP on `vlan10` and the public VLANs. Add that rule **before** VRRP: a core whose filter drops the advertisements becomes a second master. Filter IPv6 as well as IPv4, input and forward. A new public VLAN needs forward rules for both families.
- **Replies may arrive at the core that isn't master.** Each core's forward filter lets traffic from its uplink to a VRRP VLAN cross to the other core, over both core links, and the other core filters it.
- **Upstream:** eBGP announcing the public ranges.
- **iBGP between the cores,** carrying at least the defaults and the connected public subnets. VRRP doesn't know whether the master has a working upstream, so the master must be able to forward through the other core.
- **A direct link between the cores for that iBGP,** rather than a VLAN over the leafs. sharpwire renders the link itself (the port and its /127, and VLAN 4000 with its /127); the BGP sessions over it are by hand until build step 6. A core that loses its bond keeps announcing the ranges upstream, and must reach the other core by a path that didn't fail with it. VLAN 4000 over the leafs is the second path, for when the cable fails.
- **One iBGP session per core link, with equal preference.** Don't prefer one with local-pref: each core would prefer the other's upstream routes over its own, withdraw its own, and could oscillate. Two sessions share routes over both links.
- **`local.address` on every BGP connection.** Without it, RouterOS picks the source itself, and picks again when any address is added. Adding a loopback moved an unpinned iBGP session to the new address, and it was down for 48 s until the address was removed. An upstream session would fail the same way at its next restart. Pin first, then add addresses. Pinning to the address in use reset no session.

## Step 3: Nodes

```
# /etc/network/interfaces (pve1)
auto lo
iface lo inet loopback

auto nic0
iface nic0 inet manual
    mtu 9216

auto nic1
iface nic1 inet manual
    mtu 9216

auto bond0
iface bond0 inet manual
    bond-slaves nic0 nic1
    bond-mode 802.3ad
    bond-xmit-hash-policy layer3+4
    bond-lacp-rate fast
    bond-miimon 100
    mtu 9216

# Mgmt and the public VLANs
auto vmbr0
iface vmbr0 inet manual
    bridge-ports bond0
    bridge-stp off
    bridge-fd 0
    bridge-vlan-aware yes
    bridge-vids 10 200-299
    mtu 1500

# VLAN 10: mgmt
auto vmbr0.10
iface vmbr0.10 inet6 static
    address 2001:db8:100::101/64
    gateway 2001:db8:100::1
    accept_ra 0
    mtu 1500
    post-up ip link set vmbr0.10 type vlan egress-qos-map 0:6

source /etc/network/interfaces.d/*
```

```
# /etc/sysctl.d/90-sdn.conf
net.ipv4.ip_forward = 0
net.ipv6.conf.all.forwarding = 0
net.ipv6.conf.default.accept_ra = 0
net.ipv6.conf.all.accept_ra = 0
```

- **Mgmt is `vmbr0.10`, on the bridge VMs use** (decided Dec 1, 2026). The bridge carries VLAN 10, so a NIC attached to `vmbr0` itself with tag 10 is on mgmt. What keeps VMs off it: SDN VNets only use public tags, and nobody but admins may use `vmbr0` directly (`SDN.Use` on the zone, never on the bridge).
- **The host never routes for VMs,** so forwarding is off. `accept_ra 0` also protects the host's link-local addresses on the VNet bridges.
- **Adding a public VLAN changes no node file,** because `bridge-vids` is the whole range.

The cluster runs on IPv6 over mgmt, as in the EVPN doc's [Step 3](proxmox-evpn-ipv6-underlay.md#step-3-cluster-on-ipv6): `/etc/hosts`, corosync link0 and the migration network. There are no loopbacks in phase 1, so corosync has **no link1**. A second VLAN on the same bond would share its fate, so one link is accepted; a dedicated NIC is the fix if token timeouts ever appear.

## Step 4: SDN

```
# /etc/pve/sdn/zones.cfg
vlan: public
    bridge vmbr0
    mtu 1500
    ipam pve

# /etc/pve/sdn/vnets.cfg
vnet: vnet200
    zone public
    tag 200
```

- VMs attach to `vnet200` untagged. The guest can't choose its VLAN. Don't give anyone rights to attach NICs to `vmbr0` itself.
- There's no SDN controller, and no SDN subnets: the gateway is on the cores, and NetBox is the IPAM.
- `vmbr0` must exist on every node before the zone is applied.
- Guests get static addresses, through cloud-init.

## Isolation

Public VLANs are real L2 segments shared by customers, with the gateway on the far side. This is weaker than the anycast gateway it replaces, where a VM's gateway was its own node.

| Threat | Protection |
| --- | --- |
| A VM sends VRRP advertisements and takes over the gateway. VRRPv3 has no authentication | The leafs drop protocol 112 from node ports (Step 1). Within a node and between nodes, the PVE firewall drops it |
| A VM answers ARP or ND for the gateway or another VM | PVE firewall with `macfilter` and `ipfilter` on every NIC. **A NIC without `firewall=1` can hijack its whole VLAN** |
| A VM sends router advertisements | PVE firewall (`radv` off) and static guest addressing |
| A VM sends BPDUs | The leafs' edge setting (Step 1) |
| A VM reaches mgmt | **Permissions only:** VLAN 10 is on `vmbr0`, so never grant rights to attach NICs to it. VNets only use public tags |

sharpstack owns the per-VM firewall, so this protection is part of its contract with sharpwire ([sharpstack integration](../09-sharpstack-integration.md)).

## Out-of-band access

A small router of its own, the out-of-band gateway (`<site>-oobgw1`, a MikroTik L009 at the first site), is the way in when the in-band network isn't. It isn't a sharpwire target, and it's configured by hand.

- **What it carries:** the operators' WireGuard VPN, the serial consoles of the cores and leafs, the BMC network (`<site>-oob-ipmi`) and an out-of-band mgmt VLAN (`<site>-oob-mgmt`). It has its own uplink, from another provider than the cores where possible, so losing the cores' upstreams doesn't lose it.
- **Links to the cores:** one routed /127 to each core, on its own port (`ether2` to core A, `ether3` to core B), not over the leafs.
- **Routing, both ways:**
  - each core has a static route for the VPN client range (`2001:db8:c0::/48` here) through its link to the gateway, with `check-gateway=ping`, and passes it to the other core over iBGP;
  - the gateway routes the site's prefixes to core A, with `check-gateway=ping`, and keeps a route through core B at a higher distance;
  - the gateway blackholes the VPN range itself, so traffic to unused VPN addresses stops there.
- **Why the iBGP needs `nexthop-choice=force-self`:** with a link down, the core that lost it reaches the VPN only through the other core. Without `force-self`, the other core passes on the route with the gateway's link address as next hop, which the first core can only resolve through another BGP route. RouterOS doesn't resolve that by default, so the route looks active and goes nowhere. Found by taking down one link: the VPN lost everything behind that core ([site standard](../10-site-standard.md#routing)).
- **Firewall:** as in the [site standard](../10-site-standard.md#firewall). Forward accepts established traffic and drops new traffic from the uplink; a default drop on forward would cut the VPN off from the BMCs.
- **It can't be changed the way the rest is:**
  - its device-mode forbids the scheduler, so no rollback can be armed on it;
  - it has no console behind it.

  Change it only in RouterOS Safe Mode, from a session that stays open, or by hand on site, and never with a change that could affect the ways in (its uplink, its default route, the VPN, its input filter, services, users or certificates) without a second way in ready.
- **Last resort:** MAC-Telnet from a core over its link (`ether2` or `ether3`), allowed only from those ports. Then on site.
- **Power:** a second supply as PoE in (`ether1` on the L009), and PoE out off on the uplink port.

Its failover is tested by taking down one core link at a time ([failover tests](../11-failover-tests.md)).

## Traffic and failures

| Flow | Path |
| --- | --- |
| VM to VM, same VLAN | Across the leafs, never through a core |
| VM to VM, different VLANs | Through the VRRP master |
| VM to the internet | VRRP master, then upstream (or over iBGP to the other core) |
| Internet to a VM | Either core; the backup hands it to the master over a core link |

| Failure | Effect | Recovery |
| --- | --- | --- |
| A bond member or a leaf | LACP and MLAG carry on | About 3 s at worst |
| The VRRP master | The other core takes every gateway | About 3.6 s (three 1 s intervals plus skew), against under 1 s with BFD in the EVPN design |
| A core comes back | Nothing moves | None |
| The cores lose each other but both stay up (a silent split) | Both become master | When they hear each other again the higher priority wins, preemption or not |
| The master's upstream | Traffic goes over iBGP to the other core | BGP |
| A core's bond to the leafs | The other core takes the gateways. Inbound traffic crosses the direct core link | VRRP and BGP |
| A node | HA restarts its VMs elsewhere, on the same VLANs | HA |

## Verification

| # | Check | Command | Expected |
| --- | --- | --- | --- |
| 1 | Bonds | `cat /proc/net/bonding/bond0` | Both members, one aggregator ID |
| 2 | Bridge VLANs | `bridge vlan show dev bond0` | 10 and 200–299 |
| 3 | Host tables | `ip route; ip -6 route show default` | No IPv4 routes. One IPv6 default, via mgmt |
| 4 | VRRP | `/interface vrrp print` on both cores | Every interface is master on exactly one core |
| 5 | Mgmt gateway | `ping 2001:db8:100::1` from a node and a leaf | Replies |
| 6 | Gateways | ping both gateways from a VM on each node | Replies. The neighbour entry is the virtual MAC (`00:00:5e:00:01:01`, `00:00:5e:00:02:02`) |
| 7 | No RAs | `rdisc6 eth0` in a VM | No answer |
| 8 | Isolation | send VRRP, and a forged ARP for the gateway, from a VM | Neither leaves the VM's NIC. With that NIC's firewall off, the cores still see no VRRP |

Failover tests: pull a bond member, reboot a leaf, power off the master (and bring it back), cut the master's upstream, cut the master's bond to the leafs.

## Troubleshooting

| Symptom | Likely cause | Fix |
| --- | --- | --- |
| Both cores are master on a VLAN | The VLAN is missing on the peer-link or a core bond, or the firewall drops protocol 112 | Fix the leaf VLANs or the firewall |
| A VM has two IPv6 default routes | The cores send RAs | Turn off `/ipv6 nd` on the public VLANs |
| An iBGP or upstream session drops when an address is added | The connection has no `local.address` | Pin it on every connection |
| Pings over the VPN drop, from several targets at once | Anything on the path: measure each hop, the VPN endpoint included, and from inside | Don't conclude from one vantage point |
| Traffic stops when a core's upstream fails | No iBGP between the cores | Step 2 |
| Large transfers fail one way only | Stateful filtering with asymmetric paths: a core has its own address on the VLAN | Remove it: VRRP only |
| A VNet doesn't come up on one node | `vmbr0` is missing there | Apply that node's files, then SDN again |

## Open questions

- Is the cores' CPU enough for public traffic that isn't offloaded?
- Failover hasn't been tested on hardware: VRRP (tested on a CHR pair), either core link, a node's bond legs, the loopbacks.

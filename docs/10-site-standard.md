# 10. Site standard

Dec 2, 2026 · Draft

How a site is built, named and secured, as the first rack was built by hand. sharpwire renders and validates against this: every rule here becomes a named rule in the [intent model](02-intent-model.md#rules) or a check in [validation](03-pipeline-and-validation.md#validation) when the code covers it. Until then it is the standard for hand changes too.

Names use `<site>` for the site's slug (for example `s1`), `<vid>` for a VLAN ID and `<n>` for a number. Addresses here are documentation examples, apart from the public resolvers and time servers under [services](#services).

## Devices

| Role | Name | Example |
| --- | --- | --- |
| Core router | `<site>-core<n>` | `s1-core1` |
| Leaf switch | `<site>-leaf<n>` | `s1-leaf1` |
| Out-of-band and VPN gateway | `<site>-oobgw<n>` | `s1-oobgw1` |
| Proxmox node | `<site>-<cluster>-pve<n>` | `s1-c1-pve1` |

## Network names

**Every network has one name, used everywhere it appears:** the NetBox VLAN, the prefix's description, the VLAN or tunnel interface's comment, every address in it and every bridge VLAN row for it. The pattern is `<site>-<area>-<purpose>`.

| Network | Name |
| --- | --- |
| In-band management VLAN | `<site>-infra-mgmt` |
| Link between two devices | `<site>-infra-link-<a>-<b>`, plus `-direct` for a cable when a VLAN also links them |
| Router loopbacks | `<site>-infra-loopbacks` |
| Out-of-band management | `<site>-oob-mgmt` |
| BMC network | `<site>-oob-ipmi` |
| VPN address space, and its client range | `<site>-oob-vpn`, `<site>-oob-vpn-clients` |
| Public customer VLANs | `<site>-public-<vid>`, in the VLAN group `<site>-public`, IDs 200–299 |
| Containers | `<site>-infra`, `<site>-infra-linknets` |

Exceptions: a loopback address is commented `<device>-loopback`, and a provider circuit is `uplink-<provider>-<circuit>` (`uplink-example-link1`) on its port, its addresses and its prefix.

## Interface names

| Kind | Name |
| --- | --- |
| Bridge | `bridge1` |
| Bond on a switch | `bonding<mlag-id>`; `bonding1` where a device has one bond and no MLAG ID (the peer-link, a router's leaf bond). MLAG IDs: `1<n>` for router `n` (`11`), `1<nn>` for node `nn` (`101`); 1 is never one |
| Bond on a host | `bond0` |
| VLAN interface | `vlan<vid>` |
| VRRP | `vrrp<vid>-v4`, `vrrp<vid>-v6` |
| Loopback | `lo` |
| Host NICs, bridge and VLAN | `nic<n>`, `vmbr0`, `vmbr0.<vid>` (Proxmox's names) |
| Host BMC port | `bmc`, whatever the vendor calls it |

## Comments and descriptions

A device's comment is the NetBox description, with ` [sharpwire]` after it on rows sharpwire owns. Physical ports are the exception: their comment comes from cabling.

| Object | Comment |
| --- | --- |
| Physical port | The far end of its cable: `<device>-<port>`. A port without a cable has its NetBox description, or none: a power-only port is described by what it powers from (`power-psu`) |
| Bond, and its bridge port | The far end: `<device>-<bond>`. A bond to a leaf pair is `<site>-leaf1-leaf2` |
| Bridge | `bridge` |
| VLAN interface, bridge VLAN row, address | The network's name. A virtual address carries its FHRP group's name, a core's `1-4094` row its bridge's, the leafs' range row the VLAN group's |
| VRRP interface, and the NetBox FHRP group | `vlan<vid>-<network>-v<4\|6>` |
| Static route | `<destination>-via-<next device>`, `<destination>-blackhole`, `default-via-<next>` |
| BGP connection (its name) | iBGP `<peer>-<path>` (`s1-core2-vlan4000`, `s1-core2-direct`); upstream `<provider>-<circuit>-ipv4\|ipv6` |
| Firewall rule | `fw<4\|6>-<in\|fw\|srcnat>-<what>`, for example `fw6-in-est`, `fw4-in-drop`, `fw6-fw-spoof-drop` |
| Firewall address list | `fw<4\|6>-<purpose>`: `fw6-trusted`, `fw6-own`, `fw6-bgp`, `fw4-https`. Each entry is commented with the network's name, or with a role for a single address (`admin-home-1`), never a person's name |

Physical port comments come from NetBox cabling, so a cable change renames them.

## Addressing

- **Mgmt is IPv6-only.** Routers have only the VRRP virtual address on it and on every public VLAN, as the subnet's prefix length: never an address of their own on a VLAN behind a stateful filter ([why](network/public-vlan-vrrp.md#step-2-cores)). Switches and hosts have their own.
- **Each router has a loopback,** a /128 on `lo` from `<site>-infra-loopbacks`, inside the linknets container. It is the router's management address and its NetBox primary IPv6.
- **IPv4 VRRP needs a router address of its own on the VLAN:** a link-local `169.254.<vid − 100>.<n>/32` for router `n` (VLAN 200: `169.254.100.1`), in NetBox like any address.
- **Links:** a /127 out of a /64 reserved per link, including a link over a VLAN. The lower address goes to the device named first in the link's name.
- **Host mgmt addresses** are `::1<nn>` for node `nn` (`::101`); switches `::2<n>`. Planned hosts get theirs `reserved` in NetBox until they're online.
- **Every network routed to a site is blackholed on the router that announces or owns it**, so traffic to unused addresses stops there instead of looping.

## DNS names

Every address in NetBox has a `dns_name` in the site's zone, `<site>.<domain>` (`s1.example.net`):

| Address | Name |
| --- | --- |
| A device's primary addresses (IPv4 and IPv6), and a planned device's reserved one | `<device>.<zone>` |
| Any other address on an interface | `<interface>.<device>.<zone>`, with a dot in the interface name written as a dash (`vmbr0-10`) |
| A virtual gateway address | `gw-<network>.<zone>` |

Private and out-of-band addresses get names too. Names are published from NetBox: reverse zones now, forward later. An address's NetBox description is its network's name (from the most specific prefix it's in), except loopbacks (`<device>-loopback`).

## Routing

- **iBGP between the two routers runs over every link between them,** one session per link, with equal preference: 9 s hold time, 3 s keepalive, no BFD.
- **iBGP uses `nexthop-choice=force-self`.** Otherwise a router passes on the original next hop (the upstream's or the out-of-band gateway's address). The other router can only reach that through another BGP route, which RouterOS doesn't resolve by default, so the route looks active but goes nowhere. Found by taking down one out-of-band link: the VPN lost everything behind the other router.
- **Changing the next hop re-sends the whole table** (over a million routes) and the other router takes several minutes to settle. By hand, give such a change a rollback window of 15 minutes, and wait for full tables before the next one. sharpwire's fixed 5 minutes ([apply](05-apply-and-rollout.md)) is too short for it: an [open question](08-testing-build-plan-risks.md#open-questions) for build step 6.
- **Every BGP connection has `local.address`,** set before any address is added to the router.
- **Upstream input:** reject the site's own prefixes and anything inside them, IPv6 longer than /48 and IPv4 longer than /24. **Upstream output:** only the site's aggregates.
- **Static routes towards the out-of-band gateway use `check-gateway=ping`,** and the gateway has a lower-preference route through the other router.

## Gateway redundancy

VRRPv3, one group per address family and VLAN. Router 1 has the higher priority. No preemption: a master stays master until it fails, so a router coming back takes nothing over. NetBox holds it as an FHRP group per family with the virtual address and a priority per router. The VRRP accept rule goes in before VRRP is enabled.

## Firewall

**Routers, both families:**
- **input:** drop own sources arriving on the uplink, accept established, related and untracked, ICMP, BGP from the listed peers, VRRP on the VRRP VLANs, SSH and HTTPS from `fw6-trusted` (the VPN clients and mgmt, both IPv6); then drop;
- **forward:** drop own sources from the uplink, accept established, related and untracked, drop unsolicited traffic to the link and loopback space, accept ICMP, accept traffic from `fw6-trusted` and from mgmt outward, let replies cross to the other router over each link; then drop;
- public HTTPS over IPv4 only from `fw4-https`.

**Out-of-band gateway:** input accepts established, HTTPS, ICMP, the VPN's UDP port, and SSH only from the VPN interface; forward accepts established and drops new traffic from the uplink.

**Switches** have no firewall. Their services are limited by source instead.

## Services

| Service | Setting |
| --- | --- |
| telnet, ftp, api, api-ssl, btest | off |
| winbox, reverse-proxy | off |
| ssh, www-ssl, www | `available-from` the VPN client range and mgmt (routers also allow `fw4-https` on `www-ssl`) |
| MAC-Telnet and MAC-WinBox | off, except on the out-of-band gateway from the routers only (its last-resort way in) |
| LLDP and neighbour discovery | internal ports only, never an uplink |
| Router advertisements | off everywhere |
| DNS | `2606:4700:4700::1111`, `2606:4700:4700::1001`; no remote requests |
| NTP | by address, two providers: `2606:4700:f1::1`, `2606:4700:f1::123`, `2001:700:100:425::42`. Cloud time update off |
| Time zone | The site's local time zone |

## Changes on devices

Rules for changing a device, whether by hand or by sharpwire:

1. Read the current state first, and keep a copy.
2. Arm a rollback on the device at T+5 and at boot, and dry-run or parse-check it. Don't change the device's time zone in the same change.
3. Apply in an order that never leaves a rule pointing at something missing. Add before you remove.
4. Read every write back. RouterOS accepts unknown fields silently, and a timed-out write may have been stored.
5. Check from more than one way in, and compare BGP sessions by when they started.
6. Keep a change only if it is still there, the rollback is still pending and there's time left. Then disarm and look again.
7. A device without a scheduler (device-mode) can't arm a rollback, so it is never a sharpwire target. Without a console as well, it is changed only in Safe Mode or by a person, never with a change that can affect the ways in.

## NetBox

- Device status matches reality: `planned` until online.
- Enabled flags, MTUs and serial numbers match the device.
- VLAN groups and prefixes are scoped to the site, and the site's ASN is linked to it.
- Every routed prefix exists, with the network's name as its description. Cables not yet verified are `planned`.

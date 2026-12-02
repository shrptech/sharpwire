# 2. Intent model

Dec 1, 2026 · Draft

NetBox is the single source of truth. Every value that ends up on a device comes from one of two places:

- **a NetBox object** (all core models in v1: devices, interfaces, VLANs, VLAN groups, prefixes, IPs and FHRP groups, plus a few custom fields); or
- **a named rule** in this doc: a fixed shape or constant in code, such as a chain name or the LACP mode.

There is no third place. If a value isn't in the mapping or the rules below, it doesn't belong on a device. The hand bootstrap follows the same rules, so the first diff adopts it.

The intent builder reads NetBox via GraphQL into the vendor-neutral model in `app/intent/models.py`. `app/services/netbox.py` reads a snapshot, one list per kind of object, page by page. NetBox also cuts a list nested in a row (a device's interfaces, an interface's VLANs and addresses, an FHRP group's addresses) at its `MAX_PAGE_SIZE`, without saying so, and such a list can't be paged. So after the lists, each nested list is asked for one row past the longest one read, and the read fails if NetBox has one: raise `MAX_PAGE_SIZE`. `app/intent/builder.py` turns it into the model without any other input. The lists are separate requests, so an edit made while they're read can land between them; a plan's stale check catches that.

- **The fabric is what's tagged `sharpwire-managed`** ([sharpstack integration](09-sharpstack-integration.md#ownership)): devices, VLANs, VLAN groups, prefixes and FHRP groups. Of VLANs and prefixes, only the active ones count. Only active cores and leafs are planned; a node of any status (planned, offline, decommissioning) is still the far end of its leaf bonds. A VLAN is matched by its NetBox object, not its VID, so an interface on another site's VLAN 200 is reported, not mistaken for the public one.
- **Addresses:** only active IP addresses count, and an interface has at most one per family. A second active address is reported, never silently picked. Virtual addresses belong to FHRP groups, not interfaces.
- **Bond peers** follow the members' cable paths (`connected_endpoints`), through patch panels.
- **Every active fabric device is in the model,** managed or not, so validation sees the whole pair. The `sharpwire_managed` custom field is read into the model as `managed`: what sharpwire may change. Nodes are in it only as the far end of leaf bonds.
- **Problems:** when NetBox is missing something or holds it in the wrong shape, the builder reports every problem at once, each saying what to fix in NetBox, then the model's cross-target validation adds its own, one sentence each. Data it can't read at all (a null or a wrong type no check names) is one more problem, never a crash.
- **Order:** it sorts what it builds (by natural name, VLAN ID, and addresses IPv6 first), so the same NetBox data always renders the same config.
- **Platform:** the driver is chosen by the device's NetBox platform (`routeros`, `proxmox`), and the builder rejects a device whose role and platform don't match.

The NetBox token needs view permission on devices, interfaces, device roles, platforms, cables, VLANs, VLAN groups, prefixes, IP addresses, FHRP groups and their assignments, IPAM roles and tags, and on the changelog (core object changes), for the position each plan records. Without the changelog, plans record none, silently. NetBox hides what a token can't view instead of failing, so a missing permission shows up as missing objects. One case would pass unnoticed, a token that sees only some IP addresses, which blinds the in-use guard. So the build fails unless every gateway's virtual address in a public range is among the addresses read from the public ranges.

## NetBox mapping

| Intent | NetBox |
| --- | --- |
| Mgmt VLAN | `ipam.VLAN` with role `mgmt` |
| Public VLAN range | The one `ipam.VLANGroup` tagged `sharpwire-managed`, with a single VID range |
| Public VLANs | `ipam.VLAN` with role `public` in that group |
| Core link VLAN (backup) | `ipam.VLAN` with role `core-link`: on both cores and the core bonds and peer-link, L2 only on the leafs. Its prefix and the cores' addresses on it |
| Core link (direct) | The port of each core cabled to the other core, with its addresses |
| Public subnets | The active `ipam.Prefix`es assigned to a public VLAN, at most one per family. They belong in no VRF, which isn't checked: the VRF isn't read |
| Public ranges | `ipam.Prefix` with role `public`, which contain the subnets. Subnets don't have the role |
| Device kind | Device role `core`, `leaf` or `pve-node` |
| Physical port: name, MTU, enabled | `dcim.Interface` name, `mtu` and `enabled`, plus custom field `l2mtu`. A port NetBox has disabled is rendered `disabled=yes` |
| Bond (LAG) | `dcim.Interface` of type LAG; members are the interfaces whose `lag` is set to it; `mtu`; `mode=tagged` with the mgmt VLAN, and on core bonds and the peer-link the core link VLAN, in `tagged_vlans`, and no untagged VLAN. Every fabric bond also carries the whole public range (a [rule](#routeros)), so public VLANs aren't listed on it |
| Bond peer | The device at the far end of the members' cables |
| MLAG id | Interface custom field `mlag_id`, on the leafs' MLAG bonds only: not on the peer-link, and not on a core's bond |
| Leaf bridge, mgmt interface | `dcim.Interface` of type bridge; a virtual interface with the bridge as parent and the mgmt VLAN as untagged VLAN |
| Core VLAN interface (`vlan10`, `vlan200`) | Virtual `dcim.Interface` with the core's bridge as parent, its VLAN as untagged VLAN, `mtu`, and the IP addresses assigned to it, if any. Mgmt has none: only the virtual address |
| Core bridge | `dcim.Interface` of type bridge; the LAG's `bridge` is set to it |
| Core loopback | The IPv6 /128 `ipam.IPAddress` with role `loopback` on the virtual interface `lo` (an address elsewhere is refused), which is the device's primary IPv6 and the address sharpwire connects to |
| Loopback prefix | The one `ipam.Prefix` with role `loopback` tagged `sharpwire-managed`, which holds the cores' loopbacks |
| Addresses in use | Every `ipam.IPAddress` in the public ranges (GraphQL `parent` filter), other than the FHRP groups' virtual addresses: VMs and reservations, for the in-use guard. Read after the ranges. The virtual addresses must be in the list, as proof the token sees the addresses |
| Core IPv4 VRRP source | The link-local /32 `ipam.IPAddress` on the core's VLAN interface, one per core and VLAN with an IPv4 subnet |
| Addresses | `ipam.IPAddress` assigned to the interface, with its mask |
| Gateway (mgmt and each public VLAN) | One `ipam.FHRPGroup` **per address family**, with protocol `vrrp3`: its group ID is the VRID and its one IP address the virtual address. The same convention as the existing groups in NetBox |
| VRRP priority | `ipam.FHRPGroupAssignment` of the group to each core's VLAN interface: its priority |

sharpstack also writes to NetBox ([sharpstack integration](09-sharpstack-integration.md#ownership)). sharpwire never does: it only reads. Event rules fire only on objects sharpwire uses.

The custom fields `l2mtu`, `mlag_id` and `sharpwire_managed`, and the roles, platforms and tags above, are all v1 needs from the plugin. Everything else is NetBox core. The plugin creates them after every `migrate` (`netbox-plugin/sharpwire_netbox/provisioning.py`). It only adds what's missing, and logs anything it can't create as declared instead of overwriting an admin's change. Its Zone and VNet models, and the custom fields `asn`, `router_id`, `max_subnet_length` and `firewall_enabled`, aren't read in v1 ([Proxmox targets](later-proxmox.md), [phase 2](later.md#phase-2-vpc)).

## Rules

Fixed shapes and constants in code. Each has one home in code, named after the rule (for RouterOS, `app/drivers/routeros/render.py`; the ownership marker in `resources.py`, next to `owned()`; the IPv4 VRRP source range in `app/intent/models.py`, as `VRRP_SOURCE4`, where validation needs it; the defaults a field is put back to in `fields.py`). Changing a rule means changing this table and that code together.

### RouterOS

| Rule | Value |
| --- | --- |
| Bonds | `mode=802.3ad`, `lacp-rate=1sec`, `transmit-hash-policy=layer-3-and-4` |
| IPv6 addresses | `advertise=no` |
| Core bridge | `vlan-filtering=yes`, tagged frames only; the bond is its only port; one bridge VLAN row for `1-4094`, tagged on the bridge and the bond |
| VLAN interfaces | on the core bridge, for mgmt, the core link and each public VLAN |
| VRRP | one interface per FHRP group and core: `vrrp<vid>-v4` or `vrrp<vid>-v6`, by the family of the group's virtual address, on the core's VLAN interface, `version=3`, `v3-protocol` of the family, VRID and priority from NetBox, `interval=1s`, `preemption-mode=no` |
| Virtual addresses | on the VRRP interface, with the subnet's mask NetBox has (without it the master has no route onto the VLAN); IPv6 with `advertise=no` |
| IPv4 VRRP source | a core's own address on a VLAN with an IPv4 gateway is a link-local /32, in `169.254.0.0/16`: RouterOS 7.25 won't run IPv4 VRRP without an address of its own, and a /32 gives the backup no route onto the VLAN ([spike](../spikes/routeros/FINDINGS.md)) |
| BGP connections | `local.address` is always rendered (once BGP comes from NetBox) |
| Ownership marker | `comment="<text> [sharpwire]"` on every row sharpwire adds, or `comment=sharpwire` when NetBox has no text. The text is the interface's NetBox description (a bridge port's is its bond's, an address's its interface's). For a VRRP interface and its virtual address it's the FHRP group's name; for a leaf's bridge VLAN the VLAN's name; for the leafs' public range row the VLAN group's name; for the core's `1-4094` row the bridge's description. Physical ports aren't marked |
| Fields put back | A managed field that goes back to having no value (sharpwire stopped rendering it for a row, or a rollback restores a row that had none) is written with its RouterOS default, because `unset` isn't accepted for these fields: `disabled=no`; `mtu=1500`; a bond's `mode=balance-rr`, `lacp-rate=30secs` and `transmit-hash-policy=layer-2`; a bridge's `vlan-filtering=no`, `mlag-peer-port=none` and `frame-types=admit-all`; a bridge port's `frame-types=admit-all`; a VRRP interface's `vrid=1`, `version=3`, `v3-protocol=ipv4`, `priority=100`, `interval=1s` and `preemption-mode=yes`; an IPv6 address's `advertise=yes`; an empty comment. A field with no default (`mlag-id`, `l2mtu`) is unset. The table is `FIELDS` in `fields.py`, which also holds the routing menus' defaults for [build step 6](08-testing-build-plan-risks.md#build-plan) |
| Port comments | `<device>-<interface>` at the far end of the port's cable in NetBox (through patch panels). Without exactly one interface at the far end, the port's NetBox description, or empty: a cable removed in NetBox clears the comment. Unmarked, and left out of the stale check's fingerprint |
| Leaf bridge | `vlan-filtering=yes`; `mlag-peer-port` (on the bridge: 7.25 has no MLAG menu) is the LAG cabled to the other leaf; one bridge VLAN row per VLAN in the LAGs' tagged VLANs, with the bridge itself tagged where the leaf has a VLAN interface |
| Leaf public range | one bridge VLAN row, `vlan-ids=<first>-<last>` of the public VLAN group, tagged on the peer-link and every edge bond |
| Leaf bridge ports | `frame-types=admit-only-vlan-tagged`, the peer-link included |
| Leaf VRRP filter | drop IP protocol 112 from the ports to nodes; written down after the spike ([network doc Step 1](network/public-vlan-vrrp.md#step-1-leafs)) |
| Leaf STP and ICCP | constants from MikroTik's MLAG documentation for the pinned RouterOS version, written down when the leafs are first configured |

## Plan warnings

Some changes are legal but risky, so the plan shows them as **warnings** that the approver must read before approving. There is no separate override step in v1, because every plan is already approved by a human ([later](later.md#overrides-and-roles)). Plans that would break the management path are a different matter: they're rejected outright by the [hard guards](03-pipeline-and-validation.md#hard-guards).

Warnings are raised for changes to:
- the leaf MLAG config (including a new MLAG bond), or the peer-link joining or leaving a VLAN;
- adopting a row whose hand-written comment isn't in NetBox, because it's replaced;
- a VRRP priority, interval or preemption setting, which can move a gateway;
- a core's plan applied out of the advised order: it changes a gateway the core is master of now, or adds one it has the lower priority for ([rollout](05-apply-and-rollout.md#rollout));
- anything on a core's or leaf's mgmt path that isn't a [hard guard](03-pipeline-and-validation.md#hard-guards) (MTUs, LACP rate, a mgmt gateway's priority, `advertise` on an address there, a node's bond joining or leaving the mgmt VLAN).

A warning can appear after the plan was approved, without the ops changing: which core is master moves the advised order. The plan's page always shows today's warnings, and an apply that finds one the plan doesn't show yet stores it and stops, once ([stale check](05-apply-and-rollout.md#stale-check)).

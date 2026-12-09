# 4. Drivers

Dec 1, 2026 · Draft

Each driver defines its **managed scope**: what it reads, diffs and may change. Outside it, nothing is read for the diff and nothing is touched.

## RouterOS (cores and leafs)

**Transport.** RouterOS REST over HTTPS: to a core's loopback, and to a leaf's mgmt address. Pinned to RouterOS 7.25.

**Managed scope in v1: the rows sharpwire renders.** In each RouterOS menu sharpwire renders into, it owns the rows its render produces, and marks them on the device: its comment is `sharpwire` or ends in ` [sharpwire]`, after the text from NetBox. A comment that merely contains "sharpwire" doesn't count. A marked row that's no longer rendered (a node removed from NetBox, say) is removed. Unmarked rows in those menus are reported in the plan as **unmanaged** and never changed. A hand-bootstrapped row that matches a rendered natural key is adopted: the plan sets its comment, and warns if that loses a hand-written one. Some live states have no safe plan and stop it until someone fixes them by hand: duplicate rows for a rendered or owned key (an op names a row by key only), and a rendered row needing something another row holds (a port in another bond, a VRID already on the interface under another name, an address already on another interface). That leaves room for what is configured by hand on the cores: upstream and core-to-core BGP (until [build step 6](08-testing-build-plan-risks.md#build-plan)), the firewall and system services. Once those are in NetBox, the scope becomes fully declarative ([later](later.md#core-intent-beyond-v1)).

**Leafs are applied too,** one at a time, once the MLAG spike on real hardware has passed ([build plan](08-testing-build-plan-risks.md#build-plan)). Until then the driver diffs them for drift and refuses to apply.

**What is rendered** comes from the intent and the RouterOS rules in [Intent model](02-intent-model.md#routeros). Cores:
- ports, the bond to the leafs, the bridge over it and its VLAN row;
- the loopback, and the core link: the direct port and the core link VLAN interface, with their addresses;
- the mgmt and public VLAN interfaces with their addresses;
- VRRP for mgmt and every public VLAN, with the virtual addresses.

Leafs:
- ports, the peer-link and the MLAG bonds;
- the bridge, MLAG, bridge ports and bridge VLANs, the public range included;
- the mgmt interface and its address.

**Object identity.** Rows are keyed by natural keys, never by `.id`. The driver looks up the current `.id` for a natural key on every request; a failed `PATCH` by name only says "missing or invalid resource identifier".

| Row | Natural key |
| --- | --- |
| Interfaces, bonds, VLAN interfaces, VRRP interfaces | `name` |
| Bridge VLANs | `bridge` + `vlan-ids` |
| Bridge ports | `bridge` + `interface` |
| Addresses | `address` + `interface` |

**Baseline (never removed).** Physical ports and dynamic entries. Users, groups and the service account aren't in any menu sharpwire reads. A rendered port missing from the device stops the plan; sharpwire can't create one.

**The diff** (`app/drivers/routeros/diff.py`) compares only the managed fields listed for each menu in `app/drivers/routeros/fields.py`, normalised (booleans, lists, addresses, durations). A field absent from a GET reads as its RouterOS default, and a managed field sharpwire doesn't render for a row is wanted at its default, so a value set by hand shows as drift. The exception is a port's comment, which is always rendered (its far end, its NetBox description, or empty). Those defaults are RouterOS facts, not intent. They're used to compare, and written in one case: a managed field going back to no value is written with its default (the rule "Fields put back" in [Intent model](02-intent-model.md#routeros)). Each role reads only its own menus for the diff. Validation and health checks also read the BGP connection and session menus, read only, and the VRRP interfaces' state (`master`, `backup`) along with their managed fields ([against live state](03-pipeline-and-validation.md#against-live-state)). The plan's fingerprint covers the managed fields of every row in the diffed menus, including unmanaged rows, except a port's comment.

**Reading.** `app/drivers/routeros/client.py` checks the version first, refusing anything outside 7.25.x, then GETs each of the role's menus with `.proplist` set to the managed fields plus `.id`, `.nextid` and `dynamic`. Reading never writes. The client's write calls (add, set, unset, remove, move, execute) are used only by the apply engine, with a rollback armed ([Apply](05-apply-and-rollout.md#routeros)). The device's certificate is checked against the bootstrap's CA, hostname included.

**REST behaviour the diff relies on** (RouterOS 7.25.1, `spikes/routeros/FINDINGS.md` and the CHR capture in `tests/fixtures/routeros/`):
- Values are strings, and booleans read back normalised (`yes` becomes `true`).
- **Interface and address menus return every field, defaults included. Routing menus leave a field out until it's been written**, even with its default value, and nothing reports the default. So the driver keeps a table of defaults for every field it manages, and treats a missing field as its default.
- `unset` isn't accepted for these fields, so an apply that puts a field back to its default writes the default value.
- **An unknown field is ignored silently:** the write returns 200 and stores nothing. `/ip/service` calls its source limit `available-from` in 7.25, and `address` was accepted and dropped. The apply reads the whole device back and diffs it against the render before it disarms.
- **A new firewall rule reads as `invalid` for a few seconds** after it's added, so validity is checked after a pause.
- **Boolean fields can be missing from rows just added** (`disabled` on a filter rule): treat missing as the default.
- **The route menus are slow on a full BGP table** (over a million routes): an unfiltered read, or a search by anything but the exact prefix, can time out and loads the router. A write can time out and still have been stored, so a timeout means unknown, never failed: read the state before anything else.
- A port's `mtu` and `l2mtu` change flaps that port only (CCR2116, CRS317).
- There is no `/interface/bridge/mlag` in 7.25: MLAG is set on the bridge (`mlag-peer-port`). Read on a CRS317 on 7.25.2. On a CHR (7.25.1) a bridge without MLAG reports `none`, which can be written back, and the peer port can be set before it is a bridge port. How a CRS317 shows a bond without an `mlag-id` isn't captured yet: left out, empty and `none` all read as unset, in the diff and in the MLAG check alike. Confirm it, and that `unset` clears one, on the hardware.
- A CHR has no `l2mtu` on virtio ports; it's checked in the hardware lab.
- **Changing an address in place (`set address=`) keeps the old `network`,** so the route stays wrong (CHR, 7.25.1). An address is keyed by `address` and `interface`, so a changed address is always removed and added, never set. Changing a core's addresses also restarts its VRRP: a short failover.
- `POST /rest/execute` returns HTTP 200 even when the command fails, so the driver checks `ret` every time.
- Deleting an interface leaves its addresses behind, which is why dependents are removed first.
- VRRP fields read on a CCR2116 (7.25.2): `name`, `interface`, `vrid`, `version`, `v3-protocol`, `priority`, `interval`, `preemption-mode` (default on). `master` is absent on a backup, whose interface isn't running. On a CHR (7.25.1) the defaults are VRID 1, version 3, IPv4, priority 100, interval 1 s and preemption on; IPv4 VRRP needs a link-local /32 of the core's own on the VLAN (a CHR pair). A VRRP interface reads `invalid` for a moment after it and its addresses are added, and valid seconds later: read it again before judging.

**Service account.** `read`, `write`, `api`, `rest-api`, `test` ([Security](07-security-and-observability.md#target-accounts)).

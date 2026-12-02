# 11. Failover tests

Dec 2, 2026 · Draft

How to prove a site's redundancy works, before it carries customers and after any change to its design. Each test can be run remotely, and most also on site (pulling a cable or the power), which is closer to a real fault. Written from the tests on the first site, where taking down one out-of-band link found a real fault ([iBGP and `force-self`](network/public-vlan-vrrp.md#out-of-band-access)).

The names and addresses are the [network doc](network/public-vlan-vrrp.md)'s examples: cores A and B, leafs A and B, loopbacks `2001:db8:ff::1` and `::2`, mgmt `2001:db8:100::/64` with its gateway at `::1`, leafs `::21` and `::22`, the first node `::101`, the VPN range `2001:db8:c0::/48`. Keep a site's own copy with its real addresses and results outside the repo.

## Before any test

- **Two people:** one acts, one watches and writes down times.
- **Ways in, open before you start:** the VPN, a terminal with the checks below, and a session on the device you change. On site, also the serial consoles through the out-of-band gateway.
- **The out-of-band gateway** has no console and no scheduler. Remotely, test only its two core links; everything else on it is on site.
- **Arm a rollback** on the device you change, before the change, so a mistake reverts itself even if you lose access:

  ```
  /system scheduler add name=rb interval=5m on-event="<undo command>; /system scheduler remove rb"
  /system scheduler print        # check next-run is 5 minutes away
  # after the test, if all is well:
  /system scheduler remove rb
  ```

- **Abort on any of:**
  - a way in lost and not back within a minute;
  - an upstream BGP session down that the test didn't mean to take down;
  - both cores VRRP master for more than a few seconds;
  - MLAG not connected.

  Undo the change first; investigate after.

## Baseline checks

Run them before, during and after each test, and compare.

From a VPN client:

```
for a in 2001:db8:ff::1 2001:db8:ff::2 2001:db8:100::1 2001:db8:100::21 2001:db8:100::22 2001:db8:100::101; do
  printf "%-22s " $a; ping6 -c3 $a | grep -o "[0-9]* packets received"; done
ping6 -i 0.2 2001:db8:100::101          # leave running during a test, and count the gap
```

On each core:

```
/routing bgp session print            # every session established, and how long it's been up
/interface vrrp print                 # one master and one backup per gateway
/ipv6 route print where dst-address=2001:db8:c0::/48
/ipv6 firewall filter print stats where comment~"drop"
```

On each leaf:

```
/interface bridge monitor bridge1 once     # MLAG connected
/interface bonding monitor [find] once     # every bond has a partner
/ping 2001:4860:4860::8888 count=5         # the leaf's internet, through the VRRP gateway
```

From outside the site, for tests that touch an upstream: ping both loopbacks and the mgmt gateway, and traceroute to the core you're not touching.

**Measure from inside the site, not only from the VPN.** Loss seen only over the VPN is often the VPN itself: ping from a core or a leaf too.

## The tests

| # | Test | Remote | On site | Expect | Then |
| --- | --- | --- | --- | --- | --- |
| 1 | An out-of-band link | Disable `ether2` on the out-of-band gateway, then `ether3`; never both | Pull the cable | The gateway's route to the site moves to the other core in about 10 s (`check-gateway`); everything answers from the VPN; the core that lost its link reaches the VPN through the other core | Enable, or plug in |
| 2a | The direct core link | On core A, arm `rb`, then disable `sfp-sfpplus4` | Pull the cable | The direct iBGP session drops within 9 s (hold time); the VLAN 4000 session carries everything; only a short gap | Enable; the session comes back with a full table in a few minutes |
| 2b | The VLAN core link | On core A, arm `rb`, then disable `vlan4000` | Remove VLAN 4000 from one core bond on both leafs, so the VLAN breaks while the interfaces stay up: the silent failure the 9 s hold time is for | The VLAN session drops within 9 s; the direct one carries everything | Enable, or put the VLAN back |
| 3 | The VRRP master | Reach core A on its loopback, arm `rb`, disable its mgmt VRRP interface | | Core B is master within about 4 s; leafs and nodes keep their gateway and internet; watch both cores' drop counters: replies may now arrive at the core that isn't master | Enable. Without preemption core B stays master: move it back only on purpose |
| 4 | A core losing only its leaf bond | Reach core A through the out-of-band gateway, arm `rb`, disable `bonding1` | Pull both of core A's cables to the leafs | Core B becomes master; core A drops its VRRP state. **If core A stays master, the leafs lose their gateway**: undo at once; that's a design gap to fix (for example tracking the bond) | Enable, or plug in |
| 5 | A node's bond legs | On leaf B, arm `rb`, disable the node's port; then leaf A. Never both | Pull one cable, then the other | The node stays reachable with a gap of a few seconds at most; its `bond0` shows one port, then two | Enable; wait for both partners |
| 6 | One upstream | Reach the core over the VPN on its loopback (never its public address, which is on the link you cut), arm `rb`, disable the uplink. Core B first, then core A | Pull the uplink | Both of its upstream sessions drop; its routes move to the other core over iBGP, with immediate gateways; the site stays reachable from outside through the other upstream; for the master, outbound traffic crosses to the other core: watch its forward drops | Enable; wait for full tables before the next test |
| 7 | One leaf | `/system reboot` on leaf B, then leaf A once MLAG is back | Pull its power | MLAG on the other leaf goes standalone; every bond keeps one member; short gaps only; MLAG reconnects when it's back | |
| 8 | One core | `/system reboot` on core B first, then core A | Pull its power | The other core takes the gateways and carries everything on its own upstream. When the core comes back, BGP takes minutes to reload full tables: note how long traffic suffers if it takes the gateways back early | |
| 9 | The out-of-band gateway's power and uplink | On site only | Pull the main supply (it stays up on PoE in), then the PoE source; pull the uplink (the VPN goes, the rest of the site carries on; the way in is then MAC-Telnet from a core); reboot it | Back within a few minutes with the VPN, its routes and its time | |

## After each test

- Every baseline check is as it was, and every BGP session has a full table again.
- `rb` is removed (`/system scheduler print` shows nothing of it).
- Write down the gap you saw and anything unexpected.
- A failure means: undo, write down what you saw, and fix it before the next test.

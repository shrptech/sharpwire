/interface ethernet
set [find name=sfp-sfpplus15] l2mtu=9500 mtu=9216 comment=leaf-b-sfp-sfpplus15
set [find name=sfp-sfpplus16] l2mtu=9500 mtu=9216 comment=leaf-b-sfp-sfpplus16
set [find name=sfp-sfpplus13] l2mtu=9500 mtu=9216 comment=core-a-sfp-sfpplus1
set [find name=sfp-sfpplus14] l2mtu=9500 mtu=9216 comment=core-b-sfp-sfpplus1
set [find name=sfp-sfpplus1] l2mtu=9500 mtu=9216 comment=pve1-nic0
set [find name=sfp-sfpplus2] l2mtu=9500 mtu=9216 comment=pve2-nic0
set [find name=sfp-sfpplus3] l2mtu=9500 mtu=9216 comment=pve3-nic0
/interface bonding
add name=bonding1 slaves=sfp-sfpplus15,sfp-sfpplus16 mode=802.3ad lacp-rate=1sec transmit-hash-policy=layer-3-and-4 mtu=9216 comment="leaf-b-bonding1 [sharpwire]"
add name=bonding11 slaves=sfp-sfpplus13 mode=802.3ad lacp-rate=1sec transmit-hash-policy=layer-3-and-4 mlag-id=11 mtu=9216 comment="core-a-bonding1 [sharpwire]"
add name=bonding12 slaves=sfp-sfpplus14 mode=802.3ad lacp-rate=1sec transmit-hash-policy=layer-3-and-4 mlag-id=12 mtu=9216 comment=sharpwire
add name=bonding101 slaves=sfp-sfpplus1 mode=802.3ad lacp-rate=1sec transmit-hash-policy=layer-3-and-4 mlag-id=101 mtu=9216 comment="pve1-bond0 [sharpwire]"
add name=bonding102 slaves=sfp-sfpplus2 mode=802.3ad lacp-rate=1sec transmit-hash-policy=layer-3-and-4 mlag-id=102 mtu=9216 comment="pve2-bond0 [sharpwire]"
add name=bonding103 slaves=sfp-sfpplus3 mode=802.3ad lacp-rate=1sec transmit-hash-policy=layer-3-and-4 mlag-id=103 mtu=9216 comment="pve3-bond0 [sharpwire]"
/interface bridge
add name=bridge1 vlan-filtering=yes mlag-peer-port=bonding1 comment="bridge [sharpwire]"
/interface bridge port
add bridge=bridge1 interface=bonding1 frame-types=admit-only-vlan-tagged comment="leaf-b-bonding1 [sharpwire]"
add bridge=bridge1 interface=bonding11 frame-types=admit-only-vlan-tagged comment="core-a-bonding1 [sharpwire]"
add bridge=bridge1 interface=bonding12 frame-types=admit-only-vlan-tagged comment=sharpwire
add bridge=bridge1 interface=bonding101 frame-types=admit-only-vlan-tagged comment="pve1-bond0 [sharpwire]"
add bridge=bridge1 interface=bonding102 frame-types=admit-only-vlan-tagged comment="pve2-bond0 [sharpwire]"
add bridge=bridge1 interface=bonding103 frame-types=admit-only-vlan-tagged comment="pve3-bond0 [sharpwire]"
/interface bridge vlan
add bridge=bridge1 vlan-ids=10 tagged=bridge1,bonding1,bonding11,bonding12,bonding101,bonding102,bonding103 comment="lab-infra-mgmt [sharpwire]"
add bridge=bridge1 vlan-ids=4000 tagged=bonding1,bonding11,bonding12 comment="lab-infra-link-core-a-core-b [sharpwire]"
add bridge=bridge1 vlan-ids=200-299 tagged=bonding1,bonding11,bonding12,bonding101,bonding102,bonding103 comment="lab-public [sharpwire]"
/interface vlan
add name=vlan10 interface=bridge1 vlan-id=10 comment="lab-infra-mgmt [sharpwire]"
/ipv6 address
add address=2001:db8:100::21/64 interface=vlan10 advertise=no comment="lab-infra-mgmt [sharpwire]"

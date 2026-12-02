/interface ethernet
set [find name=sfp-sfpplus1] l2mtu=9500 mtu=9216 comment=leaf-a-sfp-sfpplus14
set [find name=sfp-sfpplus2] l2mtu=9500 mtu=9216 comment=leaf-b-sfp-sfpplus14
set [find name=sfp-sfpplus4] l2mtu=9500 mtu=9216 comment=core-a-sfp-sfpplus4
/interface bonding
add name=bonding1 slaves=sfp-sfpplus1,sfp-sfpplus2 mode=802.3ad lacp-rate=1sec transmit-hash-policy=layer-3-and-4 mtu=9216 comment="lab-leaf1-leaf2 [sharpwire]"
/interface bridge
add name=bridge1 vlan-filtering=yes frame-types=admit-only-vlan-tagged comment="bridge [sharpwire]"
/interface bridge port
add bridge=bridge1 interface=bonding1 frame-types=admit-only-vlan-tagged comment="lab-leaf1-leaf2 [sharpwire]"
/interface bridge vlan
add bridge=bridge1 vlan-ids=1-4094 tagged=bridge1,bonding1 comment="bridge [sharpwire]"
/interface vlan
add name=vlan10 interface=bridge1 vlan-id=10 mtu=1500 comment="lab-infra-mgmt [sharpwire]"
add name=vlan200 interface=bridge1 vlan-id=200 mtu=1500 comment="lab-public-200 [sharpwire]"
add name=vlan4000 interface=bridge1 vlan-id=4000 mtu=9216 comment="lab-infra-link-core-a-core-b [sharpwire]"
/interface vrrp
add name=vrrp10-v6 interface=vlan10 vrid=10 version=3 v3-protocol=ipv6 priority=100 interval=1s preemption-mode=no comment="vlan10-lab-infra-mgmt-v6 [sharpwire]"
add name=vrrp200-v4 interface=vlan200 vrid=1 version=3 v3-protocol=ipv4 priority=100 interval=1s preemption-mode=no comment="vlan200-lab-public-200-v4 [sharpwire]"
add name=vrrp200-v6 interface=vlan200 vrid=2 version=3 v3-protocol=ipv6 priority=100 interval=1s preemption-mode=no comment="vlan200-lab-public-200-v6 [sharpwire]"
/ipv6 address
add address=2001:db8:ff::2/128 interface=lo advertise=no comment="core-b-loopback [sharpwire]"
add address=2001:db8:10:1::1/127 interface=sfp-sfpplus4 advertise=no comment="lab-infra-link-core-a-core-b-direct [sharpwire]"
add address=2001:db8:10::1/127 interface=vlan4000 advertise=no comment="lab-infra-link-core-a-core-b [sharpwire]"
add address=2001:db8:100::1/64 interface=vrrp10-v6 advertise=no comment="vlan10-lab-infra-mgmt-v6 [sharpwire]"
add address=2001:db8:70:200::1/64 interface=vrrp200-v6 advertise=no comment="vlan200-lab-public-200-v6 [sharpwire]"
/ip address
add address=169.254.100.2/32 interface=vlan200 comment="lab-public-200 [sharpwire]"
add address=198.51.100.1/26 interface=vrrp200-v4 comment="vlan200-lab-public-200-v4 [sharpwire]"

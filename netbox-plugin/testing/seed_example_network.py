"""Load the network doc's example network (docs/network/public-vlan-vrrp.md) into a NetBox.

For the dev NetBox on the test config, and the source of the controller's GraphQL snapshot
(tests/fixtures/netbox/). Run it inside NetBox, on an empty database (it refuses otherwise):

    NETBOX_ROOT=$PWD/testing uv run netbox shell --command "exec(open('testing/seed_example_network.py').read())"

Every fabric object is tagged sharpwire-managed, as the intent builder expects (docs/09-sharpstack-integration.md).
Names follow the site standard (docs/10-site-standard.md) for the site `lab`, apart from the devices, which keep the
network doc's core A and B, leaf A and B. It also creates a superuser `admin` (password `admin`) and an API token for
the controller, printed at the end. These are dev-only credentials, so it refuses a NetBox without DEVELOPER = True.
"""

from dcim.models import Cable, Device, DeviceRole, DeviceType, Interface, Manufacturer, Platform, Site
from django.conf import settings
from django.db import transaction
from django.db.backends.postgresql.psycopg_any import NumericRange
from extras.models import Tag
from ipam.models import VLAN, FHRPGroup, FHRPGroupAssignment, IPAddress, Prefix, Role, VLANGroup
from users.models import Token, User

if not settings.DEVELOPER:
    raise SystemExit("This seed creates admin/admin. Run it only on a dev NetBox (DEVELOPER = True).")
if Device.objects.exists():
    raise SystemExit("This NetBox already has devices. Seed an empty one.")

MGMT, LINK, PUB = 10, 4000, 200
SFP = "10gbase-x-sfpp"


def role(slug):
    return Role.objects.get(slug=slug)


def managed(obj):
    """Tag a fabric object sharpwire-managed, so the intent builder reads it."""
    obj.tags.add(Tag.objects.get(slug="sharpwire-managed"))
    return obj


with transaction.atomic():
    site = Site.objects.create(name="lab", slug="lab")

    group = managed(
        VLANGroup.objects.create(name="lab-public", slug="lab-public", vid_ranges=[NumericRange(200, 299, bounds="[]")])
    )
    vlans = {
        MGMT: managed(VLAN.objects.create(vid=MGMT, name="lab-infra-mgmt", role=role("mgmt"))),
        LINK: managed(VLAN.objects.create(vid=LINK, name="lab-infra-link-core-a-core-b", role=role("core-link"))),
        PUB: managed(VLAN.objects.create(vid=PUB, name="lab-public-200", role=role("public"), group=group)),
    }

    def prefix(cidr, **kwargs):
        return managed(Prefix.objects.create(prefix=cidr, **kwargs))

    prefix("2001:db8:100::/64", vlan=vlans[MGMT], description="lab-infra-mgmt")
    prefix("2001:db8:10::/64", vlan=vlans[LINK], description="lab-infra-link-core-a-core-b")
    prefix("198.51.100.0/26", vlan=vlans[PUB], description="lab-public-200")
    prefix("2001:db8:70:200::/64", vlan=vlans[PUB], description="lab-public-200")
    prefix("2001:db8:ff::/64", role=role("loopback"), description="lab-infra-loopbacks")
    prefix("198.51.100.0/24", role=role("public"))
    prefix("2001:db8:70::/48", role=role("public"))

    mikrotik = Manufacturer.objects.create(name="MikroTik", slug="mikrotik")
    generic = Manufacturer.objects.create(name="Generic", slug="generic")
    ccr = DeviceType.objects.create(manufacturer=mikrotik, model="CCR2116-12G-4S+", slug="ccr2116")
    crs = DeviceType.objects.create(manufacturer=mikrotik, model="CRS317-1G-16S+", slug="crs317")
    server = DeviceType.objects.create(manufacturer=generic, model="Server", slug="server")

    def device(name, kind, device_type, platform):
        return managed(
            Device.objects.create(
                name=name,
                role=DeviceRole.objects.get(slug=kind),
                device_type=device_type,
                platform=Platform.objects.get(slug=platform),
                site=site,
                custom_field_data={"sharpwire_managed": True},
            )
        )

    def iface(dev, name, type_, **kwargs):
        tagged = kwargs.pop("tagged", None)
        addresses = kwargs.pop("addresses", ())
        address_role = kwargs.pop("address_role", None)
        obj = Interface.objects.create(device=dev, name=name, type=type_, **kwargs)
        if tagged:
            obj.tagged_vlans.set([vlans[v] for v in tagged])
        for address in addresses:
            IPAddress.objects.create(address=address, assigned_object=obj, role=address_role or "")
        return obj

    def port(dev, name, **kwargs):
        return iface(dev, name, SFP, mtu=9216, custom_field_data={"l2mtu": 9500}, **kwargs)

    def vlan_iface(dev, vid, parent, *addresses, mtu=None):
        return iface(
            dev, f"vlan{vid}", "virtual", parent=parent, mode="access", untagged_vlan=vlans[vid], mtu=mtu,
            addresses=addresses, description=vlans[vid].name,
        )  # fmt: skip

    def cable(a, b):
        Cable.objects.create(a_terminations=[a], b_terminations=[b])

    # Leafs: the CRS317 MLAG pair (network doc Step 1).
    leaf_ports = {}
    for x, host in (("a", 21), ("b", 22)):
        leaf = device(f"leaf-{x}", "leaf", crs, "routeros")
        other = "b" if x == "a" else "a"
        bridge = iface(leaf, "bridge1", "bridge", description="bridge")
        bonds = {
            "bonding1": (None, (15, 16), (MGMT, LINK), f"leaf-{other}-bonding1"),
            **{f"bonding10{i}": (100 + i, (i,), (MGMT,), f"pve{i}-bond0") for i in (1, 2, 3)},
            "bonding11": (11, (13,), (MGMT, LINK), "core-a-bonding1"),
            "bonding12": (12, (14,), (MGMT, LINK), ""),
        }
        for name, (mlag_id, ports, tagged, description) in bonds.items():
            lag = iface(
                leaf, name, "lag", mtu=9216, mode="tagged", tagged=tagged, description=description,
                custom_field_data={"mlag_id": mlag_id} if mlag_id else {},
            )  # fmt: skip
            for n in ports:
                leaf_ports[(x, n)] = port(leaf, f"sfp-sfpplus{n}", lag=lag)
        mgmt = iface(
            leaf, f"vlan{MGMT}", "virtual", parent=bridge, mode="access", untagged_vlan=vlans[MGMT],
            addresses=(f"2001:db8:100::{host}/64",), description=vlans[MGMT].name,
        )  # fmt: skip
        leaf.primary_ip6 = mgmt.ip_addresses.get()
        leaf.save()
    for n in (15, 16):
        cable(leaf_ports[("a", n)], leaf_ports[("b", n)])

    # Cores: CCR2116 (network doc Step 2). VRRP only on mgmt and the public VLANs: no address of their own there,
    # apart from the link-local /32 IPv4 VRRP needs.
    directs = []
    core_vlan = {}
    for name, n, leaf_port in (("core-a", 0, 13), ("core-b", 1, 14)):
        core = device(name, "core", ccr, "routeros")
        bridge = iface(core, "bridge1", "bridge", description="bridge")
        lag = iface(
            core, "bonding1", "lag", mtu=9216, mode="tagged", tagged=(MGMT, LINK), bridge=bridge,
            description="lab-leaf1-leaf2",
        )  # fmt: skip
        p1 = port(core, "sfp-sfpplus1", lag=lag)
        p2 = port(core, "sfp-sfpplus2", lag=lag)
        cable(p1, leaf_ports[("a", leaf_port)])
        cable(p2, leaf_ports[("b", leaf_port)])
        directs.append(
            port(
                core,
                "sfp-sfpplus4",
                addresses=(f"2001:db8:10:1::{n}/127",),
                description="lab-infra-link-core-a-core-b-direct",
            )
        )
        lo = iface(
            core, "lo", "virtual", addresses=(f"2001:db8:ff::{n + 1}/128",), address_role="loopback",
            description=f"{name}-loopback",
        )  # fmt: skip
        core.primary_ip6 = lo.ip_addresses.get()
        core.save()
        core_vlan[(name, MGMT)] = vlan_iface(core, MGMT, bridge, mtu=1500)
        vlan_iface(core, LINK, bridge, f"2001:db8:10::{n}/127", mtu=9216)
        # IPv4 VRRP needs an address of the core's own on the VLAN: a link-local /32 (site standard).
        core_vlan[(name, PUB)] = vlan_iface(core, PUB, bridge, f"169.254.100.{n + 1}/32", mtu=1500)
    cable(*directs)

    # The gateways: one FHRP group per VLAN and family, VRRPv3, core A first.
    for vid, vrid, address in (
        (MGMT, 10, "2001:db8:100::1/64"),
        (PUB, 1, "198.51.100.1/26"),
        (PUB, 2, "2001:db8:70:200::1/64"),
    ):
        family = 4 if "." in address else 6
        fhrp = managed(
            FHRPGroup.objects.create(name=f"vlan{vid}-{vlans[vid].name}-v{family}", protocol="vrrp3", group_id=vrid)
        )
        IPAddress.objects.create(address=address, assigned_object=fhrp, role="vrrp")
        for core_name, priority in (("core-a", 200), ("core-b", 100)):
            FHRPGroupAssignment.objects.create(group=fhrp, interface=core_vlan[(core_name, vid)], priority=priority)

    # A VM's address in VLAN 200, as sharpstack would record it: the public subnet is in use.
    IPAddress.objects.create(address="198.51.100.10/26", description="vm1")

    # Nodes: only their bonds to the leafs matter to the network (network doc Step 3).
    for i in (1, 2, 3):
        node = device(f"pve{i}", "pve-node", server, "proxmox")
        bond = iface(node, "bond0", "lag", mtu=9216, mode="tagged", tagged=(MGMT,))
        nic0 = iface(node, "nic0", SFP, mtu=9216, lag=bond)
        nic1 = iface(node, "nic1", SFP, mtu=9216, lag=bond)
        cable(nic0, leaf_ports[("a", i)])
        cable(nic1, leaf_ports[("b", i)])
        iface(node, "vmbr0", "bridge")
        iface(
            node, f"vmbr0.{MGMT}", "virtual", mode="access", untagged_vlan=vlans[MGMT],
            addresses=(f"2001:db8:100::10{i}/64",),
        )  # fmt: skip

    admin = User.objects.create_superuser("admin", password="admin")
    token = Token.objects.create(user=admin, description="sharpwire controller (dev)")

print(f"Seeded. NETBOX_TOKEN=nbt_{token.key}.{token.token}")

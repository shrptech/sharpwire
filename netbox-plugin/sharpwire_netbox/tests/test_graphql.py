import importlib.util
import json
import sys
import unittest
from pathlib import Path
from types import ModuleType
from unittest import mock

from django.test import SimpleTestCase, override_settings
from django.urls import reverse
from graphql import parse, validate
from ipam.models import VRF, Prefix
from utilities.testing import APITestCase

from sharpwire_netbox.models import VNet, Zone


class GraphQLTest(APITestCase):
    """VNets with their zone's VRF and L3VNI, and their subnets.

    EVPN-era shape, reworked with the Proxmox targets; not read in v1.
    """

    @classmethod
    def setUpTestData(cls) -> None:
        vrf = VRF.objects.create(name="vrf_public")
        zone = Zone.objects.create(kind="public", vrf=vrf, l3vni=20000, mtu=1500)
        vnet = VNet.objects.create(zone=zone, vni=200, status="active")
        vnet.subnets.set(
            [
                Prefix.objects.create(prefix="198.51.100.0/26", vrf=vrf),
                Prefix.objects.create(prefix="2001:db8:70:200::/64", vrf=vrf),
            ]
        )
        # Changing subnets re-plans an active VNet, so mark it active afterwards.
        VNet.objects.filter(pk=vnet.pk).update(status="active")
        VNet.objects.create(zone=zone, vni=201)

    @override_settings(LOGIN_REQUIRED=True)
    def test_vnet_list(self) -> None:
        self.add_permissions(
            "sharpwire_netbox.view_vnet", "sharpwire_netbox.view_zone", "ipam.view_prefix", "ipam.view_vrf"
        )
        query = """
        {
          vnet_list(filters: {status: {exact: STATUS_ACTIVE}}) {
            name vni status
            zone { kind l3vni mtu vrf { name } }
            subnets { prefix vrf { name } }
          }
        }
        """
        response = self.client.post(reverse("graphql"), data={"query": query}, format="json", **self.header)
        self.assertHttpStatus(response, 200)
        data = json.loads(response.content)
        self.assertNotIn("errors", data)
        self.assertEqual(
            data["data"]["vnet_list"],
            [
                {
                    "name": "vnet200",
                    "vni": 200,
                    "status": "active",
                    "zone": {"kind": "public", "l3vni": 20000, "mtu": 1500, "vrf": {"name": "vrf_public"}},
                    "subnets": [
                        {"prefix": "198.51.100.0/26", "vrf": {"name": "vrf_public"}},
                        {"prefix": "2001:db8:70:200::/64", "vrf": {"name": "vrf_public"}},
                    ],
                }
            ],
        )


# The repo this plugin is developed in: the controller's NetBox client, and the snapshot its builder is tested from.
REPO = Path(__file__).resolve().parents[3]
CONTROLLER = REPO / "app" / "services" / "netbox.py"
SNAPSHOT = REPO / "tests" / "fixtures" / "netbox" / "example_network.json"


def controller() -> ModuleType:
    """app/services/netbox.py, loaded by path: the controller isn't installed next to NetBox. Only its query text is
    used, so httpx, which NetBox doesn't ship, is stood in for when it's missing."""
    spec = importlib.util.spec_from_file_location("sharpwire_controller_netbox", CONTROLLER)
    module = importlib.util.module_from_spec(spec)
    stand_ins = {} if importlib.util.find_spec("httpx") else {"httpx": mock.MagicMock()}
    with mock.patch.dict(sys.modules, stand_ins):
        spec.loader.exec_module(module)
    return module


@unittest.skipUnless(CONTROLLER.exists(), "the controller's source isn't next to the plugin")
@unittest.skipUnless(sys.version_info >= (3, 14), "the controller's source needs Python 3.14 (uv sync --python 3.14)")
class ControllerQueriesTest(SimpleTestCase):
    """Every query the controller sends is valid against this NetBox's GraphQL schema: a NetBox upgrade that renames
    a field or a filter fails here, not at the first reconcile."""

    def queries(self) -> dict[str, str]:
        netbox = controller()
        snapshot = json.loads(SNAPSHOT.read_text())
        bodies: dict[str, str | None] = dict.fromkeys(netbox.LIST_QUERIES)
        bodies[netbox.PUBLIC_ADDRESSES] = netbox.public_addresses_query(["198.51.100.0/24", "2001:db8:100::/56"])
        bodies.update(netbox.cut_list_queries(snapshot))
        self.assertEqual(set(netbox.CUT_LISTS), set(netbox.cut_list_queries(snapshot)))
        # As sent: list_query() adds the pagination argument and the braces.
        return {key: netbox.list_query(key, 0, body) for key, body in bodies.items()}

    def errors(self, query: str) -> list[str]:
        from netbox.graphql.schema import schema

        return [error.message for error in validate(schema._schema, parse(query))]

    def test_every_query_is_valid(self) -> None:
        queries = self.queries()
        self.assertGreaterEqual(len(queries), 8)
        for key, query in queries.items():
            with self.subTest(key):
                self.assertEqual(self.errors(query), [])

    def test_a_field_or_filter_netbox_doesnt_have_is_caught(self) -> None:
        query = self.queries()["device_list"]
        self.assertIn("primary_ip6", query)
        self.assertTrue(self.errors(query.replace("primary_ip6", "primary_ip7")))
        self.assertTrue(self.errors(query.replace("role: {slug:", "role: {slag:")))

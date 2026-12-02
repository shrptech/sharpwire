"""The apply engine on the CHR lab (spikes/routeros/), with core-a applied: kept, failed mid-apply, and fired by its timer.

Needs ROUTEROS_LAB_URL, ROUTEROS_LAB_CA, ROUTEROS_LAB_USER and ROUTEROS_LAB_PASSWORD, and the service account's group
with the `test` policy for pings. The CHR's NICs stand in for core-a's ports (tests/fixtures/routeros/capture.py), and
virtio ports have no l2mtu, so the lab leaves that field out. Each test leaves the CHR as core-a renders.
"""

import asyncio
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta

import pytest

from app.drivers.routeros import diff as routeros_diff
from app.drivers.routeros.apply import Apply, Health, write
from app.drivers.routeros.client import RouterOSClient, tls_context
from app.drivers.routeros.diff import LiveState
from app.drivers.routeros.plan import CORE_MENUS, fingerprint
from app.drivers.routeros.render import render_core
from app.drivers.routeros.resources import Resource
from app.drivers.routeros.script import FIRED, script_name
from app.intent.models import Network
from app.schemas.plan import Op
from tests.fixtures.example_network import example_network
from tests.fixtures.routeros.capture import PORTS, _swap

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not os.environ.get("ROUTEROS_LAB_URL"), reason="ROUTEROS_LAB_URL doesn't point at the CHR lab"),
]

NETWORK = example_network()
CORE = NETWORK.core_by_name["core-a"]


def lab_desired(network: Network = NETWORK) -> list[Resource]:
    """core-a's render with the CHR's port names, and without l2mtu."""
    return [
        Resource(
            path=r.path,
            fields=tuple((k, _swap(v, PORTS)) for k, v in r.fields if k != "l2mtu"),
            key_fields=r.key_fields,
            kind=r.kind,
        )
        for r in render_core(network, network.core_by_name["core-a"])
    ]


DESIRED = lab_desired()
# The lab CHR is a lone core: its own gateways are master, nothing else answers.
SPEC = Health(interfaces={}, gateways=("vrrp10-v6", "vrrp200-v4", "vrrp200-v6"), pings=("2001:db8:100::1",), bgp=False)


@asynccontextmanager
async def lab() -> AsyncIterator[RouterOSClient]:
    async with RouterOSClient(
        os.environ["ROUTEROS_LAB_URL"],
        os.environ["ROUTEROS_LAB_USER"],
        os.environ["ROUTEROS_LAB_PASSWORD"],
        tls_context(os.environ["ROUTEROS_LAB_CA"]),
    ) as client:
        yield client


async def converge(client: RouterOSClient) -> None:
    """Put the CHR back to core-a's render, without the engine."""
    live = await client.read(CORE_MENUS)
    for op in routeros_diff.diff(DESIRED, live, CORE_MENUS).ops:
        await write(client, op)


async def drift(client: RouterOSClient) -> None:
    await client.set("interface/vrrp", {"name": "vrrp200-v4"}, {"priority": "150"})
    await client.remove("ipv6/address", {"address": "2001:db8:70:200::1/64", "interface": "vrrp200-v6"})


def engine(client: RouterOSClient, live: LiveState, run: str, ops: list[Op], rollback_after: timedelta) -> Apply:
    return Apply(
        device=client,
        connect=lab,
        run=run,
        desired=DESIRED,
        menus=CORE_MENUS,
        ops=ops,
        inverse_ops=list(routeros_diff.inverse(live, ops, CORE_MENUS)),
        expected_fingerprint=fingerprint(live, CORE_MENUS),
        spec=SPEC,
        rollback_after=rollback_after,
    )


async def test_an_apply_on_the_chr_is_kept() -> None:
    async with lab() as client:
        await converge(client)
        await drift(client)
        live = await client.read(CORE_MENUS)
        ops = list(routeros_diff.diff(DESIRED, live, CORE_MENUS).ops)
        assert len(ops) == 2

        result = await engine(client, live, "lab-keep", ops, timedelta(minutes=5))()

        assert result.status == "kept", result.log
        assert routeros_diff.diff(DESIRED, await client.read(CORE_MENUS), CORE_MENUS).ops == ()
        assert await client.find("system/scheduler", {"name": "sharpwire-rb-lab-keep-at"}) is None
        assert await client.find("system/script", {"name": script_name("lab-keep")}) is None
        assert result.export.startswith("#") and "vrrp200-v4" in result.export


async def test_a_failed_op_on_the_chr_is_rolled_back_by_the_real_script() -> None:
    async with lab() as client:
        await converge(client)
        await drift(client)
        live = await client.read(CORE_MENUS)
        ops = list(routeros_diff.diff(DESIRED, live, CORE_MENUS).ops)
        # RouterOS refuses an address on an interface that doesn't exist: the third op fails.
        ops.append(
            Op(
                action="add",
                path="ip/address",
                key={"address": "192.0.2.9/32", "interface": "nowhere"},
                fields={"address": "192.0.2.9/32", "interface": "nowhere"},
            )
        )

        result = await engine(client, live, "lab-fail", ops, timedelta(minutes=5))()

        assert result.status == "rolled_back", result.log
        assert "op 3" in result.detail
        assert fingerprint(await client.read(CORE_MENUS), CORE_MENUS) == fingerprint(live, CORE_MENUS)
        rows = await client.rows("system/script", {"name": script_name("lab-fail")}, ("comment",))
        assert rows[0]["comment"] == FIRED
        await client.remove("system/script", {"name": script_name("lab-fail")})
        await converge(client)


async def test_the_armed_timer_fires_on_the_chr_by_itself() -> None:
    async with lab() as client:
        await converge(client)
        await drift(client)
        live = await client.read(CORE_MENUS)
        ops = list(routeros_diff.diff(DESIRED, live, CORE_MENUS).ops)
        run = engine(client, live, "lab-fire", ops, timedelta(seconds=40))

        assert await run._arm()
        for op in ops:
            await write(client, op)
        assert routeros_diff.diff(DESIRED, await client.read(CORE_MENUS), CORE_MENUS).ops == ()
        # The controller goes away. The device reverts the change on its own at T+40 s.
        await asyncio.sleep(70)

        assert fingerprint(await client.read(CORE_MENUS), CORE_MENUS) == fingerprint(live, CORE_MENUS)
        rows = await client.rows("system/script", {"name": script_name("lab-fire")}, ("comment",))
        assert rows[0]["comment"] == FIRED
        assert await client.find("system/scheduler", {"name": "sharpwire-rb-lab-fire-at"}) is None
        assert await client.find("system/scheduler", {"name": "sharpwire-rb-lab-fire-boot"}) is None
        await client.remove("system/script", {"name": script_name("lab-fire")})
        await converge(client)


async def test_removing_a_public_vlan_and_a_default_roll_back_on_the_chr() -> None:
    """The riskier shapes, on RouterOS: removing a VLAN interface with its VRRP interfaces and addresses (their
    inverse re-adds every row in order, values quoted as read), and a field set whose inverse goes back to its
    RouterOS default. A refused last op makes the real script roll it all back."""
    from tests.drivers.test_routeros_diff import without_vlan200

    async with lab() as client:
        await converge(client)
        # The bond's hash policy at its default (layer-2), so the plan's inverse writes the default back.
        await client.set("interface/bonding", {"name": "bonding1"}, {"transmit-hash-policy": "layer-2"})
        live = await client.read(CORE_MENUS)
        desired = lab_desired(without_vlan200())
        ops = list(routeros_diff.diff(desired, live, CORE_MENUS).ops)
        paths = {(op.action, op.path) for op in ops}
        assert {("remove", "interface/vlan"), ("remove", "interface/vrrp"), ("remove", "ip/address")} <= paths
        assert ("set", "interface/bonding") in paths
        ops.append(
            Op(
                action="add",
                path="ip/address",
                key={"address": "192.0.2.9/32", "interface": "nowhere"},
                fields={"address": "192.0.2.9/32", "interface": "nowhere"},
            )
        )
        run = engine(client, live, "lab-shapes", ops, timedelta(minutes=5))
        run.desired = desired

        result = await run()

        assert result.status == "rolled_back", result.log
        assert fingerprint(await client.read(CORE_MENUS), CORE_MENUS) == fingerprint(live, CORE_MENUS)
        await client.remove("system/script", {"name": script_name("lab-shapes")})
        await converge(client)

import json
import re
from typing import Any

import httpx
import pytest

from app.services import netbox
from app.services.netbox import (
    CUT_LISTS,
    LIST_QUERIES,
    PAGE_SIZE,
    PUBLIC_ADDRESSES,
    NetBoxError,
    fetch_intent_snapshot,
    latest_change_id,
    list_query,
)

URL = "https://netbox.example.invalid"
TOKEN = "nbt_key.secret"


def client(handler: httpx.MockTransport) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=handler)


def _list_and_offset(request: httpx.Request) -> tuple[str, int]:
    query = json.loads(request.content)["query"]
    # The key the answer goes under (an alias for some lists), and the list's own offset: the first in the query.
    key = re.match(r"\{\s*(\w+)", query)
    offset = re.search(r"offset: (\d+)", query)
    assert key is not None and offset is not None
    return key.group(1), int(offset.group(1))


async def test_reads_every_list_page_by_page_with_a_bearer_token() -> None:
    # NetBox's MAX_PAGE_SIZE may be lower than PAGE_SIZE: here it returns two rows per page.
    rows = {key: [{"n": i} for i in range(5)] for key in LIST_QUERIES}
    seen: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        key, offset = _list_and_offset(request)
        return httpx.Response(200, json={"data": {key: rows.get(key, [])[offset : offset + 2]}})

    async with client(httpx.MockTransport(handle)) as c:
        snapshot = await fetch_intent_snapshot(URL + "/", TOKEN, c)

    # No public ranges among the rows, so no addresses are read for them.
    assert snapshot == {**rows, PUBLIC_ADDRESSES: []}
    assert {str(r.url) for r in seen} == {f"{URL}/graphql/"}
    assert {r.headers["Authorization"] for r in seen} == {f"Bearer {TOKEN}"}
    # Three pages of rows and an empty one per list, then the checks for cut nested lists, which find nothing.
    assert len(seen) == len(LIST_QUERIES) * 4 + len(CUT_LISTS)


def test_every_list_reads_only_fabric_objects() -> None:
    for key, query in LIST_QUERIES.items():
        assert 'tags: {slug: {exact: "sharpwire-managed"}}' in query, key
        # VLAN groups, FHRP groups and their assignments have no status in NetBox. Devices of every status are read:
        # a node that isn't active is still the far end of its leaf bonds (the builder keeps only active routers).
        if key not in ("vlan_group_list", "fhrp_group_list", "fhrp_assignments", "device_list"):
            assert "status: {exact: STATUS_ACTIVE}" in query, key
        paged = list_query(key, 2000)
        assert f"pagination: {{offset: 2000, limit: {PAGE_SIZE}}}" in paged, key
        assert "{page}" not in paged, key


@pytest.mark.parametrize(
    ("response", "message"),
    [
        (httpx.Response(403, json={"detail": "Invalid token"}), "Check NETBOX_URL and NETBOX_TOKEN."),
        (httpx.Response(200, text="<html>"), "Check NETBOX_URL and NETBOX_TOKEN."),
        (httpx.Response(200, json=[1, 2]), "returned something unexpected"),
        (httpx.Response(200, json={"data": None, "errors": [{"message": "x"}]}), "NetBox rejected the intent query."),
        (httpx.Response(200, json={"data": None}), "NetBox returned no data"),
        (httpx.Response(200, json={"data": {"other": []}}), "NetBox returned no data"),
    ],
)
async def test_errors_say_what_to_check(response: httpx.Response, message: str) -> None:
    async with client(httpx.MockTransport(lambda _: response)) as c:
        with pytest.raises(NetBoxError, match=message):
            await fetch_intent_snapshot(URL, TOKEN, c)


@pytest.mark.parametrize(
    "response",
    [httpx.Response(500), httpx.Response(200, json={"data": None, "errors": [{"message": "bad token nbt_x"}]})],
)
async def test_the_token_is_never_logged(response: httpx.Response, caplog: pytest.LogCaptureFixture) -> None:
    async with client(httpx.MockTransport(lambda _: response)) as c:
        with pytest.raises(NetBoxError):
            await fetch_intent_snapshot(URL, TOKEN, c)
    assert caplog.records
    assert "secret" not in caplog.text


async def test_reads_the_addresses_in_the_public_ranges_after_the_ranges() -> None:
    queries: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        query = json.loads(request.content)["query"]
        queries.append(query)
        key, offset = _list_and_offset(request)
        rows: list[object] = []
        if key == "role_prefixes":
            rows = [
                {"prefix": "198.51.100.0/24", "role": {"slug": "public"}},
                {"prefix": "2001:db8:ff::/64", "role": {"slug": "loopback"}},
            ]
        elif key == PUBLIC_ADDRESSES:
            rows = [{"address": "198.51.100.10/26", "role": None}]
        return httpx.Response(200, json={"data": {key: rows[offset:]}})

    async with client(httpx.MockTransport(handle)) as c:
        snapshot = await fetch_intent_snapshot(URL, TOKEN, c)

    assert snapshot[PUBLIC_ADDRESSES] == [{"address": "198.51.100.10/26", "role": None}]
    assert 'parent: ["198.51.100.0/24"]' in next(q for q in queries if PUBLIC_ADDRESSES in q)


# --- Nested lists --------------------------------------------------------------------------------------------------

# The longest lists here: one interface on a device, two tagged VLANs and one address on an interface, one address
# on an FHRP group.
NESTED: dict[str, list[Any]] = {
    "device_list": [
        {
            "name": "leaf-a",
            "interfaces": [{"name": "bonding1", "tagged_vlans": [{"id": "1"}, {"id": "2"}], "ip_addresses": [{}]}],
        },
        {"name": "pve1", "interfaces": []},
    ],
    "fhrp_group_list": [{"name": "gw", "ip_addresses": [{"address": "2001:db8::1/64"}]}],
}
# What NetBox answers when it holds one row more than it returned.
MORE = {
    "cut_interfaces": ({"name": "leaf-a", "more_interfaces": [{"id": "9"}]}, "leaf-a's interfaces"),
    "cut_interface_lists": (
        {"name": "leaf-a", "interfaces": [{"more_tagged_vlans": [], "more_ip_addresses": [{"id": "9"}]}]},
        "leaf-a's interfaces' tagged VLANs or IP addresses",
    ),
    "cut_fhrp_addresses": ({"name": "gw", "more_ip_addresses": [{"id": "9"}]}, "gw's IP addresses"),
}
NOTHING_MORE: dict[str, Any] = {
    "cut_interfaces": {"name": "leaf-a", "more_interfaces": []},
    "cut_interface_lists": {"name": "leaf-a", "interfaces": [{"more_tagged_vlans": [], "more_ip_addresses": []}]},
    "cut_fhrp_addresses": {"name": "gw", "more_ip_addresses": []},
}


def _nested(answers: dict[str, Any], queries: list[str]) -> httpx.MockTransport:
    def handle(request: httpx.Request) -> httpx.Response:
        queries.append(json.loads(request.content)["query"])
        key, offset = _list_and_offset(request)
        rows = [answers[key]] if key in answers else NESTED.get(key, [])
        return httpx.Response(200, json={"data": {key: rows[offset:]}})

    return httpx.MockTransport(handle)


async def test_asks_for_a_row_past_the_longest_nested_list() -> None:
    assert MORE.keys() == NOTHING_MORE.keys() == CUT_LISTS.keys()
    queries: list[str] = []
    async with client(_nested(NOTHING_MORE, queries)) as c:
        snapshot = await fetch_intent_snapshot(URL, TOKEN, c)
    assert snapshot["device_list"] == NESTED["device_list"]
    # Each check's first page.
    asked = "\n".join(q for q in queries if re.match(r"\{\s*cut_", q) and f"offset: 0, limit: {PAGE_SIZE}" in q)
    assert "more_interfaces: interfaces(pagination: {offset: 1, limit: 1})" in asked
    assert "more_tagged_vlans: tagged_vlans(pagination: {offset: 2, limit: 1})" in asked
    assert asked.count("more_ip_addresses: ip_addresses(pagination: {offset: 1, limit: 1})") == 2
    # The checks read the same fabric objects as the lists they check.
    assert asked.count('tags: {slug: {exact: "sharpwire-managed"}}') == len(CUT_LISTS)


@pytest.mark.parametrize("key", list(MORE))
async def test_a_nested_list_netbox_cut_short_is_refused(key: str) -> None:
    # NetBox cuts a nested list at MAX_PAGE_SIZE silently: a leaf missing interfaces would have its bonds removed.
    row, what = MORE[key]
    async with client(_nested({**NOTHING_MORE, key: row}, [])) as c:
        with pytest.raises(NetBoxError, match=f"only part of {what}: .* Raise MAX_PAGE_SIZE"):
            await fetch_intent_snapshot(URL, TOKEN, c)


async def test_a_list_that_never_ends_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    # A NetBox that ignores the offset would otherwise be read forever.
    monkeypatch.setattr(netbox, "MAX_ROWS", 5)
    calls = 0

    def handle(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        key, _ = _list_and_offset(request)
        return httpx.Response(200, json={"data": {key: [{"n": 1}, {"n": 2}]}})

    async with client(httpx.MockTransport(handle)) as c:
        with pytest.raises(NetBoxError, match="more than 5 rows for device_list"):
            await fetch_intent_snapshot(URL, TOKEN, c)
    assert calls == 3


# --- The changelog position ----------------------------------------------------------------------------------------


async def test_latest_change_id_reads_the_newest_changelog_entry() -> None:
    seen: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"count": 2, "results": [{"id": 42, "action": "update"}]})

    async with client(httpx.MockTransport(handle)) as c:
        assert await latest_change_id(URL + "/", TOKEN, c) == 42
    assert seen[0].url.path == "/api/core/object-changes/"
    assert dict(seen[0].url.params) == {"ordering": "-id", "limit": "1"}
    assert seen[0].headers["Authorization"] == f"Bearer {TOKEN}"


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(200, json={"results": []}),
        httpx.Response(200, json={"results": [{"id": "42"}]}),
        httpx.Response(200, json={"results": ["42"]}),
        httpx.Response(200, json=[{"id": 42}]),
        httpx.Response(200, text="<html>"),
        httpx.Response(403, json={"detail": "You do not have permission to perform this action."}),
    ],
    ids=["no-entries", "text-id", "not-an-object", "not-a-page", "not-json", "no-permission"],
)
async def test_latest_change_id_is_none_when_netbox_cant_say(response: httpx.Response) -> None:
    # The plan is still built, without a position.
    async with client(httpx.MockTransport(lambda _: response)) as c:
        assert await latest_change_id(URL, TOKEN, c) is None


async def test_latest_change_id_never_logs_the_token(caplog: pytest.LogCaptureFixture) -> None:
    async with client(httpx.MockTransport(lambda _: httpx.Response(500))) as c:
        assert await latest_change_id(URL, TOKEN, c) is None
    assert caplog.records
    assert "secret" not in caplog.text

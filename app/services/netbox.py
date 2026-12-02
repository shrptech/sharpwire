"""Reading intent from NetBox's GraphQL API (NetBox 4.7, with the sharpwire plugin's custom fields, roles and tags).

The intent builder (`app/intent/builder.py`) reads a snapshot: one list per kind of object, saved as is for test
fixtures (tests/fixtures/netbox/). Only fabric objects are read: those tagged `sharpwire-managed`, and of devices,
VLANs and prefixes only the active ones. NetBox caps every list at MAX_PAGE_SIZE, so each list is read page by page.

The lists are separate requests, so an edit in NetBox while they're read can land between them. A plan's stale check
(docs/03-pipeline-and-validation.md) catches that.

The token needs view permission on: devices, interfaces, device roles, platforms, cables, VLANs, VLAN groups,
prefixes, IP addresses, FHRP groups and their assignments, IPAM roles and tags, and on the changelog (core object
changes), for the position a plan records.
Without it, NetBox hides objects instead of failing, and the build reports them as missing.
"""

import json
import logging
from typing import Any

import httpx

logger = logging.getLogger(__name__)

TAG = "sharpwire-managed"
DEVICE_ROLES = ("core", "leaf", "pve-node")
VLAN_ROLES = ("mgmt", "core-link", "public")
PREFIX_ROLES = ("loopback", "public")


def _strings(values: tuple[str, ...]) -> str:
    """A GraphQL list of strings (JSON's syntax is the same)."""
    return json.dumps(list(values))


# What each list asks NetBox for. {page} is replaced by the pagination argument.
_TAGGED = f'tags: {{slug: {{exact: "{TAG}"}}}}'
_ACTIVE = "status: {exact: STATUS_ACTIVE}"

LIST_QUERIES = {
    "device_list": f"""
  device_list(filters: {{role: {{slug: {{in_list: {_strings(DEVICE_ROLES)}}}}}, {_TAGGED}}}, {{page}}) {{
    name
    status
    role {{ slug }}
    platform {{ slug }}
    custom_fields
    primary_ip6 {{ address }}
    interfaces {{
      name
      description
      type
      mtu
      mode
      enabled
      custom_fields
      lag {{ name }}
      parent {{ name }}
      bridge {{ name }}
      untagged_vlan {{ id vid }}
      tagged_vlans {{ id vid }}
      ip_addresses {{ address status role }}
      connected_endpoints {{ ... on InterfaceType {{ name device {{ name }} }} }}
    }}
  }}""",
    "vlan_list": f"""
  vlan_list(filters: {{role: {{slug: {{in_list: {_strings(VLAN_ROLES)}}}}}, {_ACTIVE}, {_TAGGED}}}, {{page}}) {{
    id
    vid
    name
    role {{ slug }}
    group {{ id }}
  }}""",
    "vlan_group_list": f"""
  vlan_group_list(filters: {{{_TAGGED}}}, {{page}}) {{
    id
    name
    vid_ranges
  }}""",
    "vlan_prefixes": f"""
  vlan_prefixes: prefix_list(
    filters: {{vlan: {{role: {{slug: {{in_list: {_strings(VLAN_ROLES)}}}}}}}, {_ACTIVE}, {_TAGGED}}}, {{page}}
  ) {{
    prefix
    vlan {{ id vid }}
  }}""",
    "role_prefixes": f"""
  role_prefixes: prefix_list(
    filters: {{role: {{slug: {{in_list: {_strings(PREFIX_ROLES)}}}}}, {_ACTIVE}, {_TAGGED}}}, {{page}}
  ) {{
    prefix
    role {{ slug }}
  }}""",
    "fhrp_group_list": f"""
  fhrp_group_list(filters: {{{_TAGGED}}}, {{page}}) {{
    id
    name
    protocol
    group_id
    ip_addresses {{ address status }}
  }}""",
    "fhrp_assignments": f"""
  fhrp_assignments: fhrp_group_assignment_list(filters: {{group: {{{_TAGGED}}}}}, {{page}}) {{
    priority
    group {{ id }}
    interface {{ ... on InterfaceType {{ name device {{ name }} untagged_vlan {{ id vid }} }} }}
  }}""",
}

# Read after role_prefixes: every address in the public ranges, for the in-use guard.
PUBLIC_ADDRESSES = "public_addresses"


def public_addresses_query(ranges: list[str]) -> str:
    return f"""
  {PUBLIC_ADDRESSES}: ip_address_list(filters: {{parent: {_strings(tuple(ranges))}}}, {{page}}) {{
    address
    role
  }}"""


PAGE_SIZE = 1000


class NetBoxError(Exception):
    """NetBox couldn't be read. The message says what to check; the cause is chained."""


def list_query(key: str, offset: int, body: str | None = None) -> str:
    page = f"pagination: {{offset: {offset}, limit: {PAGE_SIZE}}}"
    return "{" + (body or LIST_QUERIES[key]).replace("{page}", page) + "\n}"


async def fetch_intent_snapshot(
    netbox_url: str, netbox_token: str, client: httpx.AsyncClient | None = None
) -> dict[str, Any]:
    """Every list the intent builder reads: the input of `app.intent.builder.build_network()`.

    The token is a NetBox 4.7 v2 token (`nbt_<key>.<secret>`), sent as a Bearer token. It's never logged.
    """
    if client is None:
        async with httpx.AsyncClient(timeout=60) as own:
            return await _fetch(netbox_url, netbox_token, own)
    return await _fetch(netbox_url, netbox_token, client)


async def _fetch(netbox_url: str, netbox_token: str, client: httpx.AsyncClient) -> dict[str, Any]:
    snapshot: dict[str, Any] = {}
    for key in LIST_QUERIES:
        snapshot[key] = await _list(netbox_url, netbox_token, client, key, None)
    ranges = sorted(p["prefix"] for p in snapshot["role_prefixes"] if (p.get("role") or {}).get("slug") == "public")
    snapshot[PUBLIC_ADDRESSES] = (
        await _list(netbox_url, netbox_token, client, PUBLIC_ADDRESSES, public_addresses_query(ranges))
        if ranges
        else []
    )
    return snapshot


async def _list(netbox_url: str, netbox_token: str, client: httpx.AsyncClient, key: str, body: str | None) -> list[Any]:
    rows: list[Any] = []
    # Page until NetBox returns an empty page: its MAX_PAGE_SIZE may be lower than PAGE_SIZE.
    while True:
        page = (await _post(netbox_url, netbox_token, client, list_query(key, len(rows), body))).get(key)
        if not isinstance(page, list):
            raise NetBoxError("NetBox returned no data for the intent query.")
        if not page:
            return rows
        rows += page


async def _post(netbox_url: str, netbox_token: str, client: httpx.AsyncClient, query: str) -> dict[str, Any]:
    url = f"{netbox_url.rstrip('/')}/graphql/"
    headers = {"Authorization": f"Bearer {netbox_token}", "Accept": "application/json"}
    try:
        response = await client.post(url, json={"query": query}, headers=headers)
        response.raise_for_status()
        body = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("NetBox GraphQL request failed", exc_info=True)
        raise NetBoxError("NetBox's GraphQL API couldn't be read. Check NETBOX_URL and NETBOX_TOKEN.") from exc
    if not isinstance(body, dict):
        raise NetBoxError("NetBox's GraphQL API returned something unexpected. Check NETBOX_URL.")
    if body.get("errors"):
        logger.warning("NetBox GraphQL returned errors: %s", body["errors"])
        raise NetBoxError(
            "NetBox rejected the intent query. Check that it runs NetBox 4.7, "
            "and that the token can view what docs/02-intent-model.md lists."
        )
    data = body.get("data")
    if not isinstance(data, dict):
        raise NetBoxError("NetBox returned no data for the intent query.")
    return data


async def latest_change_id(netbox_url: str, netbox_token: str, client: httpx.AsyncClient | None = None) -> int | None:
    """The id of NetBox's newest changelog entry, which a plan records as the intent's position.

    Read before the snapshot, so a change made while the snapshot is read is newer than the position. None when
    NetBox can't say (no entries, or the token can't view the changelog): the plan is still built.
    """
    url = f"{netbox_url.rstrip('/')}/api/core/object-changes/"
    headers = {"Authorization": f"Bearer {netbox_token}", "Accept": "application/json"}
    try:
        if client is None:
            async with httpx.AsyncClient(timeout=30) as own:
                response = await own.get(url, params={"ordering": "-id", "limit": 1}, headers=headers)
        else:
            response = await client.get(url, params={"ordering": "-id", "limit": 1}, headers=headers)
        response.raise_for_status()
        results = response.json().get("results") or []
    except httpx.HTTPError, ValueError, AttributeError:
        logger.warning("NetBox's changelog couldn't be read", exc_info=True)
        return None
    first = results[0] if results and isinstance(results[0], dict) else {}
    change_id = first.get("id")
    return change_id if isinstance(change_id, int) else None

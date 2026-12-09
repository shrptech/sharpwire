"""The fields sharpwire manages in each RouterOS menu: how to compare them, and their RouterOS defaults.

RouterOS leaves a field at its default out of a GET (spikes/routeros/FINDINGS.md, Q1), so the diff reads a
missing field as its default. A field sharpwire manages but doesn't render for a row is wanted at its default, so
a value set by hand, or one sharpwire stopped rendering, shows as drift. Fields not listed here are never compared.
A port's comment is always rendered (its far end, its NetBox description, or empty), so a stale one is cleared.

These defaults are RouterOS facts, not intent. They're used to compare, and one is written to a device in one case:
a managed field that goes back to having no value (sharpwire stopped rendering it, or a rollback puts back a row that
had none) is written with its default, since `unset` isn't accepted for these fields (`reset_value`). That is the
rule "Fields put back" in docs/02-intent-model.md, which lists them.
None means "unset": the field is absent when it has no value.

What a CHR on 7.25.1 showed (tests/fixtures/routeros/):
- interface and address menus return every field, defaults included, so their defaults below are as read;
- routing menus leave a field out until it's been written, even with its default value, and `get` doesn't report
  it either. Their defaults are RouterOS's documented ones. That only matters for a field sharpwire doesn't render,
  and an absent field and one written back to its default compare equal, as they should;
- `unset` isn't accepted for these fields, so a field going back to its default is written with the default;
- virtio ports have no `l2mtu`, which needs the hardware lab.

On 7.25 there is no `/interface/bridge/mlag`: MLAG is `mlag-peer-port` and its siblings on the bridge (a CRS317 on
7.25.2, read over REST). A bridge without MLAG reports `mlag-peer-port` as `none`, which can be written back, and
the peer port may be set before it's a bridge port (a CHR on 7.25.1).

A bond without an `mlag-id` is read as unset whether the device leaves the field out, shows it empty or shows `none`
(any whole-number field reading `none` is unset). Which of those a CRS317 shows hasn't been captured, and neither
has whether it takes `unset mlag-id`: confirm both on the hardware before leaf apply.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from ipaddress import ip_address, ip_interface
from typing import Literal

FieldKind = Literal["str", "bool", "int", "list", "ip", "duration"]


@dataclass(frozen=True)
class Field:
    kind: FieldKind = "str"
    default: str | None = None


STR, BOOL, INT, LIST, IP, DURATION = (Field(k) for k in ("str", "bool", "int", "list", "ip", "duration"))
COMMENT = Field()
DISABLED = Field("bool", "no")

# Fields read along with the managed ones but never compared: runtime state for the checks against live state
# (docs/03-pipeline-and-validation.md#against-live-state). REST shows `master: true` on the master and `backup: true`
# on a backup (CCR2116, 7.25.2).
OBSERVED: Mapping[str, tuple[str, ...]] = {"interface/vrrp": ("master", "backup")}

# Menu path -> managed field -> how it compares.
FIELDS: Mapping[str, Mapping[str, Field]] = {
    "interface/ethernet": {
        "name": STR,
        "mtu": Field("int", "1500"),
        # Hardware-dependent, and always shown.
        "l2mtu": INT,
        "comment": COMMENT,
        "disabled": DISABLED,
    },
    "interface/bonding": {
        "name": STR,
        "slaves": LIST,
        "mode": Field("str", "balance-rr"),
        "lacp-rate": Field("str", "30secs"),
        "transmit-hash-policy": Field("str", "layer-2"),
        "mlag-id": INT,
        "mtu": Field("int", "1500"),
        "comment": COMMENT,
        "disabled": DISABLED,
    },
    "interface/bridge": {
        "name": STR,
        "vlan-filtering": Field("bool", "no"),
        "mlag-peer-port": Field("str", "none"),
        "frame-types": Field("str", "admit-all"),
        "comment": COMMENT,
        "disabled": DISABLED,
    },
    "interface/bridge/port": {
        "bridge": STR,
        "interface": STR,
        "frame-types": Field("str", "admit-all"),
        "comment": COMMENT,
        "disabled": DISABLED,
    },
    "interface/bridge/vlan": {
        "bridge": STR,
        "vlan-ids": LIST,
        "tagged": LIST,
        "comment": COMMENT,
        "disabled": DISABLED,
    },
    "interface/vlan": {
        "name": STR,
        "interface": STR,
        "vlan-id": INT,
        "mtu": Field("int", "1500"),
        "comment": COMMENT,
        "disabled": DISABLED,
    },
    "interface/vrrp": {
        "name": STR,
        "interface": STR,
        "vrid": Field("int", "1"),
        "version": Field("int", "3"),
        "v3-protocol": Field("str", "ipv4"),
        "priority": Field("int", "100"),
        "interval": Field("duration", "1s"),
        "preemption-mode": Field("bool", "yes"),
        "comment": COMMENT,
        "disabled": DISABLED,
    },
    "ipv6/address": {
        "address": IP,
        "interface": STR,
        "advertise": Field("bool", "yes"),
        "comment": COMMENT,
        "disabled": DISABLED,
    },
    "ip/address": {
        "address": IP,
        "interface": STR,
        "comment": COMMENT,
        "disabled": DISABLED,
    },
    "routing/bgp/instance": {
        "name": STR,
        "as": INT,
        "router-id": IP,
        "comment": COMMENT,
    },
    "routing/bfd/configuration": {
        "interfaces": LIST,
        "min-rx": Field("duration", "200ms"),
        "min-tx": Field("duration", "200ms"),
        "multiplier": Field("int", "5"),
        "comment": COMMENT,
        "disabled": DISABLED,
    },
    "routing/filter/rule": {
        "chain": STR,
        "rule": STR,
        "comment": COMMENT,
        "disabled": DISABLED,
    },
    "routing/bgp/connection": {
        "name": STR,
        "instance": STR,
        "afi": Field("list", "ip"),
        "local.role": STR,
        "local.address": IP,
        "remote.address": IP,
        "remote.as": INT,
        "use-bfd": Field("bool", "no"),
        "nexthop-choice": Field("str", "default"),
        "input.filter": STR,
        "output.filter-chain": STR,
        "output.default-originate": Field("str", "never"),
        "comment": COMMENT,
        "disabled": DISABLED,
    },
}

# REST reads booleans back as true/false; writes and RouterOS script take yes/no.
_BOOLS = {"yes": "yes", "true": "yes", "no": "no", "false": "no"}
_UNITS = {"w": 604_800_000_000, "d": 86_400_000_000, "h": 3_600_000_000, "m": 60_000_000, "s": 1_000_000}
_UNITS |= {"ms": 1_000, "us": 1}


def _duration_us(value: str) -> int:
    """RouterOS times: `300ms`, `1s`, `1m30s`, `00:01:30`, or a bare number of seconds."""
    if ":" in value:
        hours, minutes, seconds = value.split(":")
        return round((int(hours) * 3600 + int(minutes) * 60 + float(seconds)) * 1_000_000)
    total, number = 0, ""
    i = 0
    while i < len(value):
        c = value[i]
        if c.isdigit() or c == ".":
            number += c
            i += 1
            continue
        unit = value[i : i + 2] if value[i : i + 2] in ("ms", "us") else c
        total += round(float(number) * _UNITS[unit])
        number = ""
        i += len(unit)
    if number:
        total += round(float(number) * _UNITS["s"])
    return total


NOT_STORED = "(not stored)"


def redacted(row: Mapping[str, str]) -> dict[str, str]:
    """A row as read in full, fit to keep in a run's record: a password or key is replaced by a note that it had
    one. By name, for any menu: `password`, `tcp-md5-key`, `private-key`, `secret`, `passphrase`."""
    secret = ("password", "secret", "passphrase")
    return {
        k: NOT_STORED if v and (k.endswith("key") or any(word in k for word in secret)) else v for k, v in row.items()
    }


def is_true(value: str | None) -> bool:
    """A RouterOS boolean that is on, however it's written. Missing is off."""
    return _BOOLS.get(value or "") == "yes"


def names(value: str | None) -> set[str]:
    """The members of a comma-separated list, as RouterOS writes ports, bonds and VLAN IDs."""
    return {v.strip() for v in (value or "").split(",") if v.strip()}


def reset_value(path: str, name: str) -> str | None:
    """What to write so a field has no value of sharpwire's any more: its RouterOS default, or an empty comment.
    None when the field has neither and must be unset."""
    spec = FIELDS.get(path, {}).get(name)
    if spec is not None and spec.default is not None:
        return spec.default
    return "" if name == "comment" else None


def at_default(path: str, name: str, row: Mapping[str, str]) -> bool:
    """Whether a live row's field is unset or at its RouterOS default."""
    spec = FIELDS[path][name]
    value = row.get(name)
    return value in (None, "") or normalise(spec, value) == normalise(spec, spec.default)


def normalise(field: Field, value: str | None) -> str | None:
    """A value in a form two equal values share. Anything unparseable compares as written, so it shows as drift."""
    if value is None:
        return None
    # Interface menus show an empty field as "": for a field with no default, that's unset.
    if value == "" and field.default is None:
        return None
    try:
        match field.kind:
            case "bool":
                return _BOOLS.get(value, value)
            case "int":
                # `none` is how RouterOS shows some unset numbers (see the module docstring on mlag-id).
                return None if value == "none" else str(int(value))
            case "list":
                # An empty list reads back as "": the same as unset.
                return ",".join(sorted(names(value))) or None
            case "ip":
                return str(ip_interface(value) if "/" in value else ip_address(value))
            case "duration":
                return f"{_duration_us(value)}us"
            case "str":
                return value
    except ValueError, KeyError:
        return value

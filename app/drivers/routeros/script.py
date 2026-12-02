"""The armed rollback as a RouterOS script (docs/05-apply-and-rollout.md#routeros).

The script is built from a plan's inverse ops. Each op runs in its own `:do { } on-error={ }`, so a failed op doesn't
stop the rest and the script restores what it can after a partial apply. When it runs, it removes both scheduler
entries that arm it, then marks itself as fired in its own comment: whether a rollback fired is read from that
marker, never from `run-count`, which resets at boot (spikes/routeros/FINDINGS.md, Q3).

Rows are found by their natural keys, never `.id`. Every value is quoted, so nothing in it is read as script.
"""

from collections.abc import Sequence

from app.drivers.routeros.fields import FIELDS
from app.schemas.plan import Op

PREFIX = "sharpwire-rb-"
FIRED = "sharpwire rollback fired"


def script_name(run: str) -> str:
    return f"{PREFIX}{run}"


def scheduler_names(run: str) -> tuple[str, str]:
    """The one-shot entry at T+N, and the `startup` entry that covers a reboot past T+N."""
    return f"{PREFIX}{run}-at", f"{PREFIX}{run}-boot"


def quote(value: str) -> str:
    """A RouterOS string literal: backslash, double quote and `$` escaped, and nothing left unquoted."""
    escaped = value.replace("\\", "\\\\").replace('"', '\\"').replace("$", "\\$").replace("\n", "\\n")
    return f'"{escaped}"'


def _find(key: dict[str, str]) -> str:
    return "[find " + " ".join(f"{k}={quote(v)}" for k, v in key.items()) + "]"


# REST reads booleans back as true/false, but RouterOS script takes only yes/no ("invalid value of disabled, must
# be either yes or no", a CHR on 7.25.1): inverse ops carry values as read, so they're translated here.
_SCRIPT_BOOL = {"true": "yes", "false": "no", "yes": "yes", "no": "no"}


def _value(path: str, name: str, value: str) -> str:
    spec = FIELDS.get(path, {}).get(name)
    if spec is not None and spec.kind == "bool":
        return _SCRIPT_BOOL.get(value.lower(), value)
    return value


def _assign(path: str, fields: dict[str, str | None]) -> str:
    """`k="v"` for each field, and `!k` to unset a field that has no value to go back to."""
    parts = []
    for k, v in fields.items():
        if v is None:
            default = FIELDS[path][k].default if k in FIELDS.get(path, {}) else None
            parts.append(
                f"{k}={quote(_value(path, k, default))}"
                if default is not None
                else ('comment=""' if k == "comment" else f"!{k}")
            )
        else:
            parts.append(f"{k}={quote(_value(path, k, v))}")
    return " ".join(parts)


def command(op: Op) -> str:
    """One op as a RouterOS command."""
    menu = "/" + op.path.replace("/", " ")
    match op.action:
        case "add":
            line = f"{menu} add {_assign(op.path, op.fields)}"
            if op.place_before is not None:
                line += f" place-before={_find(op.place_before)}"
            return line
        case "set":
            return f"{menu} set {_find(op.key)} {_assign(op.path, op.fields)}"
        case "remove":
            return f"{menu} remove {_find(op.key)}"
        case "move":
            destination = f" destination={_find(op.place_before)}" if op.place_before is not None else ""
            return f"{menu} move {_find(op.key)}{destination}"
    raise ValueError(f"Unknown op action {op.action}")


def rollback_script(run: str, inverse_ops: Sequence[Op]) -> str:
    log = f"sharpwire rollback {run}"
    lines = [f":log warning {quote(log + ': start')}"]
    for n, op in enumerate(inverse_ops, start=1):
        failed = quote(f"{log}: op {n} failed: {op.describe()}")
        lines.append(f":do {{ {command(op)} }} on-error={{ :log error {failed} }}")
    for name in scheduler_names(run):
        lines.append(f":do {{ /system scheduler remove [find name={quote(name)}] }} on-error={{}}")
    lines.append(f"/system script set [find name={quote(script_name(run))}] comment={quote(FIRED)}")
    lines.append(f":log warning {quote(log + ': done')}")
    return "\n".join(lines) + "\n"

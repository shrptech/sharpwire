"""Applying a plan to a RouterOS core with an armed rollback (docs/05-apply-and-rollout.md).

RouterOS has no candidate config and no commit-confirm, so every apply runs the same way:

1. Re-read the target. A fingerprint that changed since the plan means it's stale: nothing is written.
2. Take an export, read in full every row the plan removes (a rollback restores only the managed fields, so the
   rest is kept in the run's record), and record the health baseline.
3. Upload the rollback script (app/drivers/routeros/script.py) and parse-check it, then arm two scheduler entries:
   one-shot at T+N, and `startup`. From here on, losing the session reverts the change by itself.
4. Apply the ops in plan order, each by natural key.
5. Open a new session, then check health until it matches the baseline or the deadline, well inside T+N, passes.
6. Disarm only if the change is there, the rollback is still pending and there's time left; then look once more.
   Otherwise, run the rollback now and read its marker.

All three disarm conditions come from a run by hand where slow checks overran the timer, the rollback fired, and
the run was reported as kept. The engine never resumes a run: whatever happens, it ends with the change kept, the
change rolled back, or nothing changed.
"""

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Literal, Protocol

from app.drivers.routeros import diff as routeros_diff
from app.drivers.routeros.client import RouterOSError
from app.drivers.routeros.diff import LiveState
from app.drivers.routeros.fields import FIELDS, Field, normalise
from app.drivers.routeros.plan import fingerprint
from app.drivers.routeros.render import vrrp_name
from app.drivers.routeros.resources import Resource
from app.drivers.routeros.script import FIRED, rollback_script, scheduler_names, script_name
from app.intent.models import Core, Network
from app.schemas.plan import Op

logger = logging.getLogger(__name__)

# docs/05-apply-and-rollout.md: the rollback fires at T+5 minutes unless disarmed first.
ROLLBACK_AFTER = timedelta(minutes=5)
# Health checks must be done this long before T+N, so disarming never races the rollback.
DISARM_MARGIN = timedelta(seconds=60)
# Wait past BGP's hold time (9 s on the cores) before the first health check, so a dropped session shows.
SETTLE = timedelta(seconds=15)
POLL = timedelta(seconds=5)
# How long to wait for a rollback run on demand to leave its marker.
ROLLBACK_WAIT = timedelta(seconds=30)

Status = Literal["stale", "refused", "kept", "rolled_back", "rollback_failed"]


class Device(Protocol):
    """What the engine needs from a target. RouterOSClient has it; tests use an in-memory device."""

    async def version(self) -> str: ...
    async def read(self, menus: Sequence[str]) -> LiveState: ...
    async def rows(
        self, path: str, key: dict[str, str] | None = None, fields: tuple[str, ...] = ()
    ) -> list[dict[str, str]]: ...
    async def find(self, path: str, key: dict[str, str]) -> str | None: ...
    async def add(self, path: str, fields: dict[str, str]) -> dict[str, str]: ...
    async def set(self, path: str, key: dict[str, str], fields: dict[str, str]) -> None: ...
    async def unset(self, path: str, key: dict[str, str], name: str) -> None: ...
    async def remove(self, path: str, key: dict[str, str]) -> None: ...
    async def move(self, path: str, key: dict[str, str], before: dict[str, str] | None) -> None: ...
    async def execute(self, script: str) -> str: ...
    async def export(self) -> str: ...
    async def clock(self) -> datetime: ...
    async def ping(self, address: str, count: int = 3) -> tuple[int, int]: ...


Connect = Callable[[], AbstractAsyncContextManager[Device]]


@dataclass(frozen=True)
class Health:
    """What to check on a core, from the intent: rows that must run, gateways, addresses to ping from the core."""

    interfaces: Mapping[str, tuple[str, ...]]  # menu -> interface names
    gateways: tuple[str, ...]  # VRRP interface names
    pings: tuple[str, ...]  # addresses the core pings: the other core's link addresses, the mgmt gateway
    bgp: bool = True


def core_health(network: Network, core: Core) -> Health:
    """A core's checks: its rendered interfaces running, every gateway master or backup, and pings from the core to
    the other core over both links and to the mgmt gateway."""
    f = network.fabric
    other = next((c for c in network.cores if c.name != core.name), None)
    pings: list[str] = []
    if other is not None:
        link = other.vlan_interface(f.core_link_vlan_id)
        for address in (*other.direct.addresses, *(link.addresses if link else ())):
            pings.append(str(address.ip))
    mgmt_gateway = next((g for g in f.gateways if g.vlan_id == f.mgmt_vlan_id), None)
    if mgmt_gateway is not None:
        pings.append(str(mgmt_gateway.virtual.ip))
    return Health(
        interfaces={
            "interface/ethernet": (*(p.name for p in core.lag.members), core.direct.port.name),
            "interface/bonding": (core.lag.name,),
            "interface/bridge": (core.bridge,),
            "interface/vlan": tuple(v.name for v in core.vlan_interfaces),
        },
        gateways=tuple(vrrp_name(g) for g, _ in network.gateways_on(core)),
        pings=tuple(pings),
    )


@dataclass
class Clock:
    """The controller's own time, for deadlines. Tests replace it."""

    now: Callable[[], float] = time.monotonic
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep


@dataclass
class ApplyResult:
    status: Status
    detail: str = ""
    log: list[str] = field(default_factory=list)
    export: str = ""
    removed_rows: dict[str, list[dict[str, str]]] = field(default_factory=dict)
    baseline: dict[str, str] = field(default_factory=dict)
    health: dict[str, str] = field(default_factory=dict)


class _Abort(Exception):
    """Stop applying and roll back now."""


# --- Writing one op -----------------------------------------------------------------------------------------------


async def write(device: Device, op: Op) -> None:
    """One op, by natural key. A field set to None goes back to its RouterOS default, or is unset if it has none."""
    match op.action:
        case "add":
            fields = {k: v for k, v in op.fields.items() if v is not None}
            if op.place_before is not None:
                before = await device.find(op.path, op.place_before)
                if before is None:
                    raise RouterOSError(f"/{op.path} has no row {op.place_before} to place {op.key} before.")
                fields["place-before"] = before
            await device.add(op.path, fields)
        case "set":
            values: dict[str, str] = {}
            for name, value in op.fields.items():
                spec = FIELDS.get(op.path, {}).get(name, Field())
                if value is not None:
                    values[name] = value
                elif spec.default is not None:
                    values[name] = spec.default
                elif name == "comment":
                    values[name] = ""
                else:
                    await device.unset(op.path, op.key, name)
            if values:
                await device.set(op.path, op.key, values)
        case "remove":
            await device.remove(op.path, op.key)
        case "move":
            await device.move(op.path, op.key, op.place_before)


# --- Health ----------------------------------------------------------------------------------------------------------


async def health(device: Device, spec: Health) -> dict[str, str]:
    """Each check's state as a short word: `ok` or what's wrong, `master`/`backup`, a BGP session's start."""
    found: dict[str, str] = {}
    for path, names in spec.interfaces.items():
        rows = {r.get("name"): r for r in await device.rows(path, fields=("name", "running", "disabled"))}
        for name in names:
            row = rows.get(name)
            found[f"{path} {name}"] = "missing" if row is None else ("ok" if row.get("running") == "true" else "down")
    vrrp = {r.get("name"): r for r in await device.rows("interface/vrrp", fields=("name", "master", "backup"))}
    for name in spec.gateways:
        row = vrrp.get(name, {})
        state = "master" if row.get("master") == "true" else "backup" if row.get("backup") == "true" else "down"
        found[f"vrrp {name}"] = state
    for address in spec.pings:
        _, received = await device.ping(address)
        found[f"ping {address}"] = "ok" if received else "no reply"
    if spec.bgp:
        for row in await device.rows("routing/bgp/session", fields=("remote.address", "established", "uptime")):
            up = row.get("established") == "true"
            found[f"bgp {row.get('remote.address')}"] = f"up {_seconds(row.get('uptime'))}" if up else "down"
    return found


def _seconds(duration: str | None) -> int:
    value = normalise(Field("duration"), duration or "0s") or "0us"
    try:
        return int(value.removesuffix("us")) // 1_000_000
    except ValueError:
        return 0


def regressions(baseline: Mapping[str, str], now: Mapping[str, str], elapsed: float, gone: set[str]) -> list[str]:
    """What was healthy before and isn't now. Switching master and backup is fine; a BGP session that restarted
    isn't, even if it's up again. Checks of rows the plan removes don't count."""
    out = []
    for name, before in baseline.items():
        if name in gone or before in ("down", "missing", "no reply"):
            continue
        after = now.get(name, "missing")
        if before.startswith("up ") and after.startswith("up "):
            # A session up all along has an uptime that grew with the clock; a smaller one means it restarted.
            if int(after.split()[1]) + 5 < int(before.split()[1]) + int(elapsed):
                out.append(f"{name} restarted")
        elif before in ("master", "backup"):
            if after not in ("master", "backup"):
                out.append(f"{name} is {after}")
        elif after != before:
            out.append(f"{name} is {after}")
    return out


# --- The run ---------------------------------------------------------------------------------------------------------


@dataclass
class Apply:
    """One apply of one plan to one core. `connect` opens a fresh session for the reachability proof."""

    device: Device
    connect: Connect
    run: str
    desired: Sequence[Resource]
    menus: Sequence[str]
    ops: Sequence[Op]
    inverse_ops: Sequence[Op]
    expected_fingerprint: str
    spec: Health
    clock: Clock = field(default_factory=Clock)
    rollback_after: timedelta = ROLLBACK_AFTER
    result: ApplyResult = field(default_factory=lambda: ApplyResult(status="refused"))

    def note(self, message: str) -> None:
        logger.info("apply %s: %s", self.run, message)
        self.result.log.append(message)

    async def __call__(self) -> ApplyResult:
        try:
            return await self._run()
        except Exception as exc:
            # Anything unexpected before arming changed nothing; after arming, the armed rollback still fires.
            logger.exception("apply %s failed unexpectedly", self.run)
            self.note(f"failed unexpectedly: {type(exc).__name__}")
            if not self._armed:
                self.result.status, self.result.detail = "refused", f"Nothing was changed: {exc}"
                return self.result
            try:
                await self._roll_back(f"the apply failed unexpectedly ({exc})")
            except Exception:
                logger.exception("apply %s: rolling back failed too", self.run)
                self.result.status = "rollback_failed"
                self.result.detail = (
                    f"The apply failed unexpectedly ({exc}) and so did rolling back. The armed rollback fires at "
                    f"{self._at:%H:%M:%S} device time and at boot unless it already ran: check the device now."
                )
            return self.result

    _armed: bool = False
    _at: datetime = datetime.min

    async def _run(self) -> ApplyResult:
        r = self.result
        live = await self.device.read(self.menus)
        if fingerprint(live, self.menus) != self.expected_fingerprint:
            r.status, r.detail = "stale", "The device changed since the plan was made. Approve the new plan."
            self.note("stale: the live state changed since the plan")
            return r
        r.export = await self.device.export()
        removed = [op for op in self.ops if op.action == "remove"]
        for op in removed:
            r.removed_rows.setdefault(op.path, []).extend(await self.device.rows(op.path, op.key))
        r.baseline = await health(self.device, self.spec)
        self.note(f"baseline: {sum(v != 'down' for v in r.baseline.values())} of {len(r.baseline)} checks healthy")

        if not await self._arm():
            return r
        started = self.clock.now()
        deadline = started + (self.rollback_after - DISARM_MARGIN).total_seconds()

        try:
            for n, op in enumerate(self.ops, start=1):
                try:
                    await write(self.device, op)
                except RouterOSError as exc:
                    raise _Abort(f"op {n} ({op.describe()}) failed: {exc.detail}") from exc
            self.note(f"applied {len(self.ops)} ops")
            await self._check_health(started, deadline, {self._check_name(op) for op in removed})
            await self._disarm(deadline)
        except _Abort as exc:
            await self._roll_back(str(exc))
        return r

    @staticmethod
    def _check_name(op: Op) -> str:
        return f"{op.path} {op.key.get('name', '')}"

    async def _arm(self) -> bool:
        """Upload, parse-check and arm the rollback. False, with nothing changed, if any of it fails."""
        r = self.result
        name = script_name(self.run)
        source = rollback_script(self.run, self.inverse_ops)
        await self.device.add("system/script", {"name": name, "source": source})
        parsed = await self.device.execute(f':put [:parse [/system script get [find name="{name}"] source]]')
        if not parsed.startswith("(evl"):
            await self.device.remove("system/script", {"name": name})
            r.detail = f"Nothing was changed: the rollback script doesn't parse ({parsed.strip()[:200]})."
            self.note("refused: the rollback script doesn't parse")
            return False
        self._at = (await self.device.clock()) + self.rollback_after
        at, boot = scheduler_names(self.run)
        event = f"/system script run {name}"
        await self.device.add(
            "system/scheduler",
            {
                "name": at,
                "start-date": f"{self._at:%Y-%m-%d}",
                "start-time": f"{self._at:%H:%M:%S}",
                "interval": "0s",
                "on-event": event,
            },
        )
        self._armed = True
        await self.device.add("system/scheduler", {"name": boot, "start-time": "startup", "on-event": event})
        if not await self._pending():
            await self._clean_up()
            r.detail = "Nothing was changed: the rollback couldn't be armed."
            self.note("refused: the rollback isn't armed")
            return False
        self.note(f"armed: the rollback fires at {self._at:%H:%M:%S} device time")
        return True

    async def _pending(self) -> bool:
        """Both scheduler entries are there, and the script hasn't fired."""
        for name in scheduler_names(self.run):
            if await self.device.find("system/scheduler", {"name": name}) is None:
                return False
        return not await self._fired()

    async def _fired(self) -> bool:
        rows = await self.device.rows("system/script", {"name": script_name(self.run)}, ("name", "comment"))
        return any(row.get("comment") == FIRED for row in rows)

    async def _check_health(self, started: float, deadline: float, gone: set[str]) -> None:
        r = self.result
        async with self.connect() as fresh:
            await fresh.version()
        self.note("a new session works")
        await self.clock.sleep(SETTLE.total_seconds())
        while True:
            r.health = await health(self.device, self.spec)
            bad = regressions(r.baseline, r.health, self.clock.now() - started, gone)
            if not bad:
                self.note("healthy")
                return
            if self.clock.now() + POLL.total_seconds() > deadline:
                raise _Abort(f"not healthy before the deadline: {', '.join(bad)}")
            await self.clock.sleep(POLL.total_seconds())

    async def _converged(self) -> list[Op]:
        live = await self.device.read(self.menus)
        return list(routeros_diff.diff(self.desired, live, self.menus).ops)

    async def _disarm(self, deadline: float) -> None:
        r = self.result
        missing = await self._converged()
        if missing:
            raise _Abort(f"the change isn't all there: {missing[0].describe()}")
        if not await self._pending():
            raise _Abort("the rollback isn't pending any more")
        if self.clock.now() > deadline:
            raise _Abort("no time left before the rollback fires")
        for name in scheduler_names(self.run):
            await self.device.remove("system/scheduler", {"name": name})
        self.note("disarmed")
        # One more look: a rollback that fired in between leaves the marker and undoes the change.
        if await self._fired() or await self._converged():
            r.status = "rolled_back"
            r.detail = "The rollback fired just before it was disarmed. The device is as it was before the plan."
            self.note("the rollback had fired")
            return
        await self.device.remove("system/script", {"name": script_name(self.run)})
        r.status, r.detail = "kept", f"Applied {len(self.ops)} changes and kept them."
        self.note("kept")

    async def _roll_back(self, why: str) -> None:
        r = self.result
        self.note(f"rolling back: {why}")
        if not await self._fired():
            await self.device.execute(f"/system script run {script_name(self.run)}")
        waited = 0.0
        while not await self._fired() and waited < ROLLBACK_WAIT.total_seconds():
            await self.clock.sleep(1)
            waited += 1
        if await self._fired():
            r.status = "rolled_back"
            r.detail = f"Rolled back: {why}."
            self.note("rolled back")
        else:
            r.status = "rollback_failed"
            r.detail = (
                f"Rolling back failed: {why}, and the rollback left no marker. The armed entries still fire at "
                f"{self._at:%H:%M:%S} device time and at boot: check the device now."
            )
            self.note("the rollback left no marker")

    async def _clean_up(self) -> None:
        for name in scheduler_names(self.run):
            if await self.device.find("system/scheduler", {"name": name}) is not None:
                await self.device.remove("system/scheduler", {"name": name})
        if await self.device.find("system/script", {"name": script_name(self.run)}) is not None:
            await self.device.remove("system/script", {"name": script_name(self.run)})

"""Applying a plan to a RouterOS core with an armed rollback (docs/05-apply-and-rollout.md).

RouterOS has no candidate config and no commit-confirm, so every apply runs the same way:

1. Re-read the target. A fingerprint that changed since the plan means it's stale: nothing is written.
2. Take an export, read in full every row the plan removes (a rollback restores only the managed fields, so the
   rest is kept in the run's record, without passwords and keys), and record the health baseline.
3. Upload the rollback script (app/drivers/routeros/script.py) and parse-check it, then arm two scheduler entries:
   one-shot at T+N, and `startup`. From here on, losing the session reverts the change by itself.
4. Apply the ops in plan order, each by natural key. Before each op, check there's time left and the rollback is
   still pending: an op written after the rollback fired would have nothing armed behind it.
5. Open a new session, then check health until it matches the baseline or the deadline, well inside T+N, passes.
6. Disarm only if the change is there, the rollback is still pending and there's time left; then look once more.
   Otherwise, run the rollback now and read its marker. Once disarmed, nothing rolls back any more: a look that
   fails is tried again, and then reported as unconfirmed.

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
from app.drivers.routeros.fields import Field, is_true, normalise, redacted, reset_value
from app.drivers.routeros.plan import fingerprint
from app.drivers.routeros.render import vrrp_name
from app.drivers.routeros.resources import Resource
from app.drivers.routeros.script import FIRED, PREFIX, rollback_script, scheduler_names, script_name
from app.intent.models import Core, Network
from app.schemas.plan import Op

logger = logging.getLogger(__name__)

# docs/05-apply-and-rollout.md: the rollback fires at T+5 minutes unless disarmed first.
ROLLBACK_AFTER = timedelta(minutes=5)
# Health checks must be done this long before T+N, so disarming never races the rollback.
DISARM_MARGIN = timedelta(seconds=60)
# Wait past BGP's hold time before the first health check, so a session the change broke has dropped by then.
# 15 s assumes the cores' hold time of 9 s, which is set by hand (docs/05-apply-and-rollout.md#health-checks).
SETTLE = timedelta(seconds=15)
POLL = timedelta(seconds=5)
# How far the scheduler's next-run may be from T+N, read back after arming.
TIMER_TOLERANCE = timedelta(seconds=30)
# How long to wait for a rollback run on demand to leave its marker.
ROLLBACK_WAIT = timedelta(seconds=30)
# How many times to read the device after disarming, before saying the change couldn't be confirmed.
LOOKS_AFTER_DISARM = 3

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


async def armed_rollbacks(device: Device) -> list[str]:
    """Rollback scheduler entries any run left on the device. One left armed still fires, at its time or at boot."""
    rows = await device.rows("system/scheduler", None, ("name",))
    return sorted(r.get("name", "") for r in rows if r.get("name", "").startswith(PREFIX))


@dataclass(frozen=True)
class Health:
    """What to check on a core, from the intent: rows that must run, gateways, addresses to ping from the core."""

    interfaces: Mapping[str, tuple[str, ...]]  # menu -> interface names
    gateways: tuple[str, ...]  # VRRP interface names
    pings: tuple[str, ...]  # addresses the core pings: the other core's link addresses, the mgmt gateways
    bgp: bool = True


def core_health(network: Network, core: Core) -> Health:
    """A core's checks: its rendered interfaces running, every gateway master or backup, and pings from the core to
    the other core over both links and to every gateway on the mgmt VLAN (one per family)."""
    f = network.fabric
    other = next((c for c in network.cores if c.name != core.name), None)
    pings: list[str] = []
    if other is not None:
        link = other.vlan_interface(f.core_link_vlan_id)
        for address in (*other.direct.addresses, *(link.addresses if link else ())):
            pings.append(str(address.ip))
    pings += [str(g.virtual.ip) for g in f.gateways if g.vlan_id == f.mgmt_vlan_id]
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
    # Seconds from arming to the last health reading: what `regressions` allowed a BGP uptime to have grown by.
    health_seconds: int | None = None


class _Abort(Exception):
    """Stop applying and roll back now."""


class _NothingLeft(Exception):
    """Arming failed part-way, and everything written so far was taken away again."""


# --- Writing one op -----------------------------------------------------------------------------------------------


async def write(device: Device, op: Op) -> None:
    """One op, by natural key. A field set to None goes back to its RouterOS default (fields.reset_value), or is
    unset if it has none."""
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
                written = value if value is not None else reset_value(op.path, name)
                if written is None:
                    await device.unset(op.path, op.key, name)
                else:
                    values[name] = written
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
        rows = {r.get("name"): r for r in await device.rows(path, fields=("name", "running"))}
        for name in names:
            row = rows.get(name)
            found[f"{path} {name}"] = "missing" if row is None else ("ok" if is_true(row.get("running")) else "down")
    vrrp = {r.get("name"): r for r in await device.rows("interface/vrrp", fields=("name", "master", "backup"))}
    for name in spec.gateways:
        row = vrrp.get(name, {})
        state = "master" if is_true(row.get("master")) else "backup" if is_true(row.get("backup")) else "down"
        found[f"vrrp {name}"] = state
    for address in spec.pings:
        _, received = await device.ping(address)
        found[f"ping {address}"] = "ok" if received else "no reply"
    if spec.bgp:
        for row in await device.rows("routing/bgp/session", fields=("remote.address", "established", "uptime")):
            up = is_true(row.get("established"))
            uptime = _seconds(row.get("uptime"))
            found[f"bgp {row.get('remote.address')}"] = ("up" if uptime is None else f"up {uptime}") if up else "down"
    return found


def _seconds(duration: str | None) -> int | None:
    """A RouterOS duration in seconds, or None when it isn't one RouterOS writes that way (then it's unknown)."""
    if not duration:
        return None
    value = normalise(Field("duration"), duration)
    try:
        return int((value or "").removesuffix("us")) // 1_000_000
    except ValueError:
        return None


def regressions(baseline: Mapping[str, str], now: Mapping[str, str], elapsed: float) -> list[str]:
    """What was healthy before and isn't now. Switching master and backup is fine; a BGP session that restarted
    isn't, even if it's up again. A row the plan removes is never among the checks: they come from the render the
    plan leads to (core_health), in the baseline too."""
    out = []
    for name, before in baseline.items():
        if before in ("down", "missing", "no reply"):
            continue
        after = now.get(name, "missing")
        if before.startswith("up") and after.startswith("up"):
            # A session up all along has an uptime that grew with the clock; a smaller one means it restarted. An
            # uptime that couldn't be read only says it's up.
            measured = before.startswith("up ") and after.startswith("up ")
            if measured and int(after.split()[1]) + 5 < int(before.split()[1]) + int(elapsed):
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
        except _NothingLeft as exc:
            self.result.status = "refused"
            self.result.detail = (
                f"Nothing was changed: arming the rollback failed ({exc}), and what was written is gone."
            )
            self.note("refused: arming failed, cleaned up")
            return self.result
        except Exception as exc:
            # Anything unexpected before arming changed nothing; after arming, the armed rollback still fires.
            logger.exception("apply %s failed unexpectedly", self.run)
            self.note(f"failed unexpectedly: {type(exc).__name__}")
            if not self._touched:
                self.result.status, self.result.detail = "refused", f"Nothing was changed: {exc}"
                return self.result
            if self.result.status == "kept":
                # Kept, and only tidying up failed: the change stays and nothing is armed.
                return self.result
            if self._disarmed:
                self._unconfirmed(str(exc))
                return self.result
            try:
                await self._roll_back(f"the apply failed unexpectedly ({exc})")
            except Exception:
                logger.warning("apply %s: the device can't be reached to roll back", self.run, exc_info=True)
                await self._await_device_rollback(f"the apply failed unexpectedly ({exc})")
            return self.result

    # Something was written to the device (the script, a scheduler entry, an op), so "nothing changed" is off.
    _touched: bool = False
    # Both scheduler entries were removed after a good apply: from here on nothing may roll back.
    _disarmed: bool = False
    # When the one-shot fires, on the device's clock. datetime.min until the timer is armed.
    _at: datetime = datetime.min
    # The controller's time when the device clock was read for T+N: every deadline counts from here.
    _started: float = 0.0

    async def _run(self) -> ApplyResult:
        r = self.result
        live = await self.device.read(self.menus)
        if fingerprint(live, self.menus) != self.expected_fingerprint:
            r.status, r.detail = "stale", "The device changed since the plan was made. Approve the new plan."
            self.note("stale: the live state changed since the plan")
            return r
        leftovers = await armed_rollbacks(self.device)
        if leftovers:
            r.detail = (
                "Nothing was changed: the device still has rollback entries from an earlier run "
                f"({', '.join(leftovers)}). Find out what they would undo, remove them by hand, then apply again."
            )
            self.note(f"refused: leftover rollback entries {leftovers}")
            return r
        r.export = await self.device.export()
        if not r.export.lstrip().startswith("#"):
            r.detail = (
                "Nothing was changed: the device's export didn't come back, so there'd be nothing to restore from."
            )
            self.note("refused: no export")
            return r
        for op in self.ops:
            if op.action == "remove":
                rows = await self.device.rows(op.path, op.key)
                r.removed_rows.setdefault(op.path, []).extend(redacted(row) for row in rows)
        r.baseline = await health(self.device, self.spec)
        healthy = sum(v not in ("down", "missing", "no reply") for v in r.baseline.values())
        self.note(f"baseline: {healthy} of {len(r.baseline)} checks healthy")

        if not await self._arm():
            return r
        deadline = self._started + (self.rollback_after - DISARM_MARGIN).total_seconds()

        try:
            for n, op in enumerate(self.ops, start=1):
                # Slow writes must not run into the timer: an op written after the rollback fired has nothing armed.
                written = f"with {n - 1} of {len(self.ops)} ops written"
                if self.clock.now() > deadline:
                    raise _Abort(f"no time left before the rollback fires, {written}")
                if not await self._pending():
                    raise _Abort(f"the rollback isn't pending any more, {written}")
                try:
                    await write(self.device, op)
                except RouterOSError as exc:
                    raise _Abort(f"op {n} ({op.describe()}) failed: {exc.detail}") from exc
            self.note(f"applied {len(self.ops)} ops")
            await self._check_health(self._started, deadline)
            await self._disarm(deadline)
        except _Abort as exc:
            await self._roll_back(str(exc))
        return r

    async def _arm(self) -> bool:
        """Upload, parse-check and arm the rollback, and check when it fires. False, with nothing left behind, if any of
        it fails; an error part-way cleans up first, and if cleaning up fails too the error goes on to roll back."""
        r = self.result
        name = script_name(self.run)
        self._touched = True
        try:
            await self.device.add(
                "system/script", {"name": name, "source": rollback_script(self.run, self.inverse_ops)}
            )
            parsed = await self.device.execute(f':put [:parse [/system script get [find name="{name}"] source]]')
            if not parsed.startswith("(evl"):
                await self._clean_up()
                r.detail = f"Nothing was changed: the rollback script doesn't parse ({parsed.strip()[:200]})."
                self.note("refused: the rollback script doesn't parse")
                return False
            self._started = self.clock.now()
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
            await self.device.add("system/scheduler", {"name": boot, "start-time": "startup", "on-event": event})
            problem = None
            if not await self._pending():
                problem = "the rollback couldn't be armed"
            elif not await self._fires_on_time():
                problem = "the device wouldn't fire the rollback at T+N (check its clock and time zone)"
        except RouterOSError as exc:
            # A write that timed out may have happened: take everything away before saying nothing changed. If taking
            # it away fails too, that error goes on to the rollback.
            await self._clean_up()
            raise _NothingLeft(exc.detail) from exc
        if problem is not None:
            await self._clean_up()
            r.detail = f"Nothing was changed: {problem}."
            self.note(f"refused: {problem}")
            return False
        self.note(f"armed: the rollback fires at {self._at:%H:%M:%S} device time")
        return True

    async def _fires_on_time(self) -> bool:
        """The one-shot's next-run, read back, is T+N on the device's clock. A DST change or a clock step in between
        would otherwise move the rollback silently."""
        rows = await self.device.rows("system/scheduler", {"name": scheduler_names(self.run)[0]}, ("name", "next-run"))
        try:
            next_run = datetime.strptime(rows[0]["next-run"], "%Y-%m-%d %H:%M:%S")
        except IndexError, KeyError, ValueError:
            return False
        return abs((next_run - self._at).total_seconds()) <= TIMER_TOLERANCE.total_seconds()

    async def _pending(self) -> bool:
        """Both scheduler entries are there, and the script hasn't fired."""
        for name in scheduler_names(self.run):
            if await self.device.find("system/scheduler", {"name": name}) is None:
                return False
        return not await self._fired()

    async def _fired(self) -> bool:
        rows = await self.device.rows("system/script", {"name": script_name(self.run)}, ("name", "comment"))
        return any(row.get("comment") == FIRED for row in rows)

    async def _check_health(self, started: float, deadline: float) -> None:
        r = self.result
        async with self.connect() as fresh:
            await fresh.version()
        self.note("a new session works")
        await self.clock.sleep(SETTLE.total_seconds())
        while True:
            r.health = await health(self.device, self.spec)
            r.health_seconds = int(self.clock.now() - started)
            bad = regressions(r.baseline, r.health, r.health_seconds)
            if not bad:
                self.note("healthy")
                return
            if self.clock.now() + POLL.total_seconds() > deadline:
                raise _Abort(f"not healthy before the deadline: {', '.join(bad)}")
            await self.clock.sleep(POLL.total_seconds())

    async def _converged(self) -> list[Op]:
        live = await self.device.read(self.menus)
        return list(routeros_diff.diff(self.desired, live, self.menus).ops)

    async def _as_before(self) -> bool:
        """The device is as it was before the plan: the same fingerprint the plan was made from."""
        return fingerprint(await self.device.read(self.menus), self.menus) == self.expected_fingerprint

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
        self._disarmed = True
        self.note("disarmed")
        # One more look: a rollback that fired in between leaves the marker and undoes the change.
        try:
            fired, missing = await self._look_after_disarm()
        except RouterOSError as exc:
            self._unconfirmed(exc.detail)
            return
        if fired:
            await self._settle_rollback("the rollback fired just before it was disarmed")
            return
        if missing:
            r.status = "rollback_failed"
            r.detail = (
                f"After disarming, the change isn't all there ({missing[0].describe()}) and no rollback ran. "
                "Nothing is armed. Check the device: the next reconcile plans whatever differs."
            )
            self.note("the change went missing after disarming")
            return
        r.status, r.detail = "kept", f"Applied {len(self.ops)} changes and kept them."
        self.note("kept")
        await self._remove_spent_script()

    async def _look_after_disarm(self) -> tuple[bool, list[Op]]:
        """Whether the rollback fired, and what of the change is missing. Nothing is armed any more, so a read that
        fails is tried again: rolling back a healthy change over one lost answer would be worse."""
        for attempt in range(1, LOOKS_AFTER_DISARM + 1):
            try:
                return await self._fired(), await self._converged()
            except RouterOSError:
                if attempt == LOOKS_AFTER_DISARM:
                    raise
                logger.warning("apply %s: reading the device after disarming failed", self.run, exc_info=True)
                await self.clock.sleep(POLL.total_seconds())
        raise AssertionError("unreachable")

    def _unconfirmed(self, why: str) -> None:
        r = self.result
        r.status = "rollback_failed"
        r.detail = (
            "The changes were applied and the rollback disarmed, but the device couldn't be read afterwards to "
            f"confirm it ({why}). Nothing is armed and nothing was rolled back. Check the device: the next reconcile "
            "plans whatever differs."
        )
        self.note("disarmed, but the device couldn't be read to confirm the change")

    async def _remove_spent_script(self) -> None:
        """Tidying up can fail without undoing anything: the script is inert once its entries are gone."""
        try:
            await self.device.remove("system/script", {"name": script_name(self.run)})
        except Exception:
            logger.warning("apply %s: removing the spent rollback script failed", self.run, exc_info=True)
            self.note("the spent rollback script is still on the device")

    def _timer(self) -> str:
        if self._at == datetime.min:
            return "No rollback timer was armed yet"
        return f"The armed entries still fire at {self._at:%H:%M:%S} device time and at boot"

    async def _roll_back(self, why: str) -> None:
        self.note(f"rolling back: {why}")
        if not await self._fired():
            await self.device.execute(f"/system script run {script_name(self.run)}")
        waited = 0.0
        while not await self._fired() and waited < ROLLBACK_WAIT.total_seconds():
            await self.clock.sleep(1)
            waited += 1
        if await self._fired():
            await self._settle_rollback(why)
        else:
            r = self.result
            r.status = "rollback_failed"
            r.detail = (
                f"Rolling back failed: {why}, and the rollback left no marker. {self._timer()}: check the device now."
            )
            self.note("the rollback left no marker")

    async def _settle_rollback(self, why: str) -> None:
        """The rollback ran: say rolled back only if the device is as it was and nothing is left armed."""
        r = self.result
        armed = [n for n in scheduler_names(self.run) if await self.device.find("system/scheduler", {"name": n})]
        if await self._as_before() and not armed:
            r.status, r.detail = "rolled_back", f"Rolled back: {why}. The device is as it was before the plan."
            self.note("rolled back")
            await self._remove_spent_script()
            return
        left = f" Still armed: {', '.join(armed)}." if armed else ""
        r.status = "rollback_failed"
        r.detail = (
            f"Rolled back only in part: {why}. The rollback ran, but the device isn't as it was before the plan "
            f"(the run's export and removed rows show what it was).{left} Check the device now."
        )
        self.note("rolled back only in part")

    async def _await_device_rollback(self, why: str) -> None:
        """The device can't be reached, as when a change cut sharpwire's own session: wait for its own timer, then
        look again before deciding."""
        r = self.result
        timed = self._at != datetime.min
        if timed:
            wait = self._started + (self.rollback_after + DISARM_MARGIN).total_seconds() - self.clock.now()
            self.note(f"can't reach the device: waiting {max(int(wait), 0)} s for its own rollback at T+N")
            if wait > 0:
                await self.clock.sleep(wait)
        else:
            self.note("can't reach the device, and no rollback timer was armed yet")
        reached = False
        try:
            async with self.connect() as fresh:
                self.device = fresh
                if await self._fired():
                    await self._settle_rollback(f"{why}; the device rolled itself back at T+N")
                    return
                reached = True
        except Exception:
            logger.warning("apply %s: the device is still unreachable", self.run, exc_info=True)
        r.status = "rollback_failed"
        start = f"{why[0].upper()}{why[1:]}, and the device couldn't be reached to roll back"
        if not timed:
            r.detail = (
                f"{start}. No rollback timer was armed yet, so at most the rollback script was written. Reach it "
                "another way and check it now."
            )
            self.note("unreachable, with no timer armed")
        elif reached:
            r.detail = (
                f"{start}. It answers again after T+N ({self._at:%H:%M:%S} device time), but its own rollback hasn't "
                "fired: the change may be in place with the rollback still armed. Check it now."
            )
            self.note("reachable after T+N, but the rollback hasn't fired")
        else:
            r.detail = (
                f"{start}, or to check its own rollback after T+N ({self._at:%H:%M:%S} device time). Reach it another "
                "way and check it now."
            )
            self.note("unreachable after T+N")

    async def _clean_up(self) -> None:
        for name in scheduler_names(self.run):
            if await self.device.find("system/scheduler", {"name": name}) is not None:
                await self.device.remove("system/scheduler", {"name": name})
        if await self.device.find("system/script", {"name": script_name(self.run)}) is not None:
            await self.device.remove("system/script", {"name": script_name(self.run)})

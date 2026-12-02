"""An in-memory RouterOS for the apply engine's tests: rows by natural key, a clock, the armed rollback.

It keeps rows like device_view does, plus the runtime fields health reads (`running`, VRRP state, BGP sessions) and
the scheduler and script menus. Running the rollback script applies the plan's inverse ops (the fake doesn't parse
RouterOS script; the real script is tested on the CHR lab), removes both entries and sets the marker, the same
three things the real one does. The armed one-shot also fires on its own once the clock passes it.
"""

import copy
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from itertools import count
from typing import Any

from app.drivers.routeros import diff as routeros_diff
from app.drivers.routeros.apply import Clock
from app.drivers.routeros.client import RouterOSError
from app.drivers.routeros.diff import LiveState
from app.drivers.routeros.script import FIRED, scheduler_names, script_name
from app.schemas.plan import Op

START = datetime(2026, 12, 2, 12, 0, 0)


class FakeClock(Clock):
    def __init__(self, device: FakeDevice | None = None) -> None:
        self.t = 0.0
        self.device = device
        super().__init__(now=lambda: self.t, sleep=self._sleep)

    async def _sleep(self, seconds: float) -> None:
        self.t += seconds
        if self.device is not None:
            self.device.tick()


class FakeDevice:
    def __init__(self, live: LiveState, inverse_ops: Sequence[Op] = (), menus: Sequence[str] = ()) -> None:
        self.state: dict[str, list[dict[str, str]]] = copy.deepcopy(dict(live))  # type: ignore[arg-type]
        for path in ("interface/ethernet", "interface/bonding", "interface/bridge", "interface/vlan"):
            for r in self.state.get(path, []):
                r.setdefault("running", "true")
        for r in self.state.get("interface/vrrp", []):
            r.setdefault("master", "true")
        self.state.setdefault("system/script", [])
        self.state.setdefault("system/scheduler", [])
        self.state.setdefault(
            "routing/bgp/session",
            [{".id": "*B1", "remote.address": "2001:db8:10::1", "established": "true", "started": "-3600"}],
        )
        self.inverse_ops = list(inverse_ops)
        self.menus = list(menus)
        self.timer = FakeClock(self)
        self.ids = count(1000)
        self.pings: dict[str, int] = {}
        self.parse_fails = False
        self.fail_on: set[str] = set()  # op descriptions that fail
        self.fire_on_disarm = False
        self.writes: list[str] = []
        self.ran_rollback = 0

    # --- What the engine calls ---

    async def version(self) -> str:
        return "7.25.1"

    async def read(self, menus: Sequence[str]) -> LiveState:
        return {p: copy.deepcopy(self.state.get(p, [])) for p in menus}

    async def rows(
        self, path: str, key: dict[str, str] | None = None, fields: tuple[str, ...] = ()
    ) -> list[dict[str, str]]:
        found = [
            copy.deepcopy(r) for r in self.state.get(path, []) if all(r.get(k) == v for k, v in (key or {}).items())
        ]
        if path == "routing/bgp/session":
            # Uptime grows with the clock, from when the session last started.
            for r in found:
                r["uptime"] = f"{int(self.timer.t - float(r.pop('started', -3600)))}s"
        return found

    async def find(self, path: str, key: dict[str, str]) -> str | None:
        found = await self.rows(path, key)
        return found[0][".id"] if found else None

    def _row(self, path: str, key: dict[str, str]) -> dict[str, str]:
        for r in self.state.get(path, []):
            if all(r.get(k) == v for k, v in key.items()):
                return r
        raise RouterOSError(f"no /{path} row with {key}")

    def _check(self, what: str) -> None:
        self.writes.append(what)
        if any(f in what for f in self.fail_on):
            raise RouterOSError(f"failure: {what}")

    async def add(self, path: str, fields: dict[str, str]) -> dict[str, str]:
        self._check(f"add {path} {fields}")
        row = {".id": f"*{next(self.ids):X}", **{k: v for k, v in fields.items() if k != "place-before"}}
        if path == "system/scheduler" and "start-date" in fields:
            # RouterOS shows when a one-shot fires; a test can shift it, as a clock step would.
            row["next-run"] = f"{fields['start-date']} {fields['start-time']}"
        if path.startswith("interface/"):
            row.setdefault("running", "true")
        self.state.setdefault(path, []).append(row)
        return row

    async def set(self, path: str, key: dict[str, str], fields: dict[str, str]) -> None:
        self._check(f"set {path} {key} {fields}")
        self._row(path, key).update(fields)

    async def unset(self, path: str, key: dict[str, str], name: str) -> None:
        self._check(f"unset {path} {key} {name}")
        self._row(path, key).pop(name, None)

    async def remove(self, path: str, key: dict[str, str]) -> None:
        if path == "system/scheduler" and self.fire_on_disarm:
            self.fire_on_disarm = False
            self.fire()
        self._check(f"remove {path} {key}")
        row = self._row(path, key)
        self.state[path].remove(row)

    async def move(self, path: str, key: dict[str, str], before: dict[str, str] | None) -> None:
        self._check(f"move {path} {key}")

    async def execute(self, script: str) -> str:
        if script.startswith(":put [:parse"):
            return "syntax error (line 1 column 5)" if self.parse_fails else "(evl /log/info)"
        if script.startswith("/system script run "):
            name = script.removeprefix("/system script run ")
            if any(r["name"] == name for r in self.state["system/script"]):
                self.fire()
            return ""
        return ""

    async def export(self) -> str:
        return "# an export\n"

    async def clock(self) -> datetime:
        return START + timedelta(seconds=self.timer.t)

    async def ping(self, address: str, count: int = 3) -> tuple[int, int]:
        return count, self.pings.get(address, count)

    @asynccontextmanager
    async def connect(self) -> AsyncIterator[FakeDevice]:
        yield self

    # --- The rollback ---

    def run_name(self) -> str | None:
        return next((r["name"] for r in self.state["system/script"] if r["name"].startswith("sharpwire-rb-")), None)

    def fire(self) -> None:
        name = self.run_name()
        if name is None:
            return
        self.ran_rollback += 1
        run = name.removeprefix("sharpwire-rb-")
        # Each op on its own, as the real script's :do { } on-error={ } does: a failed op doesn't stop the rest.
        for op in self.inverse_ops:
            try:
                restored = routeros_diff.simulate(self.state, [op], self.menus)
            except Exception:
                continue
            for path in self.menus:
                self.state[path] = [dict(r) for r in restored.get(path, [])]
        names = set(scheduler_names(run))
        self.state["system/scheduler"] = [r for r in self.state["system/scheduler"] if r["name"] not in names]
        for r in self.state["system/script"]:
            if r["name"] == script_name(run):
                r["comment"] = FIRED

    def tick(self) -> None:
        """The one-shot fires once its time has passed."""
        now = START + timedelta(seconds=self.timer.t)
        for r in self.state["system/scheduler"]:
            if (
                r.get("start-date")
                and datetime.strptime(f"{r['start-date']} {r['start-time']}", "%Y-%m-%d %H:%M:%S") <= now
            ):
                self.fire()
                return

    def plain(self, menus: Sequence[str]) -> dict[str, Any]:
        """The managed menus without the fake's runtime fields, for comparing with what was rendered."""
        return {
            p: [{k: v for k, v in r.items() if k not in ("running", "master", "backup")} for r in self.state.get(p, [])]
            for p in menus
        }

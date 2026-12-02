"""A RouterOS device over REST (RouterOS 7.25, HTTPS to a core's loopback or a leaf's mgmt address).

`read` reads only the menus a role renders into, and of each row only the managed fields (`.proplist`), plus `.id`,
`.nextid` and `dynamic`, which the diff needs for order and to skip dynamic rows. The write calls below it are used
only by the apply engine (app/drivers/routeros/apply.py), with a rollback armed: rows are named by natural key and
their `.id` looked up on every call, never kept.

The device's certificate is checked against the CA the bootstrap issued it from, hostname included: a core is
reached by its loopback and a leaf by its mgmt address, which the certificate must name. The production cores'
certificates don't yet (docs/08-testing-build-plan-risks.md, open questions).

Behaviour this relies on, checked on a CHR running 7.25.1 (tests/fixtures/routeros/):
- `.proplist` limits a GET to the listed fields; unknown names are ignored, and `.id` always comes back;
- errors come back as `{"detail": ..., "error": <status>, "message": ...}`, and a menu the device doesn't have as
  400 "no such command prefix" (7.25 has no `/interface/bridge/mlag`).
"""

import logging
import ssl
from collections.abc import Iterable
from datetime import datetime
from ipaddress import IPv4Address, IPv6Address
from typing import Any, Self

import httpx

from app.drivers.routeros.diff import LiveState
from app.drivers.routeros.fields import FIELDS, OBSERVED, is_true

logger = logging.getLogger(__name__)

# The RouterOS release line sharpwire is tested against (docs/04-drivers.md). Anything else is refused.
SUPPORTED_VERSION = "7.25"
TIMEOUT_SECONDS = 30
_ALWAYS = (".id", ".nextid", "dynamic")


class RouterOSError(Exception):
    """A failure reading the device. `detail` is safe to show: it never holds credentials."""

    def __init__(self, detail: str) -> None:
        super().__init__(detail)
        self.detail = detail


class UnsupportedVersion(RouterOSError):
    pass


class RouterOSTimeout(RouterOSError):
    """No answer in time. For a write that means unknown, never failed: read the state before deciding."""


def base_url(address: IPv4Address | IPv6Address, port: int = 443) -> str:
    host = f"[{address}]" if isinstance(address, IPv6Address) else str(address)
    return f"https://{host}:{port}/rest"


def tls_context(ca_file: str) -> ssl.SSLContext:
    """A context trusting only the CA in `ca_file`. An empty path is refused: `create_default_context` would fall
    back to the system's CAs, and any public CA could then vouch for a device."""
    if not ca_file:
        raise FileNotFoundError("No RouterOS CA file is set.")
    return ssl.create_default_context(cafile=ca_file)


def version_supported(version: str) -> bool:
    """`7.25.1` or `7.25.1 (stable)` is on the 7.25 line; `7.250` and `7.2` aren't."""
    number = version.split()[0] if version else ""
    return number == SUPPORTED_VERSION or number.startswith(f"{SUPPORTED_VERSION}.")


def _is_row(value: Any) -> bool:
    return isinstance(value, dict) and all(isinstance(k, str) and isinstance(v, str) for k, v in value.items())


class RouterOSClient:
    """`verify` must be an SSL context trusting the bootstrap CA: there's no way to turn checks off. Proxy
    environment variables are ignored, so mgmt traffic always goes straight to the device.
    """

    def __init__(
        self,
        url: str,
        username: str,
        password: str,
        verify: ssl.SSLContext,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        if not isinstance(verify, ssl.SSLContext):
            raise TypeError("verify must be an ssl.SSLContext (see tls_context)")
        self.url = url
        self._http = httpx.AsyncClient(
            base_url=url,
            auth=(username, password),
            verify=verify,
            timeout=TIMEOUT_SECONDS,
            transport=transport,
            trust_env=False,
            follow_redirects=False,
        )

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self._http.aclose()

    async def _get(self, path: str, params: dict[str, str] | None = None) -> Any:
        return await self._call("GET", path, params=params)

    async def _call(self, method: str, path: str, *, params: dict[str, str] | None = None, body: Any = None) -> Any:
        verb = "read" if method == "GET" else "write"
        try:
            response = await self._http.request(method, f"/{path}", params=params, json=body)
        except httpx.TimeoutException as exc:
            logger.warning("RouterOS %s %s/%s timed out", method, self.url, path, exc_info=True)
            # A write that times out may still have been stored: the caller reads the state before anything else.
            raise RouterOSTimeout(
                f"{self.url} didn't answer /{path} in time. A write may still have happened."
            ) from exc
        except httpx.HTTPError as exc:
            logger.warning("RouterOS %s %s/%s failed", method, self.url, path, exc_info=True)
            raise RouterOSError(f"{self.url} didn't answer ({type(exc).__name__}). Check it's reachable.") from exc
        if response.status_code == 401:
            raise RouterOSError(f"{self.url} refused sharpwire's login. Check the service account.")
        if response.status_code == 204:
            return None
        try:
            data = response.json()
        except ValueError:
            data = None
        if response.status_code >= 400:
            detail = data.get("detail") if isinstance(data, dict) else None
            raise RouterOSError(f"{self.url} failed to {verb} /{path}: {detail or f'HTTP {response.status_code}'}")
        if response.status_code not in (200, 201) or data is None:
            raise RouterOSError(f"{self.url} answered /{path} with something other than RouterOS JSON.")
        return data

    # --- Writes, for the apply engine ------------------------------------------------------------------------------

    async def rows(
        self, path: str, key: dict[str, str] | None = None, fields: tuple[str, ...] = ()
    ) -> list[dict[str, str]]:
        """The rows of a menu matching `key` (equality on each field), with `fields` only when given."""
        params = dict(key or {})
        if fields:
            params[".proplist"] = ",".join((".id", *fields))
        found = await self._get(path, params)
        if isinstance(found, dict):
            found = [found]
        if not (isinstance(found, list) and all(_is_row(r) for r in found)):
            raise RouterOSError(f"{self.url} returned /{path} in a shape RouterOS doesn't use.")
        return found

    async def find(self, path: str, key: dict[str, str]) -> str | None:
        """The `.id` of the one non-dynamic row with this natural key, or None. More than one is an error."""
        found = [r for r in await self.rows(path, key, (".id", "dynamic")) if not is_true(r.get("dynamic"))]
        if len(found) > 1:
            raise RouterOSError(f"{self.url} has {len(found)} /{path} rows with {key}: a write can't tell them apart.")
        return found[0][".id"] if found else None

    async def _id(self, path: str, key: dict[str, str]) -> str:
        row_id = await self.find(path, key)
        if row_id is None:
            raise RouterOSError(f"{self.url} has no /{path} row with {key}.")
        return row_id

    async def add(self, path: str, fields: dict[str, str]) -> dict[str, str]:
        created = await self._call("PUT", path, body=fields)
        return created if isinstance(created, dict) else {}

    async def set(self, path: str, key: dict[str, str], fields: dict[str, str]) -> None:
        await self._call("PATCH", f"{path}/{await self._id(path, key)}", body=fields)

    async def unset(self, path: str, key: dict[str, str], name: str) -> None:
        await self._call("POST", f"{path}/unset", body={".id": await self._id(path, key), "value-name": name})

    async def remove(self, path: str, key: dict[str, str]) -> None:
        await self._call("DELETE", f"{path}/{await self._id(path, key)}")

    async def move(self, path: str, key: dict[str, str], before: dict[str, str] | None) -> None:
        body = {"numbers": await self._id(path, key)}
        if before is not None:
            body["destination"] = await self._id(path, before)
        await self._call("POST", f"{path}/move", body=body)

    async def execute(self, script: str) -> str:
        """Run a script and return its output. RouterOS answers 200 even when it fails: callers check the output."""
        result = await self._call("POST", "execute", body={"script": script, "as-string": ""})
        ret = result.get("ret") if isinstance(result, dict) else None
        return ret if isinstance(ret, str) else ""

    async def export(self) -> str:
        return await self.execute("/export")

    async def clock(self) -> datetime:
        """The device's local time."""
        clock = await self._get("system/clock")
        try:
            return datetime.strptime(f"{clock['date']} {clock['time']}", "%Y-%m-%d %H:%M:%S")
        except (KeyError, TypeError, ValueError) as exc:
            raise RouterOSError(f"{self.url} didn't say what time it is.") from exc

    async def ping(self, address: str, count: int = 3) -> tuple[int, int]:
        """(sent, received) from the device itself. Needs the `test` policy."""
        found = await self._call("POST", "ping", body={"address": address, "count": str(count), "interval": "0.2"})
        last = found[-1] if isinstance(found, list) and found else {}
        return int(last.get("sent", 0)), int(last.get("received", 0))

    async def version(self) -> str:
        resource = await self._get("system/resource")
        if not isinstance(resource, dict) or not isinstance(resource.get("version"), str):
            raise RouterOSError(f"{self.url} didn't say which RouterOS it runs.")
        return str(resource["version"])

    async def read(self, menus: Iterable[str]) -> LiveState:
        """Every row of each menu, with the managed fields only. Refuses a RouterOS outside the supported line."""
        version = await self.version()
        if not version_supported(version):
            raise UnsupportedVersion(
                f"{self.url} runs RouterOS {version}; sharpwire supports {SUPPORTED_VERSION}.x only. "
                "Upgrade or downgrade it first."
            )
        live: dict[str, Any] = {}
        for path in menus:
            proplist = ",".join((*_ALWAYS, *FIELDS[path], *OBSERVED.get(path, ())))
            rows = await self._get(path, {".proplist": proplist})
            # A one-row menu comes back as an object; every other menu as a list of rows. All values are strings.
            if not (_is_row(rows) or (isinstance(rows, list) and all(_is_row(r) for r in rows))):
                raise RouterOSError(f"{self.url} returned /{path} in a shape RouterOS doesn't use.")
            live[path] = rows
        return live

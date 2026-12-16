"""Kodi JSON-RPC over raw TCP (port 9090): requests + notifications, reconnecting forever.

Kodi's TCP transport sends bare JSON objects back to back (no newline framing): decode with
JSONDecoder.raw_decode() on a buffer. Kodi is often absent (k8s replicas 0, restarts), so
connection failures are logged once per outage.
"""

import asyncio
import itertools
import json
import logging
from collections.abc import Awaitable, Callable

log = logging.getLogger("kodi")

NotifyFn = Callable[[str, dict], None]
ConnFn = Callable[[bool], Awaitable[None] | None]


class KodiError(Exception):
    pass


class KodiClient:
    def __init__(self, host: str, port: int, on_notify: NotifyFn, on_connection: ConnFn | None = None,
                 retry_s: float = 5.0, timeout_s: float = 5.0):
        self.host, self.port = host, port
        self.on_notify = on_notify
        self.on_connection = on_connection
        self.retry_s = retry_s
        self.timeout_s = timeout_s
        self._ids = itertools.count(1)
        self._pending: dict[int, asyncio.Future] = {}
        self._writer: asyncio.StreamWriter | None = None
        self._task: asyncio.Task | None = None
        self.connected = False
        self.connections = 0  # successful connections so far (1 = first after daemon start)

    def start(self) -> None:
        self._task = asyncio.ensure_future(self._run())

    async def close(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        self._drop()

    async def request(self, method: str, params: dict | None = None):
        if not self.connected or self._writer is None:
            raise KodiError("not connected to Kodi")
        rid = next(self._ids)
        fut = asyncio.get_running_loop().create_future()
        self._pending[rid] = fut
        msg = {"jsonrpc": "2.0", "id": rid, "method": method}
        if params is not None:
            msg["params"] = params
        self._writer.write(json.dumps(msg).encode())
        await self._writer.drain()
        try:
            return await asyncio.wait_for(fut, self.timeout_s)
        finally:
            self._pending.pop(rid, None)

    async def call(self, method: str, params: dict | None = None):
        """request() that logs instead of raising: for fire-and-forget actions."""
        try:
            return await self.request(method, params)
        except (KodiError, TimeoutError, OSError) as e:
            log.warning("%s: %s", method, e or type(e).__name__)
            return None

    def _drop(self) -> None:
        if self._writer is not None:
            try:
                self._writer.close()
            except Exception:  # noqa: BLE001
                pass
        self._writer = None
        for fut in self._pending.values():
            if not fut.done():
                fut.set_exception(KodiError("connection lost"))
        self._pending.clear()

    async def _notify_connection(self, up: bool) -> None:
        if self.on_connection is None:
            return
        try:
            r = self.on_connection(up)
            if asyncio.iscoroutine(r):
                await r
        except Exception:  # noqa: BLE001
            log.exception("connection callback")

    async def _run(self) -> None:
        quiet = False
        while True:
            try:
                reader, self._writer = await asyncio.wait_for(asyncio.open_connection(self.host, self.port), 5)
            except (OSError, TimeoutError) as e:
                if not quiet:
                    log.info("Kodi JSON-RPC %s:%d not reachable (%s); retrying every %.0fs",
                             self.host, self.port, e or type(e).__name__, self.retry_s)
                    quiet = True
                await asyncio.sleep(self.retry_s)
                continue
            quiet = False
            self.connected = True
            self.connections += 1
            log.info("connected to Kodi JSON-RPC %s:%d", self.host, self.port)
            asyncio.ensure_future(self._notify_connection(True))
            try:
                await self._read_loop(reader)
            except (OSError, asyncio.IncompleteReadError) as e:
                log.info("Kodi connection error: %s", e)
            finally:
                was = self.connected
                self.connected = False
                self._drop()
                if was:
                    log.info("Kodi disconnected")
                    await self._notify_connection(False)
            await asyncio.sleep(1)

    async def _read_loop(self, reader: asyncio.StreamReader) -> None:
        dec = json.JSONDecoder()
        buf = ""
        while True:
            chunk = await reader.read(65536)
            if not chunk:
                return
            buf += chunk.decode("utf-8", "replace")
            while True:
                buf = buf.lstrip()
                if not buf:
                    break
                try:
                    obj, end = dec.raw_decode(buf)
                except json.JSONDecodeError:
                    if len(buf) > 4 * 1024 * 1024:
                        log.warning("dropping 4 MiB of undecodable Kodi data")
                        buf = ""
                    break  # incomplete object: wait for more
                buf = buf[end:]
                self._dispatch(obj)

    def _dispatch(self, obj) -> None:
        if not isinstance(obj, dict):
            return
        if "id" in obj and obj["id"] in self._pending:
            fut = self._pending[obj["id"]]
            if fut.done():
                return
            if "error" in obj:
                fut.set_exception(KodiError(str(obj["error"])))
            else:
                fut.set_result(obj.get("result"))
        elif "method" in obj and "id" not in obj:
            try:
                self.on_notify(obj["method"], obj.get("params") or {})
            except Exception:  # noqa: BLE001
                log.exception("notification handler for %s", obj["method"])

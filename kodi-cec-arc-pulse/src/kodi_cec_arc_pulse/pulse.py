"""PulseAudio side: the TV ARC source + loopback to the speakers' sink, and that stream's volume/mute.

- Loaded only while ARC is up (decision 2026-12-16): no alsa-source hitting EIO without a signal.
- module-alsa-source device=hw:CARD=<arc card>,DEV=0 (S24_LE = PA s24-32le, 48 kHz, 2ch)
  + module-loopback to the sink (adaptive resampling: the ARC clock is the TV's, the sink's is ours).
- Volume is applied to the loopback's sink-input only (decision D), cubic like pavucontrol
  (pulsectl's flat volume = percentage / 100).
- pulsectl is synchronous: every call runs in one worker thread; the asyncio side never blocks.
"""

import asyncio
import concurrent.futures
import json
import logging
import os
import tempfile
from dataclasses import dataclass

log = logging.getLogger("pulse")

MEDIA_NAME = "TV ARC"
APP_NAME = "kodi-cec-arc-pulse"


@dataclass
class PulseSettings:
    server: str
    source_name: str
    sink: str  # "" = server default sink
    latency_ms: int
    rate: int = 48000


def alsa_source_args(card: str, s: PulseSettings) -> str:
    return (
        f"device=hw:CARD={card},DEV=0 source_name={s.source_name} "
        f"format=s24-32le rate={s.rate} channels=2 tsched=yes "
        f"source_properties=device.description=TV-ARC"
    )


def loopback_args(sink: str, s: PulseSettings) -> str:
    return (
        f"source={s.source_name} sink={sink} latency_msec={s.latency_ms} "
        f"source_dont_move=true sink_dont_move=true "
        f"sink_input_properties=\"media.name='{MEDIA_NAME}' application.name='{APP_NAME}'\""
    )


def is_ours(module_name: str, argument: str | None, source_name: str) -> bool:
    arg = argument or ""
    if module_name == "module-alsa-source":
        return f"source_name={source_name}" in arg.split()
    if module_name == "module-loopback":
        return f"source={source_name}" in arg.split()
    return False


class Persist:
    """Volume across daemon restarts: a small JSON file (host /run by default)."""

    def __init__(self, path: str):
        self.path = path

    def load(self) -> int | None:
        if not self.path:
            return None
        try:
            with open(self.path) as f:
                v = int(json.load(f)["volume"])
            return v if 0 <= v <= 100 else None
        except FileNotFoundError:
            return None
        except (OSError, ValueError, KeyError, TypeError) as e:
            log.warning("state file %s unreadable: %s", self.path, e)
            return None

    def save(self, volume: int) -> None:
        if not self.path:
            return
        try:
            d = os.path.dirname(self.path) or "."
            os.makedirs(d, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=d, prefix=".state.")
            with os.fdopen(fd, "w") as f:
                json.dump({"volume": volume}, f)
            os.replace(tmp, self.path)
        except OSError as e:
            log.warning("state file %s: %s", self.path, e)


class PulseLoopback:
    """Owns the ARC source + loopback modules. All methods are safe to call from asyncio."""

    def __init__(self, settings: PulseSettings, card: str, pulse_factory=None):
        self.s = settings
        self.card = card
        self._factory = pulse_factory  # tests inject a fake; default: pulsectl.Pulse
        self._pool = concurrent.futures.ThreadPoolExecutor(1, thread_name_prefix="pulse")
        self._pulse = None
        self._mods: tuple[int, int] | None = None  # (alsa-source, loopback)
        self._want_loaded = False
        self._volume = 50
        self._mute = False
        self._failing = False

    # --- public, asyncio side ---------------------------------------------------

    async def set_loaded(self, loaded: bool, why: str) -> None:
        self._want_loaded = loaded
        await self._run(self._sync_reconcile, why)

    async def set_audio(self, volume: int, mute: bool) -> None:
        self._volume, self._mute = volume, mute
        await self._run(self._sync_apply_audio)

    async def ensure(self) -> None:
        """Periodic check: reconnect to PA and re-load if the server restarted."""
        await self._run(self._sync_reconcile, "periodic check")

    async def close(self) -> None:
        self._want_loaded = False
        try:
            await self._run(self._sync_reconcile, "shutdown")
        finally:
            await asyncio.get_running_loop().run_in_executor(self._pool, self._sync_disconnect)
            self._pool.shutdown(wait=True)

    @property
    def loaded(self) -> bool:
        return self._mods is not None

    async def _run(self, fn, *args):
        loop = asyncio.get_running_loop()
        try:
            res = await loop.run_in_executor(self._pool, fn, *args)
        except Exception as e:  # noqa: BLE001 - PA problems must never kill the CEC side
            # one warning per failure streak (PA may be down for long: k8s restarts, replicas 0)
            log.log(logging.DEBUG if self._failing else logging.WARNING, "PulseAudio: %s: %s%s",
                    type(e).__name__, e, "" if self._failing else " (retrying every 30 s, quietly)")
            self._failing = True
            await loop.run_in_executor(self._pool, self._sync_disconnect)
            return None
        if self._failing:
            log.info("PulseAudio is reachable again")
            self._failing = False
        return res

    # --- worker thread ----------------------------------------------------------

    def _sync_connect(self):
        if self._pulse is not None and getattr(self._pulse, "connected", True):
            return self._pulse
        self._sync_disconnect()
        if self._factory is None:
            import pulsectl  # lazy: needs libpulse.so.0

            self._factory = lambda: pulsectl.Pulse(APP_NAME, server=self.s.server or None)
        self._pulse = self._factory()
        info = self._pulse.server_info()
        log.info("connected to PulseAudio %s at %s", getattr(info, "server_version", "?"), self.s.server or "default")
        self._mods = None
        self._sync_cleanup_stale()
        return self._pulse

    def _sync_disconnect(self):
        p, self._pulse = self._pulse, None
        self._mods = None
        if p is not None:
            try:
                p.close()
            except Exception:  # noqa: BLE001
                pass

    def _sync_cleanup_stale(self):
        """Unload ARC modules left by an earlier instance (crash, kill -9): loopback first."""
        p = self._pulse
        stale = [m for m in p.module_list() if is_ours(m.name, m.argument, self.s.source_name)]
        for m in sorted(stale, key=lambda m: m.name != "module-loopback"):
            log.info("unloading stale %s #%d", m.name, m.index)
            p.module_unload(m.index)

    def _sync_modules_present(self) -> bool:
        if self._mods is None:
            return False
        present = {m.index for m in self._pulse.module_list()}
        return all(i in present for i in self._mods)

    def _sync_reconcile(self, why: str):
        p = self._sync_connect()
        if self._want_loaded:
            if self._mods is not None and not self._sync_modules_present():
                log.warning("ARC loopback modules vanished (PA unloaded them?), re-loading")
                self._sync_unload()
            if self._mods is None:
                self._sync_load(p, why)
        elif self._mods is not None:
            self._sync_unload(why)

    def _sync_sink(self, p) -> str:
        if self.s.sink:
            return self.s.sink
        name = p.server_info().default_sink_name
        if not name:
            raise RuntimeError("no default sink and KCAP_SINK unset")
        return name

    def _sync_load(self, p, why: str):
        sink = self._sync_sink(p)
        src = p.module_load("module-alsa-source", alsa_source_args(self.card, self.s))
        try:
            lb = p.module_load("module-loopback", loopback_args(sink, self.s))
        except Exception:
            p.module_unload(src)
            raise
        self._mods = (src, lb)
        log.info("ARC loopback loaded (%s): hw:CARD=%s -> %s, latency %d ms, modules #%d/#%d",
                 why, self.card, sink, self.s.latency_ms, src, lb)
        self._sync_apply_audio()

    def _sync_unload(self, why: str = ""):
        mods, self._mods = self._mods, None
        if not mods or self._pulse is None:
            return
        src, lb = mods
        for idx in (lb, src):
            try:
                self._pulse.module_unload(idx)
            except Exception as e:  # noqa: BLE001 - already gone
                log.debug("unload #%d: %s", idx, e)
        if why:
            log.info("ARC loopback unloaded (%s)", why)

    def _sync_sink_input(self):
        lb = self._mods[1]
        for si in self._pulse.sink_input_list():
            if si.owner_module == lb:
                return si
        return None

    def _sync_apply_audio(self):
        if self._mods is None or self._pulse is None:
            return
        si = self._sync_sink_input()
        if si is None:
            log.warning("loopback sink-input not found (module #%d)", self._mods[1])
            return
        flat = self._volume / 100.0
        vol = type(si.volume)(flat, len(si.volume.values)) if hasattr(si.volume, "values") else flat
        self._pulse.sink_input_volume_set(si.index, vol)
        self._pulse.sink_input_mute(si.index, self._mute)
        log.info("loopback sink-input #%d: volume %d%%%s", si.index, self._volume, " muted" if self._mute else "")

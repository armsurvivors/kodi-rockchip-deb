"""ARC audio policy: when the loopback exists, its volume/mute, and volume persistence.

- ARC initiated  -> wait KCAP_LOOPBACK_DELAY_MS, then load the ARC source + loopback.
- ARC terminating / terminated / idle (HPD lost), or TV standby -> unload.
- mute = TV-remote mute OR (we are the TV's active source and KCAP_MUTE_WHEN_ACTIVE_SOURCE):
  the TV echoes Kodi's own audio back over ARC.
"""

import asyncio
import logging

from . import cec_msgs as c
from .config import Config
from .core import AudioControl
from .pulse import Persist, PulseLoopback, PulseSettings

log = logging.getLogger("audio")

ENSURE_INTERVAL_S = 30


class ArcAudio(AudioControl):
    def __init__(self, cfg: Config, card: str, pulse: PulseLoopback | None = None):
        self.cfg = cfg
        self.persist = Persist(cfg.state_file)
        self.pulse = pulse or PulseLoopback(
            PulseSettings(
                server=cfg.pulse_server,
                source_name=cfg.arc_source_name,
                sink=cfg.sink,
                latency_ms=cfg.loopback_latency_ms,
            ),
            card,
        )
        self._saved: int | None = None
        self._pending_load: asyncio.Task | None = None
        self._tasks: set[asyncio.Task] = set()
        self._ensure_task: asyncio.Task | None = None

    def initial_volume(self) -> int:
        v = self.persist.load()
        if v is not None:
            log.info("volume %d restored from %s", v, self.cfg.state_file)
            self._saved = v
            return v
        return self.cfg.volume_initial

    def _spawn(self, coro) -> asyncio.Task:
        t = asyncio.ensure_future(coro)
        self._tasks.add(t)
        t.add_done_callback(self._tasks.discard)
        return t

    # AudioControl (called synchronously by the core)
    def apply(self, volume: int, user_mute: bool, source_mute: bool) -> None:
        if volume != self._saved:
            self.persist.save(volume)
            self._saved = volume
        mute = user_mute or source_mute
        why = " (user)" if user_mute else (" (we are the active source)" if source_mute else "")
        log.info("ARC audio: volume %d%s%s", volume, " muted" if mute else "", why)
        self._spawn(self.pulse.set_audio(volume, mute))

    # Core hooks
    def on_arc(self, state: str) -> None:
        if state == "initiated":
            self._cancel_pending()
            self._pending_load = self._spawn(self._load_later())
        elif state in ("terminating", "terminated", "idle"):
            self._cancel_pending()
            self._spawn(self.pulse.set_loaded(False, f"ARC {state}"))

    def on_tv_power(self, power: int) -> None:
        if power == c.POWER_STANDBY:
            self._cancel_pending()
            self._spawn(self.pulse.set_loaded(False, "TV standby"))

    def _cancel_pending(self) -> None:
        if self._pending_load and not self._pending_load.done():
            self._pending_load.cancel()
        self._pending_load = None

    async def _load_later(self) -> None:
        await asyncio.sleep(self.cfg.loopback_delay_ms / 1000)
        await self.pulse.set_loaded(True, "ARC initiated")

    async def _ensure_loop(self) -> None:
        while True:
            await asyncio.sleep(ENSURE_INTERVAL_S)
            await self.pulse.ensure()

    def start(self) -> None:
        self._ensure_task = self._spawn(self._ensure_loop())
        self._spawn(self.pulse.ensure())  # connect early, clean stale modules

    async def close(self) -> None:
        self._cancel_pending()
        if self._ensure_task:
            self._ensure_task.cancel()
        await self.pulse.close()

"""Kodi's CEC duties, done by the daemon (Kodi's own CEC is off):

- Kodi wakes (screensaver/DPMS off, System.OnWake, Kodi (re)start) -> TV on (IMAGE_VIEW_ON, wait for power on)
  + ACTIVE_SOURCE, repeated until the TV confirms the route to us (SET_STREAM_PATH / ROUTING_* naming our
  PA) or the retries run out. MediaTek TVs tend to ignore Active Source right after waking.
- Screensaver on for KCAP_STANDBY_AFTER_SCREENSAVER_MIN -> STANDBY to the TV (directed, not broadcast),
  optionally only while we are the TV's active source.
- TV remote keys sent to our Playback LA -> Kodi Input.ButtonEvent on the "R1" (IR remote) keymap, the
  same buttons Kodi's own CEC adapter produces (PeripheralCecAdapter.cpp PushCecKeypress()).
- Player state -> CEC deck status.
"""

import asyncio
import logging

from . import cec_msgs as c
from .cec_msgs import Msg
from .config import Config
from .core import Core
from .kodi import KodiClient

log = logging.getLogger("duties")

# CEC UI command -> Kodi R1 remote button (IRTranslator.cpp names). Power and volume keys are not forwarded:
# the TV remote must not shut Kodi down, and volume belongs to the ARC loopback (decision D).
UI_TO_R1 = {
    0x00: "select", 0x01: "up", 0x02: "down", 0x03: "left", 0x04: "right",
    0x05: "right", 0x06: "right", 0x07: "left", 0x08: "left",
    0x09: "rootmenu", 0x0A: "title", 0x0B: "contentsmenu", 0x0C: "favorites", 0x0D: "back",
    0x10: "topmenu", 0x11: "dvdmenu",
    0x20: "zero", 0x21: "one", 0x22: "two", 0x23: "three", 0x24: "four",
    0x25: "five", 0x26: "six", 0x27: "seven", 0x28: "eight", 0x29: "nine",
    0x2A: "title", 0x2B: "enter", 0x2C: "clear", 0x2F: "title",
    0x30: "channelplus", 0x31: "channelminus", 0x32: "last", 0x33: "language", 0x35: "info",
    0x37: "channelplus", 0x38: "channelminus",
    0x44: "play", 0x45: "stop", 0x46: "pause", 0x47: "record", 0x48: "reverse", 0x49: "forward",
    0x4A: "eject", 0x4B: "skipplus", 0x4C: "skipminus",
    0x51: "subtitle", 0x53: "guide",
    0x71: "blue", 0x72: "red", 0x73: "green", 0x74: "yellow", 0x76: "teletext",
}

WAKE_NOTIFICATIONS = {"GUI.OnScreensaverDeactivated", "GUI.OnDPMSDeactivated", "System.OnWake"}
SLEEP_NOTIFICATIONS = {"GUI.OnScreensaverActivated", "GUI.OnDPMSActivated"}
POWER_POLL_S = 1.0


class KodiDuties:
    def __init__(self, cfg: Config, core: Core, kodi: KodiClient | None = None):
        self.cfg = cfg
        self.core = core
        self.kodi = kodi or KodiClient(cfg.kodi_host, cfg.kodi_port, self.on_notify, self.on_connection)
        self._wake_task: asyncio.Task | None = None
        self._standby_task: asyncio.Task | None = None
        self._routed = asyncio.Event()
        self._kodi_was_lost = False
        self._tasks: set[asyncio.Task] = set()
        core.on_user_key = self.on_user_key if cfg.forward_keys else None
        core.on_routed_to_us.append(self._routed.set)

    def _spawn(self, coro) -> asyncio.Task:
        t = asyncio.ensure_future(coro)
        self._tasks.add(t)
        t.add_done_callback(self._tasks.discard)
        return t

    def start(self) -> None:
        self.kodi.start()

    async def close(self) -> None:
        for t in (self._wake_task, self._standby_task):
            if t:
                t.cancel()
        await self.kodi.close()

    # --- Kodi side ---------------------------------------------------------------

    async def on_connection(self, up: bool) -> None:
        if not up:
            self._kodi_was_lost = True
            self._cancel_standby("Kodi gone")
            self.core.st.deck = c.DECK_INFO_STOP
            return
        info = await self.kodi.call("XBMC.GetInfoBooleans", {"booleans": ["System.ScreenSaverActive", "System.DPMSActive"]})
        saver = bool(info and (info.get("System.ScreenSaverActive") or info.get("System.DPMSActive")))
        players = await self.kodi.call("Player.GetActivePlayers") or []
        self.core.st.deck = c.DECK_INFO_PLAY if players else c.DECK_INFO_STOP
        log.info("Kodi state: screensaver %s, %d active player(s)", "on" if saver else "off", len(players))
        if saver:
            self._start_standby_timer("screensaver already on at connect")
        elif self.kodi.connections > 1 and self._kodi_was_lost and self.cfg.wake_tv_on_kodi_start:
            self.wake("Kodi (re)started")  # not on the daemon's own first connection: a daemon restart must not wake the TV

    def on_notify(self, method: str, params: dict) -> None:
        if method in WAKE_NOTIFICATIONS:
            self._cancel_standby(method)
            self.wake(method)
        elif method in SLEEP_NOTIFICATIONS:
            self._start_standby_timer(method)
        elif method in ("Player.OnPlay", "Player.OnResume", "Player.OnAVStart"):
            self.core.st.deck = c.DECK_INFO_PLAY
        elif method == "Player.OnPause":
            self.core.st.deck = c.DECK_INFO_STILL
        elif method == "Player.OnStop":
            self.core.st.deck = c.DECK_INFO_STOP
        elif method in ("System.OnQuit", "System.OnRestart"):
            log.info("Kodi: %s", method)

    def on_user_key(self, ui: int, pressed: bool) -> None:
        if not pressed:
            return
        button = UI_TO_R1.get(ui)
        if button is None:
            log.info("TV remote key 0x%02x: not mapped, ignored", ui)
            return
        if not self.kodi.connected:
            log.info("TV remote key %s: Kodi not connected", button)
            return
        log.info("TV remote key 0x%02x -> Kodi %s", ui, button)
        self._spawn(self.kodi.call("Input.ButtonEvent", {"button": button, "keymap": "R1", "holdtime": 0}))

    # --- wake / switch input --------------------------------------------------------

    def wake(self, why: str) -> None:
        if not self.cfg.wake_tv_on_kodi_wake:
            log.info("Kodi woke (%s): KCAP_WAKE_TV_ON_KODI_WAKE=false, leaving the TV alone", why)
            return
        if self._wake_task and not self._wake_task.done():
            log.info("Kodi woke (%s): wake sequence already running", why)
            return
        self._wake_task = self._spawn(self._wake_sequence(why))

    async def _wake_sequence(self, why: str) -> None:
        core, st, cfg = self.core, self.core.st, self.cfg
        me = st.la_playback
        if me is None:
            log.warning("wake (%s): no Playback logical address (adapter unconfigured?)", why)
            return
        log.info("wake (%s): TV power %s, active source %s", why, c.POWER_NAMES.get(st.tv_power, "?"),
                 "us" if st.we_are_active else "someone else")
        if st.tv_power != c.POWER_ON:
            await core.send(Msg(me, cfg.tv_la, c.IMAGE_VIEW_ON))
            if not await self._wait_tv_on(me):
                log.warning("wake: TV not on after %ds", cfg.tv_poweron_timeout_s)
                # carry on: some TVs never report power but still switch
        for attempt in range(1, cfg.active_source_retries + 1):
            me = st.la_playback  # re-read: the TV's HPD cycle on power-on re-claims our LAs
            if me is None or st.phys_addr == 0xFFFF:
                await asyncio.sleep(cfg.active_source_retry_delay_s)
                continue
            self._routed.clear()
            log.info("wake: ACTIVE_SOURCE %s (attempt %d/%d)", c.pa_str(st.phys_addr), attempt, cfg.active_source_retries)
            await core.send(c.active_source(me, st.phys_addr))
            try:
                await asyncio.wait_for(self._routed.wait(), cfg.active_source_retry_delay_s)
                if st.we_are_active:
                    log.info("wake: the TV switched to us")
                    return
            except TimeoutError:
                pass
            if not st.we_are_active:
                log.info("wake: another source took over (%s)",
                         c.pa_str(st.active_pa) if st.active_pa is not None else "?")
        log.info("wake: no confirmation from the TV after %d ACTIVE_SOURCE (it may still have switched)",
                 cfg.active_source_retries)

    async def _wait_tv_on(self, me: int) -> bool:
        st = self.core.st
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.cfg.tv_poweron_timeout_s
        while loop.time() < deadline:
            if st.tv_power == c.POWER_ON:
                return True
            la = st.la_playback if st.la_playback is not None else me
            await self.core.send(Msg(la, self.cfg.tv_la, c.GIVE_DEVICE_POWER_STATUS))
            await asyncio.sleep(POWER_POLL_S)
        return st.tv_power == c.POWER_ON

    # --- standby after screensaver ----------------------------------------------------

    def _start_standby_timer(self, why: str) -> None:
        minutes = self.cfg.standby_after_screensaver_min
        if minutes <= 0:
            return
        if self._standby_task and not self._standby_task.done():
            return
        log.info("screensaver on (%s): TV standby in %d min", why, minutes)
        self._standby_task = self._spawn(self._standby_later(minutes * 60))

    def _cancel_standby(self, why: str) -> None:
        if self._standby_task and not self._standby_task.done():
            log.info("TV standby timer cancelled (%s)", why)
            self._standby_task.cancel()
        self._standby_task = None

    async def _standby_later(self, seconds: float) -> None:
        await asyncio.sleep(seconds)
        st = self.core.st
        if self.cfg.standby_only_if_active_source and not st.we_are_active:
            log.info("screensaver timeout: the TV shows another source (%s), not putting it to standby",
                     c.pa_str(st.active_pa) if st.active_pa is not None else "?")
            return
        if st.tv_power == c.POWER_STANDBY:
            log.info("screensaver timeout: TV already in standby")
            return
        me = st.la_playback
        if me is None:
            return
        log.info("screensaver timeout: TV standby")
        await self.core.send(Msg(me, self.cfg.tv_la, c.STANDBY))

"""CEC follower + ARC/System Audio logic. No I/O here: transmit is injected (tests use a fake).

Rules that matter (see notes/media/kodi-cec-arc-pulse.md, "Pitfalls"):
- System Audio Mode: only ever answer the TV's SYSTEM_AUDIO_MODE_REQUEST; never broadcast it on our own.
- GIVE_DEVICE_POWER_STATUS must be answered: the kernel core doesn't in exclusive-follower mode.
- Never FEATURE_ABORT a broadcast or a reply-type message.
"""

import asyncio
import logging
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from . import cec_msgs as c
from . import cec_uapi as u
from .cec_msgs import Msg, pa_str
from .config import Config

log = logging.getLogger("core")

TransmitFn = Callable[[Msg], Awaitable[Msg]]

# Messages that are replies or informational: never FEATURE_ABORT them.
NO_ABORT = {
    c.FEATURE_ABORT,
    c.ABORT,
    c.REPORT_POWER_STATUS,
    c.REPORT_PHYSICAL_ADDR,
    c.CEC_VERSION,
    c.DEVICE_VENDOR_ID,
    c.SET_OSD_NAME,
    c.REPORT_FEATURES,
    c.REPORT_AUDIO_STATUS,
    c.SYSTEM_AUDIO_MODE_STATUS,
    c.REPORT_SHORT_AUDIO_DESCRIPTOR,
    c.DECK_STATUS,
    c.MENU_STATUS,
    c.REPORT_CURRENT_LATENCY,
    c.USER_CONTROL_RELEASED,
    c.SET_MENU_LANGUAGE,
    c.STANDBY,
    c.INACTIVE_SOURCE,
    c.VENDOR_REMOTE_BUTTON_UP,
}

TV_POWER_REPLY_S = 1.5
# The TCL/MediaTek TV mutes the audio system right before its standby, and at power-on asks the audio status
# and toggles mute again to undo it. If that power-on exchange is lost (eg. our LAs weren't claimed yet), the
# ARC audio stays muted. So at standby->on we clear the mute ourselves and ignore the TV's mute toggles for a
# few seconds (2026-12-16, user's choice).
MUTE_IGNORE_AFTER_POWER_ON_S = 10.0
SAM_TOGGLE_WINDOW_S = 60
SAM_TOGGLE_WARN = 6


class AudioControl:
    """Volume/mute sink for the TV-remote keys. Phase 1: state only. Phase 2: PulseAudio loopback."""

    def apply(self, volume: int, user_mute: bool, source_mute: bool) -> None:
        log.info(
            "audio: volume %d%s%s (no PulseAudio yet)",
            volume,
            " user-muted" if user_mute else "",
            " source-muted (we are the active source)" if source_mute else "",
        )


@dataclass
class State:
    phys_addr: int = u.CEC_PHYS_ADDR_INVALID
    la_playback: int | None = None
    la_audio: int | None = None
    tv_power: int | None = None
    active_pa: int | None = None
    arc: str = "idle"  # idle | initiating | initiated | terminating | terminated
    sam: bool = False
    volume: int = 50
    user_mute: bool = False
    deck: int = c.DECK_INFO_STOP
    sam_changes: deque = field(default_factory=lambda: deque(maxlen=64))

    @property
    def our_las(self) -> set[int]:
        return {la for la in (self.la_playback, self.la_audio) if la is not None}

    @property
    def we_are_active(self) -> bool:
        return self.active_pa is not None and self.active_pa == self.phys_addr != u.CEC_PHYS_ADDR_INVALID

    def summary(self) -> str:
        return (
            f"pa={pa_str(self.phys_addr)} la_play={self.la_playback} la_audio={self.la_audio} "
            f"tv={c.POWER_NAMES.get(self.tv_power, '?')} active={pa_str(self.active_pa) if self.active_pa is not None else '?'}"
            f"{' (us)' if self.we_are_active else ''} arc={self.arc} sam={'on' if self.sam else 'off'} "
            f"vol={self.volume}{' muted' if self.user_mute else ''}"
        )


class Core:
    def __init__(self, cfg: Config, transmit: TransmitFn, audio: AudioControl | None = None):
        self.cfg = cfg
        self._tx = transmit
        self.audio = audio or AudioControl()
        self.st = State(volume=cfg.volume_initial)
        self.on_active_source_changed: list[Callable[[], None]] = []
        self.on_arc_changed: list[Callable[[str], None]] = []
        self.on_tv_power_changed: list[Callable[[int], None]] = []
        self.on_routed_to_us: list[Callable[[], None]] = []  # the TV selected our input
        self.on_user_key: Callable[[int, bool], None] | None = None  # phase 3: (ui_code, pressed)
        self._tasks: set[asyncio.Task] = set()
        self._tv_power_seen = asyncio.Event()
        self._mute_ignore_until = 0.0

    # --- transmit (dry-run aware) ------------------------------------------------

    async def send(self, m: Msg) -> Msg | None:
        if self.cfg.dry_run:
            log.info("DRY-RUN would send: %s", m)
            return None
        res = await self._tx(m)
        ok = res.tx_status & u.CEC_TX_STATUS_OK
        lvl = logging.INFO if ok else logging.WARNING
        log.log(lvl, "tx %s -> %s", m, u.tx_status_str(res.tx_status) if "errno" not in res.extra else "errno")
        if "reply" in res.extra:
            log.info("rx (reply) %s", res.extra["reply"])
            self._note_reply(res.extra["reply"])
        if ok and m.opcode == c.ACTIVE_SOURCE and m.is_broadcast:
            # the kernel doesn't echo our own transmits back to us
            self._set_active(m.pa_operand(), "our ACTIVE_SOURCE")
        return res

    def _spawn(self, coro) -> None:
        t = asyncio.ensure_future(coro)
        self._tasks.add(t)
        t.add_done_callback(self._tasks.discard)

    # --- adapter state -------------------------------------------------------

    def on_configured(self, phys_addr: int, las: list[tuple[int, int]]) -> None:
        """Called after a STATE_CHANGE with our LAs claimed. las = [(la, la_type), ...]."""
        st = self.st
        pa_changed = phys_addr != st.phys_addr
        st.phys_addr = phys_addr
        st.la_playback = next((la for la, t in las if t == u.CEC_LOG_ADDR_TYPE_PLAYBACK), None)
        st.la_audio = next((la for la, t in las if t == u.CEC_LOG_ADDR_TYPE_AUDIOSYSTEM), None)
        if pa_changed:
            self._set_arc("idle")
        log.info("configured: %s", st.summary())
        self._spawn(self.startup_sequence())

    def on_unconfigured(self, phys_addr: int) -> None:
        st = self.st
        st.phys_addr = phys_addr
        st.la_playback = st.la_audio = None
        if st.arc != "idle":
            log.info("ARC: %s -> idle (adapter unconfigured, HPD low?)", st.arc)
        self._set_arc("idle")
        log.info("unconfigured: %s", st.summary())

    async def startup_sequence(self) -> None:
        """After (re)configuration: learn the TV's power state and the active source; start ARC if the TV is on."""
        st = self.st
        me = st.la_playback if st.la_playback is not None else st.la_audio
        if me is None:
            return
        # No CEC_TRANSMIT reply-wait: it would hold the (single) transmit thread for up to a second and
        # delay our answers to other devices. The TV's REPORT_POWER_STATUS arrives through the normal rx path.
        self._tv_power_seen.clear()
        await self.send(Msg(me, self.cfg.tv_la, c.GIVE_DEVICE_POWER_STATUS))
        await self.send(Msg(me, c.BROADCAST, c.REQUEST_ACTIVE_SOURCE))
        if not self.cfg.dry_run:
            try:
                await asyncio.wait_for(self._tv_power_seen.wait(), TV_POWER_REPLY_S)
            except TimeoutError:
                log.info("no power status from the TV within %.1fs", TV_POWER_REPLY_S)
        if (
            self.cfg.enable_arc
            and self.cfg.initiate_arc_on_start
            and st.la_audio is not None
            and st.tv_power in (c.POWER_ON, c.POWER_TO_ON)
            and st.arc not in ("initiating", "initiated")
        ):
            await self.initiate_arc("TV is on at startup")

    async def initiate_arc(self, why: str) -> None:
        log.info("ARC: initiating (%s)", why)
        if self.st.arc != "initiated":  # a re-request while up must not bounce the loopback
            self._set_arc("initiating")
        await self.send(Msg(self.st.la_audio, self.cfg.tv_la, c.INITIATE_ARC))

    # --- receive -------------------------------------------------------------

    def _note_reply(self, m: Msg) -> None:
        if m.opcode == c.REPORT_POWER_STATUS and m.initiator == self.cfg.tv_la and m.operands:
            self._set_tv_power(m.operands[0])

    def _set_tv_power(self, p: int) -> None:
        self._tv_power_seen.set()
        old = self.st.tv_power
        changed = p != old
        if changed:
            log.info("TV power: %s -> %s", c.POWER_NAMES.get(old, "?"), c.POWER_NAMES.get(p, p))
        self.st.tv_power = p
        if old in (c.POWER_STANDBY, c.POWER_TO_STANDBY) and p in (c.POWER_ON, c.POWER_TO_ON):
            self._mute_ignore_until = time.monotonic() + MUTE_IGNORE_AFTER_POWER_ON_S
            if self.st.user_mute:
                log.info("TV powered on: clearing the mute it set before its standby")
                self.st.user_mute = False
                self.apply_audio()
        if changed:
            for cb in self.on_tv_power_changed:
                cb(p)

    def _set_arc(self, state: str) -> None:
        old, self.st.arc = self.st.arc, state
        if old != state:
            for cb in self.on_arc_changed:
                cb(state)

    def _set_active(self, pa: int | None, why: str) -> None:
        old = self.st.active_pa
        self.st.active_pa = pa
        if old != pa:
            log.info("active source: %s -> %s (%s)%s", pa_str(old) if old is not None else "?",
                     pa_str(pa) if pa is not None else "?", why, " = us" if self.st.we_are_active else "")
            self.apply_audio()
            for cb in self.on_active_source_changed:
                cb()

    def _tv_routed(self, pa: int, m: Msg) -> None:
        if m.initiator == self.cfg.tv_la and pa == self.st.phys_addr:
            for cb in self.on_routed_to_us:
                cb()

    def apply_audio(self) -> None:
        source_mute = self.cfg.mute_when_active_source and self.st.we_are_active
        self.audio.apply(self.st.volume, self.st.user_mute, source_mute)

    def _sam_set(self, on: bool) -> None:
        if on != self.st.sam:
            now = time.monotonic()
            self.st.sam_changes.append(now)
            recent = [t for t in self.st.sam_changes if now - t < SAM_TOGGLE_WINDOW_S]
            if len(recent) >= SAM_TOGGLE_WARN:
                log.error("System Audio Mode changed %d times in %ds: ping-pong? (another CEC audio device?)",
                          len(recent), SAM_TOGGLE_WINDOW_S)
        self.st.sam = on

    async def handle(self, m: Msg) -> None:
        st = self.st
        if m.initiator in st.our_las and m.initiator != c.BROADCAST:
            return  # our own (shouldn't be delivered)
        directed = not m.is_broadcast
        if directed and m.destination not in st.our_las:
            return  # not for us (monitor-style delivery); nothing to do
        log.info("rx %s", m)
        me = m.destination
        op = m.opcode
        if op is None:
            return
        h = getattr(self, f"_h_{c.opcode_name(op).lower()}", None)
        if h is not None:
            handled = await h(m, me)
            if handled is not False:
                return
        if directed and op not in NO_ABORT:
            await self.send(c.feature_abort(m, me))

    # Handlers return False to fall through to FEATURE_ABORT (directed only).

    async def _h_give_device_power_status(self, m, me):
        if m.is_broadcast:
            return
        await self.send(c.report_power_status(m, me, c.POWER_ON))

    async def _h_report_power_status(self, m, me):
        if m.initiator == self.cfg.tv_la and m.operands:
            self._set_tv_power(m.operands[0])

    async def _h_standby(self, m, me):
        if m.initiator == self.cfg.tv_la:
            self._set_tv_power(c.POWER_STANDBY)
        log.info("STANDBY received: ignored, this box stays on")

    async def _h_image_view_on(self, m, me):
        return False

    # Audio Return Channel

    async def _h_request_arc_initiation(self, m, me):
        if me != self.st.la_audio or m.initiator != self.cfg.tv_la:
            return False
        if self.st.tv_power != c.POWER_ON:
            self._set_tv_power(c.POWER_ON)  # it asks for ARC: it's on
        await self.initiate_arc("TV requested it")

    async def _h_request_arc_termination(self, m, me):
        if me != self.st.la_audio or m.initiator != self.cfg.tv_la:
            return False
        log.info("ARC: terminating (TV requested it)")
        self._set_arc("terminating")
        await self.send(Msg(me, m.initiator, c.TERMINATE_ARC))

    async def _h_report_arc_initiated(self, m, me):
        if self.st.arc != "initiated":
            log.info("ARC: initiated")
        self._set_arc("initiated")

    async def _h_report_arc_terminated(self, m, me):
        if self.st.arc != "terminated":
            log.info("ARC: terminated")
        self._set_arc("terminated")

    # System Audio Control

    async def _h_system_audio_mode_request(self, m, me):
        if me != self.st.la_audio:
            return False
        pa = m.pa_operand()
        on = pa is not None and pa != u.CEC_PHYS_ADDR_INVALID
        if on and m.initiator == self.cfg.tv_la and self.st.tv_power == c.POWER_STANDBY:
            self._set_tv_power(c.POWER_ON)  # it asks for system audio: it's on
        self._sam_set(on)
        log.info("System Audio Mode: %s (answering %s's request)", "on" if on else "off", c.LA_NAMES[m.initiator])
        await self.send(c.set_system_audio_mode(me, on))

    async def _h_set_system_audio_mode(self, m, me):
        if not m.is_broadcast:
            return False  # we are not a TV
        log.warning("another device broadcast SET_SYSTEM_AUDIO_MODE: a second audio system on the bus?")

    async def _h_give_system_audio_mode_status(self, m, me):
        if me != self.st.la_audio:
            return False
        await self.send(c.reply_to(m, me, c.SYSTEM_AUDIO_MODE_STATUS, bytes([1 if self.st.sam else 0])))

    async def _h_give_audio_status(self, m, me):
        if me != self.st.la_audio:
            return False
        await self.report_audio_status(m.initiator)

    async def report_audio_status(self, dest: int) -> None:
        b = c.audio_status_byte(self.st.volume, self.st.user_mute)
        await self.send(Msg(self.st.la_audio, dest, c.REPORT_AUDIO_STATUS, bytes([b])))

    async def _h_request_short_audio_descriptor(self, m, me):
        if me != self.st.la_audio:
            return False
        req = c.parse_sad_request(m)
        if not req:
            await self.send(c.feature_abort(m, me, c.ABORT_INVALID_OP))
            return
        if (0, c.SAD_FMT_LPCM) in req:
            await self.send(c.reply_to(m, me, c.REPORT_SHORT_AUDIO_DESCRIPTOR, c.sad_lpcm_2ch()))
        else:
            await self.send(c.feature_abort(m, me, c.ABORT_INVALID_OP))

    async def _h_user_control_pressed(self, m, me):
        if not m.operands:
            return
        ui = m.operands[0]
        if me == self.st.la_audio and ui in (c.UI_VOLUME_UP, c.UI_VOLUME_DOWN, c.UI_MUTE, c.UI_MUTE_FUNCTION,
                                             c.UI_RESTORE_VOLUME_FUNCTION):
            st = self.st
            if ui in (c.UI_MUTE, c.UI_MUTE_FUNCTION) and time.monotonic() < self._mute_ignore_until:
                log.info("ignoring the TV's mute toggle right after its power-on (we stay unmuted)")
                await self.report_audio_status(m.initiator)
                return
            if ui == c.UI_VOLUME_UP:
                st.volume = min(100, st.volume + self.cfg.volume_step)
                st.user_mute = False
            elif ui == c.UI_VOLUME_DOWN:
                st.volume = max(0, st.volume - self.cfg.volume_step)
                st.user_mute = False
            elif ui == c.UI_MUTE:
                st.user_mute = not st.user_mute
            elif ui == c.UI_MUTE_FUNCTION:
                st.user_mute = True
            else:
                st.user_mute = False
            self.apply_audio()
            await self.report_audio_status(m.initiator)
            return
        if me == self.st.la_playback and self.on_user_key:
            self.on_user_key(ui, True)
        else:
            log.info("key 0x%02x to %s: not forwarded%s", ui, c.LA_NAMES[me],
                     "" if self.on_user_key else " (no Kodi link yet)")

    async def _h_user_control_released(self, m, me):
        if me == self.st.la_playback and self.on_user_key:
            self.on_user_key(-1, False)

    # Routing

    async def _h_active_source(self, m, me):
        pa = m.pa_operand()
        if pa is not None:
            self._set_active(pa, f"ACTIVE_SOURCE from {c.LA_NAMES[m.initiator]}")

    async def _h_routing_change(self, m, me):
        pa = m.pa_operand(2)
        if pa is not None:
            self._set_active(pa, "ROUTING_CHANGE")
            self._tv_routed(pa, m)

    async def _h_routing_information(self, m, me):
        pa = m.pa_operand()
        if pa is not None:
            self._set_active(pa, "ROUTING_INFORMATION")
            self._tv_routed(pa, m)

    async def _h_set_stream_path(self, m, me):
        pa = m.pa_operand()
        if pa is None:
            return
        self._set_active(pa, "SET_STREAM_PATH")
        self._tv_routed(pa, m)
        if pa == self.st.phys_addr and self.st.la_playback is not None:
            await self.send(c.active_source(self.st.la_playback, self.st.phys_addr))

    async def _h_request_active_source(self, m, me):
        if self.st.we_are_active and self.st.la_playback is not None:
            await self.send(c.active_source(self.st.la_playback, self.st.phys_addr))

    # Playback device

    async def _h_give_deck_status(self, m, me):
        if me != self.st.la_playback:
            return False
        await self.send(c.reply_to(m, me, c.DECK_STATUS, bytes([self.st.deck])))

    async def _h_menu_request(self, m, me):
        if me != self.st.la_playback:
            return False
        await self.send(c.reply_to(m, me, c.MENU_STATUS, bytes([c.MENU_STATE_ACTIVATED])))

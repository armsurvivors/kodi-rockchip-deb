"""kodi-cec-arc-pulse entry point: select the HDMI port, own its CEC adapter, run the core."""

import argparse
import asyncio
import logging
import os
import signal
import sys

from . import cec_uapi as u
from .cec_adapter import CecAdapter, LostMsgs, StateChange
from .cec_msgs import Msg, pa_str
from .config import Config
from .claimwatch import ClaimWatchdog
from .core import Core
from .audio import ArcAudio
from .duties import KodiDuties
from .portsel import Port, SelectionError, list_ports, select_port

log = logging.getLogger("main")

RESCAN_S = 5  # port (re)selection poll interval while waiting for a sink
SELF_CHECK_S = 60  # re-read PA + LAs from the adapter, in case a state-change event was missed
TICK_S = 1.0


def read_pa(dev: str) -> int | None:
    """PA of an adapter, without claiming it (plain open, no mode change)."""
    try:
        fd = os.open(dev, os.O_RDWR | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        import ctypes
        import fcntl

        buf = ctypes.c_uint16()
        fcntl.ioctl(fd, u.CEC_ADAP_G_PHYS_ADDR, buf)
        return buf.value
    except OSError:
        return None
    finally:
        os.close(fd)


class Reselect(Exception):
    pass


async def wait_for_port(cfg: Config, stop: asyncio.Event) -> Port | None:
    announced = False
    while not stop.is_set():
        p = select_port(
            hdmi_port=cfg.hdmi_port,
            cec_device=cfg.cec_device,
            arc_card=cfg.arc_alsa_card,
            need_arc=cfg.enable_arc,
            get_pa=read_pa,
        )
        if p is not None:
            return p
        if not announced:
            log.info("no HDMI port with a connected sink yet; re-checking every %ds", RESCAN_S)
            announced = True
        try:
            await asyncio.wait_for(stop.wait(), RESCAN_S)
        except TimeoutError:
            pass
    return None


async def run_port(cfg: Config, port: Port, stop: asyncio.Event) -> None:
    log.info("using %s", port)
    adap = CecAdapter(port.cec_device)
    arc_audio: ArcAudio | None = None
    duties: KodiDuties | None = None
    try:
        caps = adap.caps()
        log.info("adapter %s: driver %s, name %s, %d LAs, caps 0x%x", port.cec_device, caps.driver.decode(),
                 caps.name.decode(), caps.available_log_addrs, caps.capabilities)
        if not caps.capabilities & u.CEC_CAP_LOG_ADDRS or not caps.capabilities & u.CEC_CAP_TRANSMIT:
            raise SelectionError(f"{port.cec_device}: adapter can't claim LAs / transmit (caps 0x{caps.capabilities:x})")
        adap.set_exclusive()

        def claim():
            adap.configure(
                playback=cfg.enable_playback,
                audio=cfg.enable_arc,
                osd_name=cfg.osd_name,
                vendor_id=cfg.vendor_id,
                cec_version=cfg.cec_version,
            )

        claim()
        wanted = set()
        if cfg.enable_playback:
            wanted.add(u.CEC_LOG_ADDR_TYPE_PLAYBACK)
        if cfg.enable_arc:
            wanted.add(u.CEC_LOG_ADDR_TYPE_AUDIOSYSTEM)
        watchdog = ClaimWatchdog(wanted)
        if cfg.enable_arc and cfg.enable_pulse and not cfg.dry_run:
            arc_audio = ArcAudio(cfg, port.arc_card)
        core = Core(cfg, adap.transmit, arc_audio)
        if arc_audio:
            core.st.volume = arc_audio.initial_volume()
            core.on_arc_changed.append(arc_audio.on_arc)
            core.on_tv_power_changed.append(arc_audio.on_tv_power)
            arc_audio.start()
        elif cfg.enable_arc:
            log.info("PulseAudio part off (%s)", "dry run" if cfg.dry_run else "KCAP_ENABLE_PULSE=false")
        if cfg.enable_playback and cfg.enable_kodi:
            duties = KodiDuties(cfg, core)
            duties.start()
        queue: asyncio.Queue = asyncio.Queue()
        adap.start_reader(asyncio.get_running_loop(), queue)
        last_cfg = None
        lost_since: float | None = None
        loop = asyncio.get_running_loop()
        next_self_check = loop.time() + SELF_CHECK_S
        next_rescan = 0.0
        type_names = {u.CEC_LOG_ADDR_TYPE_AUDIOSYSTEM: "Audio System (LA 5)", u.CEC_LOG_ADDR_TYPE_PLAYBACK: "Playback"}

        def read_las():
            la = adap.log_addrs()
            return [(la.log_addr[i], la.log_addr_type[i]) for i in range(la.num_log_addrs)
                    if la.log_addr[i] != u.CEC_LOG_ADDR_INVALID]

        while not stop.is_set():
            get = asyncio.ensure_future(queue.get())
            stopper = asyncio.ensure_future(stop.wait())
            done, _ = await asyncio.wait({get, stopper}, timeout=TICK_S, return_when=asyncio.FIRST_COMPLETED)
            stopper.cancel()
            if get not in done:
                get.cancel()
                now = loop.time()
                if now >= next_self_check:
                    next_self_check = now + SELF_CHECK_S
                    pa = adap.phys_addr()
                    watchdog.on_state(pa != u.CEC_PHYS_ADDR_INVALID, {t for _la, t in read_las()}, now)
                if watchdog.due(now):
                    names = ", ".join(type_names[t] for t in sorted(watchdog.missing))
                    log.warning("no %s on a valid PA (the kernel gave up claiming: a timed-out poll during a TV "
                                "power-on, or another device holds it): re-claiming, attempt %d",
                                names, watchdog.attempts)
                    last_cfg = None
                    claim()
                # Auto mode: our sink went away for a while and another port has one now -> move.
                if lost_since is not None and cfg.hdmi_port == "auto" and not cfg.cec_device and now >= next_rescan:
                    next_rescan = now + RESCAN_S
                    if now - lost_since > RESCAN_S:
                        others = [p for p in list_ports(get_pa=read_pa)
                                  if p.cec_device != port.cec_device and p.phys_addr not in (None, 0xFFFF)
                                  and (p.arc_card or not cfg.enable_arc)]
                        if len(others) == 1:
                            log.info("sink moved to %s", others[0])
                            raise Reselect()
                continue
            item = get.result()
            if isinstance(item, Exception):
                raise item
            if isinstance(item, Msg):
                await core.handle(item)
            elif isinstance(item, StateChange):
                las = read_las()
                pa_valid = item.phys_addr != u.CEC_PHYS_ADDR_INVALID
                watchdog.on_state(pa_valid, {t for _la, t in las}, loop.time())
                log.info("state change: pa %s, la mask 0x%04x%s, claimed %s", pa_str(item.phys_addr),
                         item.log_addr_mask, " (initial)" if item.initial else "", las or "none")
                configured = item.phys_addr != u.CEC_PHYS_ADDR_INVALID and las and item.log_addr_mask
                key = (item.phys_addr, tuple(las)) if configured else None
                if key == last_cfg:
                    continue
                last_cfg = key
                if configured:
                    lost_since = None
                    if watchdog.missing:
                        log.error("could not claim %s: another device on the bus holds it (a second audio "
                                  "system, or a leftover cec-ctl configuration on another HDMI device); "
                                  "will retry", ", ".join(type_names[t] for t in sorted(watchdog.missing)))
                    core.on_configured(item.phys_addr, las)
                else:
                    if item.phys_addr == u.CEC_PHYS_ADDR_INVALID:
                        lost_since = loop.time()
                    core.on_unconfigured(item.phys_addr)
            elif isinstance(item, LostMsgs):
                log.warning("kernel dropped %d CEC messages (we were too slow)", item.count)
    finally:
        if duties:
            await duties.close()
        if arc_audio:
            await arc_audio.close()
        log.info("releasing %s", port.cec_device)
        adap.close(clear=True)  # LAs are claimed in dry-run too: always release them


async def amain(cfg: Config) -> int:
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        loop.add_signal_handler(sig, stop.set)
    while not stop.is_set():
        try:
            port = await wait_for_port(cfg, stop)
            if port is None:
                break
            await run_port(cfg, port, stop)
        except Reselect:
            continue
        except SelectionError as e:
            log.error("%s", e)
            return 2
    log.info("bye")
    return 0


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="kodi-cec-arc-pulse", description=__doc__)
    ap.add_argument("--dry-run", action="store_true",
                    help="claim the logical addresses but transmit nothing; log what would be sent (= KCAP_DRY_RUN)")
    ap.add_argument("--log-level", help="DEBUG/INFO/WARNING (= KCAP_LOG_LEVEL)")
    ap.add_argument("--list-ports", action="store_true", help="show the HDMI ports / CEC adapters / ARC cards and exit")
    args = ap.parse_args(argv)

    try:
        cfg = Config.from_env()
    except ValueError as e:
        print(f"configuration error: {e}", file=sys.stderr)
        sys.exit(2)
    if args.dry_run:
        cfg.dry_run = True
    if args.log_level:
        cfg.log_level = args.log_level
    logging.basicConfig(
        level=getattr(logging, cfg.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)-7s %(name)-7s %(message)s",
        stream=sys.stdout,
    )
    if args.list_ports:
        for p in list_ports(get_pa=read_pa):
            print(p)
        return
    log.info("kodi-cec-arc-pulse starting%s", " (DRY RUN: nothing is transmitted)" if cfg.dry_run else "")
    for line in cfg.as_log_lines():
        log.info("  %s", line)
    sys.exit(asyncio.run(amain(cfg)))

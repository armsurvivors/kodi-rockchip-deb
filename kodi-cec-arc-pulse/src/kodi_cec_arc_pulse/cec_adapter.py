"""One /dev/cecN adapter: exclusive mode, logical addresses, transmit, and a reader thread.

The reader thread poll()s the fd (POLLIN = message, POLLPRI = event; asyncio's add_reader
can't wait for POLLPRI) and hands everything to the asyncio loop. Transmits are blocking
ioctls, serialised in a single worker thread so the loop never blocks on the CEC bus.
"""

import asyncio
import concurrent.futures
import ctypes
import errno
import fcntl
import logging
import os
import select
import threading
from dataclasses import dataclass

from . import cec_uapi as u
from .cec_msgs import Msg

log = logging.getLogger("cec")


@dataclass
class StateChange:
    phys_addr: int
    log_addr_mask: int
    initial: bool


@dataclass
class LostMsgs:
    count: int


class CecAdapter:
    def __init__(self, path: str):
        self.path = path
        self.fd = os.open(path, os.O_RDWR)
        self._tx_pool = concurrent.futures.ThreadPoolExecutor(1, thread_name_prefix="cec-tx")
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    # --- queries -------------------------------------------------------------

    def caps(self) -> u.CecCaps:
        c = u.CecCaps()
        fcntl.ioctl(self.fd, u.CEC_ADAP_G_CAPS, c)
        return c

    def phys_addr(self) -> int:
        buf = ctypes.c_uint16()
        fcntl.ioctl(self.fd, u.CEC_ADAP_G_PHYS_ADDR, buf)
        return buf.value

    def log_addrs(self) -> u.CecLogAddrs:
        la = u.CecLogAddrs()
        fcntl.ioctl(self.fd, u.CEC_ADAP_G_LOG_ADDRS, la)
        return la

    # --- setup ---------------------------------------------------------------

    def set_exclusive(self) -> None:
        mode = ctypes.c_uint32(u.CEC_MODE_EXCL_INITIATOR | u.CEC_MODE_EXCL_FOLLOWER)
        fcntl.ioctl(self.fd, u.CEC_S_MODE, mode)

    def clear_log_addrs(self) -> None:
        la = u.CecLogAddrs()
        la.num_log_addrs = 0
        fcntl.ioctl(self.fd, u.CEC_ADAP_S_LOG_ADDRS, la)

    def configure(self, *, playback: bool, audio: bool, osd_name: str, vendor_id: int, cec_version: str) -> None:
        """Claim Playback and/or Audio System logical addresses (one S_LOG_ADDRS call).

        Non-blocking for the result: the claim finishes asynchronously and arrives as a
        CEC_EVENT_STATE_CHANGE. Any old configuration (eg. a leftover cec-ctl one) is cleared first.
        """
        self.clear_log_addrs()
        la = u.CecLogAddrs()
        la.cec_version = u.CEC_OP_CEC_VERSION_2_0 if cec_version == "2.0" else u.CEC_OP_CEC_VERSION_1_4
        la.vendor_id = vendor_id
        la.flags = 0  # no ALLOW_RC_PASSTHRU: remote keys go through the daemon
        la.osd_name = osd_name.encode("ascii")
        entries = []
        if playback:
            entries.append((u.CEC_LOG_ADDR_TYPE_PLAYBACK, u.CEC_OP_PRIM_DEVTYPE_PLAYBACK, u.CEC_OP_ALL_DEVTYPE_PLAYBACK, 0))
        if audio:
            entries.append(
                (
                    u.CEC_LOG_ADDR_TYPE_AUDIOSYSTEM,
                    u.CEC_OP_PRIM_DEVTYPE_AUDIOSYSTEM,
                    u.CEC_OP_ALL_DEVTYPE_AUDIOSYSTEM,
                    u.CEC_OP_FEAT_DEV_SOURCE_HAS_ARC_RX,
                )
            )
        la.num_log_addrs = len(entries)
        for i, (la_type, prim, all_types, dev_features) in enumerate(entries):
            la.log_addr_type[i] = la_type
            la.primary_device_type[i] = prim
            la.all_device_types[i] = all_types
            # features: RC profile byte, then device features byte (no extension bits)
            la.features[i][0] = u.CEC_OP_FEAT_RC_TV_PROFILE_NONE
            la.features[i][1] = dev_features
        fcntl.ioctl(self.fd, u.CEC_ADAP_S_LOG_ADDRS, la)

    # --- transmit ------------------------------------------------------------

    def _transmit_sync(self, m: Msg, timeout_ms: int) -> Msg:
        c = u.CecMsg()
        data = m.to_bytes()
        c.len = len(data)
        for i, b in enumerate(data):
            c.msg[i] = b
        c.reply = m.reply
        c.timeout = timeout_ms if m.reply else 0
        try:
            fcntl.ioctl(self.fd, u.CEC_TRANSMIT, c)
        except OSError as e:
            # ENONET: adapter not configured (no PA / LAs being claimed); EINVAL: bad initiator
            log.warning("transmit %s failed: %s", m, errno.errorcode.get(e.errno, e.errno))
            return Msg(m.initiator, m.destination, m.opcode, m.operands, tx_status=0, extra={"errno": e.errno})
        out = Msg(m.initiator, m.destination, m.opcode, m.operands, tx_status=c.tx_status)
        if m.reply and c.rx_status:
            out.extra["rx_status"] = c.rx_status
            if c.rx_status & u.CEC_RX_STATUS_OK:
                out.extra["reply"] = Msg.from_bytes(bytes(c.msg[: c.len]), rx_ts=c.rx_ts)
        return out

    async def transmit(self, m: Msg, timeout_ms: int = 1000) -> Msg:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._tx_pool, self._transmit_sync, m, timeout_ms)

    # --- receive -------------------------------------------------------------

    def start_reader(self, loop: asyncio.AbstractEventLoop, queue: asyncio.Queue) -> None:
        def put(item):
            loop.call_soon_threadsafe(queue.put_nowait, item)

        def run():
            p = select.poll()
            p.register(self.fd, select.POLLIN | select.POLLPRI)
            while not self._stop.is_set():
                try:
                    ready = p.poll(500)
                except InterruptedError:
                    continue
                try:
                    for _fd, ev in ready:
                        if ev & select.POLLPRI:
                            for item in self._drain_events():
                                put(item)
                        if ev & select.POLLIN:
                            for item in self._drain_msgs():
                                put(item)
                        if ev & (select.POLLERR | select.POLLHUP | select.POLLNVAL):
                            raise OSError(f"{self.path}: poll error 0x{ev:x}")
                except OSError as e:
                    put(e)  # the daemon treats it as fatal
                    return

        self._thread = threading.Thread(target=run, name="cec-rx", daemon=True)
        self._thread.start()

    def _drain_events(self):
        # DQEVENT never blocks on an empty queue when called right after POLLPRI; stop on EAGAIN anyway.
        for _ in range(64):
            ev = u.CecEvent()
            try:
                fcntl.ioctl(self.fd, u.CEC_DQEVENT, ev)
            except OSError as e:
                if e.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                    return
                raise
            if ev.event == u.CEC_EVENT_STATE_CHANGE:
                yield StateChange(
                    ev.state_change.phys_addr,
                    ev.state_change.log_addr_mask,
                    bool(ev.flags & u.CEC_EVENT_FL_INITIAL_STATE),
                )
            elif ev.event == u.CEC_EVENT_LOST_MSGS:
                yield LostMsgs(ev.lost_msgs.lost_msgs)
            # Only one event can be dequeued per POLLPRI safely on a blocking fd: check again via poll.
            return

    def _drain_msgs(self):
        c = u.CecMsg()
        c.timeout = 1  # ms; the message is already queued (POLLIN)
        try:
            fcntl.ioctl(self.fd, u.CEC_RECEIVE, c)
        except OSError as e:
            if e.errno in (errno.EAGAIN, errno.ETIMEDOUT):
                return
            raise
        if c.len:
            yield Msg.from_bytes(bytes(c.msg[: c.len]), rx_status=c.rx_status, rx_ts=c.rx_ts)

    # --- teardown ------------------------------------------------------------

    def close(self, clear: bool = True) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(2)
        self._tx_pool.shutdown(wait=True, cancel_futures=True)
        if clear:
            try:
                self.clear_log_addrs()
            except OSError as e:
                log.warning("clearing logical addresses: %s", e)
        os.close(self.fd)

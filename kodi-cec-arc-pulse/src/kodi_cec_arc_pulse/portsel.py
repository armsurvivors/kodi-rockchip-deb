"""Pick the HDMI TX port: CEC adapter + ARC ALSA card of the same port.

/dev/cecN -> /sys/dev/char/<maj>:<min> -> /sys/devices/platform/<addr>.hdmi/cecN -> port N
(by the HDMI controller's address). The ARC card id is `rockchiphdmi<N>ar` (DT naming convention).
"""

import glob
import logging
import os
import re
from collections.abc import Callable
from dataclasses import dataclass

log = logging.getLogger("portsel")

# HDMI TX controller base address -> port number
HDMI_CONTROLLERS = {
    "fde80000.hdmi": 0,  # RK3588 HDMI TX0
    "fdea0000.hdmi": 1,  # RK3588 HDMI TX1
}


@dataclass
class Port:
    port: int | None
    cec_device: str
    arc_card: str | None
    phys_addr: int | None = None

    def __str__(self) -> str:
        pa = "?" if self.phys_addr is None else f"0x{self.phys_addr:04x}"
        return f"port {self.port}: {self.cec_device} card {self.arc_card} pa {pa}"


def cec_port(dev: str, sysfs_root: str = "/sys") -> int | None:
    st = os.stat(dev)
    major, minor = os.major(st.st_rdev), os.minor(st.st_rdev)
    target = os.path.realpath(f"{sysfs_root}/dev/char/{major}:{minor}")
    for comp in target.split("/"):
        if comp in HDMI_CONTROLLERS:
            return HDMI_CONTROLLERS[comp]
    return None


def alsa_card_ids(proc_root: str = "/proc") -> set[str]:
    ids = set()
    for p in glob.glob(f"{proc_root}/asound/card*/id"):
        try:
            with open(p) as f:
                ids.add(f.read().strip())
        except OSError:
            pass
    return ids


def arc_card_for_port(port: int) -> str:
    return f"rockchiphdmi{port}ar"


def _devnum(path: str) -> int:
    m = re.search(r"(\d+)$", path)
    return int(m.group(1)) if m else 0


def list_ports(
    *,
    dev_glob: str = "/dev/cec*",
    sysfs_root: str = "/sys",
    proc_root: str = "/proc",
    get_pa: Callable[[str], int | None],
) -> list[Port]:
    cards = alsa_card_ids(proc_root)
    ports = []
    for dev in sorted(glob.glob(dev_glob), key=_devnum):
        try:
            n = cec_port(dev, sysfs_root)
        except OSError as e:
            log.debug("%s: %s", dev, e)
            continue
        card = arc_card_for_port(n) if n is not None else None
        ports.append(Port(n, dev, card if card in cards else None, get_pa(dev)))
    return ports


class SelectionError(Exception):
    pass


def select_port(
    *,
    hdmi_port: str,
    cec_device: str,
    arc_card: str,
    need_arc: bool,
    get_pa: Callable[[str], int | None],
    dev_glob: str = "/dev/cec*",
    sysfs_root: str = "/sys",
    proc_root: str = "/proc",
) -> Port | None:
    """Return the port to use, None if no candidate is ready yet (retry later).

    Raises SelectionError for configuration problems (ambiguous, or explicit choice missing).
    """
    if cec_device:
        try:
            n = cec_port(cec_device, sysfs_root)
        except OSError as e:
            raise SelectionError(f"KCAP_CEC_DEVICE={cec_device}: {e}") from e
        card = arc_card or (arc_card_for_port(n) if n is not None else None)
        if need_arc and not card:
            raise SelectionError(f"{cec_device}: unknown HDMI port, set KCAP_ARC_ALSA_CARD")
        return Port(n, cec_device, card if need_arc else None, get_pa(cec_device))

    ports = list_ports(dev_glob=dev_glob, sysfs_root=sysfs_root, proc_root=proc_root, get_pa=get_pa)
    for p in ports:
        log.debug("candidate %s", p)

    if hdmi_port != "auto":
        want = int(hdmi_port)
        match = [p for p in ports if p.port == want]
        if not match:
            raise SelectionError(f"KCAP_HDMI_PORT={want}: no CEC adapter on that port ({[str(p) for p in ports]})")
        p = match[0]
        if arc_card:
            p.arc_card = arc_card
        if need_arc and not p.arc_card:
            raise SelectionError(f"port {want}: no ALSA card {arc_card_for_port(want)} (DT ARC opt-in missing?)")
        if p.phys_addr in (None, 0xFFFF):
            return None  # wait for a sink
        return p

    cands = [p for p in ports if p.port is not None]
    if need_arc:
        cands = [p for p in cands if p.arc_card]
    connected = [p for p in cands if p.phys_addr not in (None, 0xFFFF)]
    if len(connected) > 1:
        raise SelectionError(
            "several HDMI ports have a sink connected, set KCAP_HDMI_PORT: " + "; ".join(str(p) for p in connected)
        )
    if not connected:
        if not cands:
            raise SelectionError(
                "no usable CEC adapter" + (" with an ARC ALSA card" if need_arc else "") + f": {[str(p) for p in ports]}"
            )
        return None
    p = connected[0]
    if arc_card:
        p.arc_card = arc_card
    return p

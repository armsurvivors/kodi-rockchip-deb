"""Configuration: environment variables only (KCAP_* = Kodi-Cec-Arc-Pulse)."""

import os
from dataclasses import dataclass, fields


def _bool(v: str) -> bool:
    s = v.strip().lower()
    if s in ("1", "true", "yes", "on"):
        return True
    if s in ("0", "false", "no", "off", ""):
        return False
    raise ValueError(f"not a boolean: {v!r}")


def _int(v: str) -> int:
    return int(v, 0)


@dataclass
class Config:
    # Port / device selection
    hdmi_port: str = "auto"  # auto | 0 | 1 ...
    cec_device: str = ""  # explicit /dev/cecN, overrides hdmi_port
    arc_alsa_card: str = ""  # explicit ALSA card id, eg. rockchiphdmi1ar
    # CEC identity
    osd_name: str = "Kodi"
    vendor_id: int = 0x000C03
    cec_version: str = "2.0"
    tv_la: int = 0
    # Feature switches
    enable_arc: bool = True  # Audio System LA + ARC (+ loopback in phase 2)
    enable_playback: bool = True  # Playback LA + Kodi duties
    # Audio state (phase 2 wires it to PulseAudio)
    volume_step: int = 2
    volume_initial: int = 50
    mute_when_active_source: bool = True
    # PulseAudio (ARC source + loopback; only while ARC is up)
    enable_pulse: bool = True
    pulse_server: str = "unix:/run/pulse/native"
    arc_source_name: str = "tv_arc"
    sink: str = ""  # PA sink name; "" = the server's default sink
    loopback_latency_ms: int = 60
    loopback_delay_ms: int = 1000  # after REPORT_ARC_INITIATED, before loading
    state_file: str = "/run/kodi-cec-arc-pulse/state.json"  # volume persistence; "" = off
    # Kodi (JSON-RPC raw TCP) and its CEC duties
    enable_kodi: bool = True
    kodi_host: str = "127.0.0.1"
    kodi_port: int = 9090
    wake_tv_on_kodi_wake: bool = True  # screensaver/DPMS off, System.OnWake -> TV on + our input
    wake_tv_on_kodi_start: bool = True  # same when Kodi (re)starts while the daemon runs
    active_source_retries: int = 5
    active_source_retry_delay_s: int = 3
    tv_poweron_timeout_s: int = 20
    standby_after_screensaver_min: int = 0  # 0 = never put the TV to standby
    standby_only_if_active_source: bool = True
    forward_keys: bool = True  # TV remote keys to our Playback LA -> Kodi
    # Behaviour
    initiate_arc_on_start: bool = True  # send INITIATE_ARC at start/reconnect when the TV is on
    dry_run: bool = False
    log_level: str = "INFO"

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> "Config":
        env = os.environ if env is None else env
        cfg = cls()
        for f in fields(cls):
            key = "KCAP_" + f.name.upper()
            if key not in env:
                continue
            raw = env[key]
            if f.type is bool or f.type == "bool":
                val = _bool(raw)
            elif f.type is int or f.type == "int":
                val = _int(raw)
            else:
                val = raw.strip()
            setattr(cfg, f.name, val)
        cfg.validate()
        return cfg

    def validate(self) -> None:
        if len(self.osd_name.encode("ascii")) > 14:
            raise ValueError("KCAP_OSD_NAME: at most 14 ASCII characters")
        if self.cec_version not in ("1.4", "2.0"):
            raise ValueError("KCAP_CEC_VERSION must be 1.4 or 2.0")
        if self.hdmi_port != "auto" and not self.hdmi_port.isdigit():
            raise ValueError("KCAP_HDMI_PORT must be auto or a port number")
        if not (self.enable_arc or self.enable_playback):
            raise ValueError("KCAP_ENABLE_ARC and KCAP_ENABLE_PLAYBACK are both off: nothing to do")
        if not 0 <= self.volume_initial <= 100:
            raise ValueError("KCAP_VOLUME_INITIAL must be 0-100")
        if not 10 <= self.loopback_latency_ms <= 2000:
            raise ValueError("KCAP_LOOPBACK_LATENCY_MS must be 10-2000")
        if not 1 <= self.active_source_retries <= 20:
            raise ValueError("KCAP_ACTIVE_SOURCE_RETRIES must be 1-20")
        if self.standby_after_screensaver_min < 0:
            raise ValueError("KCAP_STANDBY_AFTER_SCREENSAVER_MIN must be >= 0")
        if not 1 <= self.volume_step <= 50:
            raise ValueError("KCAP_VOLUME_STEP must be 1-50")

    def as_log_lines(self) -> list[str]:
        out = []
        for f in fields(self):
            v = getattr(self, f.name)
            if f.name == "vendor_id":
                v = f"0x{v:06x}"
            out.append(f"KCAP_{f.name.upper()}={v}")
        return out

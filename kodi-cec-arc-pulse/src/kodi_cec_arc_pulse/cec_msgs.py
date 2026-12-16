"""CEC messages: opcodes, a small message type, builders and log formatting.

Opcode values from include/uapi/linux/cec.h; builders follow cec-funcs.h.
"""

from dataclasses import dataclass, field

BROADCAST = 15

# Opcodes (only the ones we send, handle or want readable in logs)
FEATURE_ABORT = 0x00
IMAGE_VIEW_ON = 0x04
TEXT_VIEW_ON = 0x0D
STANDBY = 0x36
GIVE_DECK_STATUS = 0x1A
DECK_STATUS = 0x1B
SET_MENU_LANGUAGE = 0x32
DECK_CONTROL = 0x42
PLAY = 0x41
USER_CONTROL_PRESSED = 0x44
USER_CONTROL_RELEASED = 0x45
GIVE_OSD_NAME = 0x46
SET_OSD_NAME = 0x47
SYSTEM_AUDIO_MODE_REQUEST = 0x70
GIVE_AUDIO_STATUS = 0x71
SET_SYSTEM_AUDIO_MODE = 0x72
SET_AUDIO_VOLUME_LEVEL = 0x73
REPORT_AUDIO_STATUS = 0x7A
GIVE_SYSTEM_AUDIO_MODE_STATUS = 0x7D
SYSTEM_AUDIO_MODE_STATUS = 0x7E
ROUTING_CHANGE = 0x80
ROUTING_INFORMATION = 0x81
ACTIVE_SOURCE = 0x82
GIVE_PHYSICAL_ADDR = 0x83
REPORT_PHYSICAL_ADDR = 0x84
REQUEST_ACTIVE_SOURCE = 0x85
SET_STREAM_PATH = 0x86
DEVICE_VENDOR_ID = 0x87
VENDOR_COMMAND = 0x89
VENDOR_REMOTE_BUTTON_DOWN = 0x8A
VENDOR_REMOTE_BUTTON_UP = 0x8B
GIVE_DEVICE_VENDOR_ID = 0x8C
MENU_REQUEST = 0x8D
MENU_STATUS = 0x8E
GIVE_DEVICE_POWER_STATUS = 0x8F
REPORT_POWER_STATUS = 0x90
GET_MENU_LANGUAGE = 0x91
INACTIVE_SOURCE = 0x9D
CEC_VERSION = 0x9E
GET_CEC_VERSION = 0x9F
VENDOR_COMMAND_WITH_ID = 0xA0
REPORT_SHORT_AUDIO_DESCRIPTOR = 0xA3
REQUEST_SHORT_AUDIO_DESCRIPTOR = 0xA4
GIVE_FEATURES = 0xA5
REPORT_FEATURES = 0xA6
REQUEST_CURRENT_LATENCY = 0xA7
REPORT_CURRENT_LATENCY = 0xA8
INITIATE_ARC = 0xC0
REPORT_ARC_INITIATED = 0xC1
REPORT_ARC_TERMINATED = 0xC2
REQUEST_ARC_INITIATION = 0xC3
REQUEST_ARC_TERMINATION = 0xC4
TERMINATE_ARC = 0xC5
CDC_MESSAGE = 0xF8
ABORT = 0xFF

OPCODE_NAMES = {v: k for k, v in dict(globals()).items() if k.isupper() and isinstance(v, int) and k != "BROADCAST"}

# Operands
ABORT_UNRECOGNIZED_OP = 0
ABORT_INCORRECT_MODE = 1
ABORT_NO_SOURCE = 2
ABORT_INVALID_OP = 3
ABORT_REFUSED = 4
ABORT_UNDETERMINED = 5

POWER_ON = 0
POWER_STANDBY = 1
POWER_TO_ON = 2
POWER_TO_STANDBY = 3
POWER_NAMES = {0: "on", 1: "standby", 2: "to-on", 3: "to-standby"}

SYS_AUD_OFF = 0
SYS_AUD_ON = 1

DECK_INFO_PLAY = 0x11
DECK_INFO_STILL = 0x14
DECK_INFO_STOP = 0x1A

MENU_STATE_ACTIVATED = 0x00

# User control (UI command) codes we treat specially
UI_VOLUME_UP = 0x41
UI_VOLUME_DOWN = 0x42
UI_MUTE = 0x43
UI_MUTE_FUNCTION = 0x65
UI_RESTORE_VOLUME_FUNCTION = 0x66

# Short Audio Descriptor format codes (CTA-861)
SAD_FMT_LPCM = 1
AUDIO_FORMAT_NAMES = {
    1: "LPCM", 2: "AC-3", 3: "MPEG1", 4: "MP3", 5: "MPEG2", 6: "AAC-LC", 7: "DTS",
    8: "ATRAC", 9: "DSD", 10: "E-AC-3", 11: "DTS-HD", 12: "MAT", 13: "DST", 14: "WMA-Pro",
}

LA_NAMES = {
    0: "TV", 1: "Rec1", 2: "Rec2", 3: "Tuner1", 4: "Playback1", 5: "Audio", 6: "Tuner2",
    7: "Tuner3", 8: "Playback2", 9: "Rec3", 10: "Tuner4", 11: "Playback3", 12: "Backup1",
    13: "Backup2", 14: "Specific", 15: "Bcast",
}


def pa_str(pa: int) -> str:
    if pa == 0xFFFF:
        return "f.f.f.f"
    return f"{pa >> 12 & 0xF}.{pa >> 8 & 0xF}.{pa >> 4 & 0xF}.{pa & 0xF}"


def opcode_name(op: int) -> str:
    return OPCODE_NAMES.get(op, f"0x{op:02x}")


@dataclass
class Msg:
    """One CEC frame. `operands` excludes the header byte and the opcode."""

    initiator: int
    destination: int
    opcode: int | None = None  # None = poll message (header only)
    operands: bytes = b""
    reply: int = 0  # wait for this opcode as reply (CEC_TRANSMIT), 0 = no
    rx_status: int = 0
    tx_status: int = 0
    rx_ts: int = 0
    extra: dict = field(default_factory=dict)

    @property
    def is_broadcast(self) -> bool:
        return self.destination == BROADCAST

    def to_bytes(self) -> bytes:
        b = bytes([(self.initiator & 0xF) << 4 | (self.destination & 0xF)])
        if self.opcode is not None:
            b += bytes([self.opcode]) + self.operands
        return b

    @classmethod
    def from_bytes(cls, data: bytes, **kw) -> "Msg":
        if not data:
            raise ValueError("empty CEC message")
        hdr = data[0]
        opcode = data[1] if len(data) > 1 else None
        return cls(hdr >> 4, hdr & 0xF, opcode, bytes(data[2:]), **kw)

    def pa_operand(self, offset: int = 0) -> int | None:
        if len(self.operands) < offset + 2:
            return None
        return self.operands[offset] << 8 | self.operands[offset + 1]

    def __str__(self) -> str:
        src = f"{self.initiator}({LA_NAMES[self.initiator]})"
        dst = f"{self.destination}({LA_NAMES[self.destination]})"
        if self.opcode is None:
            return f"{src} -> {dst}: POLL"
        s = f"{src} -> {dst}: {opcode_name(self.opcode)}"
        detail = describe_operands(self)
        if detail:
            s += f" [{detail}]"
        elif self.operands:
            s += " " + self.operands.hex(":")
        return s


def describe_operands(m: Msg) -> str:
    op, o = m.opcode, m.operands
    try:
        if op in (ACTIVE_SOURCE, SET_STREAM_PATH, ROUTING_INFORMATION, INACTIVE_SOURCE):
            return pa_str(m.pa_operand())
        if op == ROUTING_CHANGE:
            return f"{pa_str(m.pa_operand(0))} -> {pa_str(m.pa_operand(2))}"
        if op == REPORT_PHYSICAL_ADDR:
            return f"{pa_str(m.pa_operand())} type {o[2]}"
        if op == SYSTEM_AUDIO_MODE_REQUEST:
            return pa_str(m.pa_operand()) if len(o) >= 2 else "no operand (off)"
        if op in (SET_SYSTEM_AUDIO_MODE, SYSTEM_AUDIO_MODE_STATUS):
            return "on" if o[0] else "off"
        if op == REPORT_POWER_STATUS:
            return POWER_NAMES.get(o[0], hex(o[0]))
        if op == FEATURE_ABORT:
            return f"{opcode_name(o[0])} reason {o[1]}"
        if op == REQUEST_SHORT_AUDIO_DESCRIPTOR:
            return ",".join(
                (AUDIO_FORMAT_NAMES.get(b & 0x3F, str(b & 0x3F)) if b >> 6 == 0 else f"ext{b & 0x3F}") for b in o
            )
        if op == REPORT_SHORT_AUDIO_DESCRIPTOR:
            return " ".join(o[i : i + 3].hex() for i in range(0, len(o), 3))
        if op == REPORT_AUDIO_STATUS:
            return f"vol {o[0] & 0x7F}{' muted' if o[0] & 0x80 else ''}"
        if op == USER_CONTROL_PRESSED:
            return f"ui 0x{o[0]:02x}"
        if op == SET_OSD_NAME:
            return repr(o.decode("ascii", "replace"))
        if op == DEVICE_VENDOR_ID:
            return f"0x{int.from_bytes(o[:3], 'big'):06x}"
    except (IndexError, TypeError):
        return ""
    return ""


# --- builders -----------------------------------------------------------------

def reply_to(m: Msg, me: int, opcode: int, operands: bytes = b"") -> Msg:
    return Msg(me, m.initiator, opcode, operands)


def feature_abort(m: Msg, me: int, reason: int = ABORT_UNRECOGNIZED_OP) -> Msg:
    return reply_to(m, me, FEATURE_ABORT, bytes([m.opcode, reason]))


def pa_bytes(pa: int) -> bytes:
    return bytes([pa >> 8 & 0xFF, pa & 0xFF])


def report_power_status(m: Msg, me: int, status: int = POWER_ON) -> Msg:
    return reply_to(m, me, REPORT_POWER_STATUS, bytes([status]))


def active_source(me: int, pa: int) -> Msg:
    return Msg(me, BROADCAST, ACTIVE_SOURCE, pa_bytes(pa))


def set_system_audio_mode(me: int, on: bool) -> Msg:
    return Msg(me, BROADCAST, SET_SYSTEM_AUDIO_MODE, bytes([SYS_AUD_ON if on else SYS_AUD_OFF]))


def audio_status_byte(volume: int, mute: bool) -> int:
    volume = max(0, min(100, volume))
    return (0x80 if mute else 0) | volume


def sad_lpcm_2ch() -> bytes:
    """LPCM, 2 channels, 32/44.1/48 kHz, 16/20/24 bit (cec-follower sad_encode())."""
    b1 = (2 - 1) & 0x07 | (SAD_FMT_LPCM & 0x0F) << 3
    b2 = 0x07  # 32k | 44.1k | 48k
    b3 = 0x07  # 16 | 20 | 24 bit
    return bytes([b1, b2, b3])


def parse_sad_request(m: Msg) -> list[tuple[int, int]]:
    """[(audio_format_id, audio_format_code)] from REQUEST_SHORT_AUDIO_DESCRIPTOR."""
    return [(b >> 6, b & 0x3F) for b in m.operands[:4]]

import ctypes

from kodi_cec_arc_pulse import cec_msgs as c
from kodi_cec_arc_pulse import cec_uapi as u
from kodi_cec_arc_pulse.cec_msgs import Msg

# Checked against include/uapi/linux/cec.h with a C program (gcc, arm64), 2026-12-16.
C_SIZES = {"CecMsg": 56, "CecLogAddrs": 92, "CecCaps": 76, "CecEvent": 80}
C_IOCTLS = {
    "CEC_ADAP_G_CAPS": 0xC04C6100,
    "CEC_ADAP_G_PHYS_ADDR": 0x80026101,
    "CEC_ADAP_G_LOG_ADDRS": 0x805C6103,
    "CEC_ADAP_S_LOG_ADDRS": 0xC05C6104,
    "CEC_TRANSMIT": 0xC0386105,
    "CEC_RECEIVE": 0xC0386106,
    "CEC_DQEVENT": 0xC0506107,
    "CEC_G_MODE": 0x80046108,
    "CEC_S_MODE": 0x40046109,
}


def test_struct_sizes():
    for name, size in C_SIZES.items():
        assert ctypes.sizeof(getattr(u, name)) == size, name


def test_ioctl_numbers():
    for name, val in C_IOCTLS.items():
        assert getattr(u, name) == val, name


def test_msg_roundtrip():
    m = Msg(4, 15, c.ACTIVE_SOURCE, bytes([0x30, 0x00]))
    b = m.to_bytes()
    assert b == bytes([0x4F, 0x82, 0x30, 0x00])
    m2 = Msg.from_bytes(b)
    assert (m2.initiator, m2.destination, m2.opcode, m2.operands) == (4, 15, c.ACTIVE_SOURCE, b"\x30\x00")
    assert m2.pa_operand() == 0x3000
    assert "3.0.0.0" in str(m2)


def test_poll_msg():
    m = Msg.from_bytes(bytes([0x05]))
    assert m.opcode is None and "POLL" in str(m)


def test_sad_lpcm():
    # LPCM (1<<3) | 2ch-1, 32/44.1/48 kHz, 16/20/24 bit
    assert c.sad_lpcm_2ch() == bytes([0x09, 0x07, 0x07])


def test_audio_status_byte():
    assert c.audio_status_byte(50, False) == 50
    assert c.audio_status_byte(50, True) == 0x80 | 50
    assert c.audio_status_byte(150, False) == 100


def test_describe_sad_request():
    # what the TCL TV asked: AC-3, AAC-LC, DTS, E-AC-3
    m = Msg(0, 5, c.REQUEST_SHORT_AUDIO_DESCRIPTOR, bytes([2, 6, 7, 10]))
    assert "AC-3,AAC-LC,DTS,E-AC-3" in str(m)
    assert c.parse_sad_request(m) == [(0, 2), (0, 6), (0, 7), (0, 10)]

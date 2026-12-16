import asyncio

import pytest

from kodi_cec_arc_pulse import cec_msgs as c
from kodi_cec_arc_pulse import cec_uapi as u
from kodi_cec_arc_pulse.cec_msgs import Msg
from kodi_cec_arc_pulse.config import Config
from kodi_cec_arc_pulse.core import Core

OUR_PA = 0x3000


class FakeBus:
    def __init__(self, tv_power=c.POWER_ON):
        self.sent: list[Msg] = []
        self.tv_power = tv_power

    async def transmit(self, m: Msg) -> Msg:
        self.sent.append(m)
        if m.opcode == c.GIVE_DEVICE_POWER_STATUS and m.destination == 0 and self.tv_power is not None:
            # the TV's answer arrives later through the rx path
            reply = Msg(0, m.initiator, c.REPORT_POWER_STATUS, bytes([self.tv_power]))
            asyncio.get_running_loop().call_soon(lambda: asyncio.ensure_future(self.core.handle(reply)))
        return Msg(m.initiator, m.destination, m.opcode, m.operands, tx_status=u.CEC_TX_STATUS_OK)


class FakeAudio:
    def __init__(self):
        self.calls = []

    def apply(self, volume, user_mute, source_mute):
        self.calls.append((volume, user_mute, source_mute))


def make(dry_run=False, tv_power=c.POWER_ON, **kw):
    cfg = Config(dry_run=dry_run, **kw)
    bus = FakeBus(tv_power)
    audio = FakeAudio()
    core = Core(cfg, bus.transmit, audio)
    bus.core = core
    core.st.phys_addr = OUR_PA
    core.st.la_playback = 4
    core.st.la_audio = 5
    return core, bus, audio


def run(coro):
    return asyncio.run(coro)


def sent_ops(bus):
    return [(m.initiator, m.destination, m.opcode, m.operands) for m in bus.sent]


def test_power_status_answered():
    core, bus, _ = make()
    run(core.handle(Msg(0, 5, c.GIVE_DEVICE_POWER_STATUS)))
    assert sent_ops(bus) == [(5, 0, c.REPORT_POWER_STATUS, bytes([c.POWER_ON]))]


def test_arc_initiation_request():
    core, bus, _ = make()
    run(core.handle(Msg(0, 5, c.REQUEST_ARC_INITIATION)))
    assert sent_ops(bus) == [(5, 0, c.INITIATE_ARC, b"")]
    assert core.st.arc == "initiating"
    run(core.handle(Msg(0, 5, c.REPORT_ARC_INITIATED)))
    assert core.st.arc == "initiated"
    assert len(bus.sent) == 1  # no abort for the report


def test_arc_termination_request():
    core, bus, _ = make()
    run(core.handle(Msg(0, 5, c.REQUEST_ARC_TERMINATION)))
    assert sent_ops(bus) == [(5, 0, c.TERMINATE_ARC, b"")]
    run(core.handle(Msg(0, 5, c.REPORT_ARC_TERMINATED)))
    assert core.st.arc == "terminated"


def test_arc_request_to_playback_la_is_aborted():
    core, bus, _ = make()
    run(core.handle(Msg(0, 4, c.REQUEST_ARC_INITIATION)))
    assert sent_ops(bus) == [(4, 0, c.FEATURE_ABORT, bytes([c.REQUEST_ARC_INITIATION, c.ABORT_UNRECOGNIZED_OP]))]


def test_sam_request_on_and_off():
    core, bus, _ = make()
    run(core.handle(Msg(0, 5, c.SYSTEM_AUDIO_MODE_REQUEST, bytes([0x00, 0x00]))))
    assert sent_ops(bus)[-1] == (5, 15, c.SET_SYSTEM_AUDIO_MODE, b"\x01")
    assert core.st.sam
    run(core.handle(Msg(0, 5, c.SYSTEM_AUDIO_MODE_REQUEST)))
    assert sent_ops(bus)[-1] == (5, 15, c.SET_SYSTEM_AUDIO_MODE, b"\x00")
    assert not core.st.sam


def test_sam_status():
    core, bus, _ = make()
    core.st.sam = True
    run(core.handle(Msg(8, 5, c.GIVE_SYSTEM_AUDIO_MODE_STATUS)))
    assert sent_ops(bus) == [(5, 8, c.SYSTEM_AUDIO_MODE_STATUS, b"\x01")]


def test_sad_lpcm_only():
    core, bus, _ = make()
    run(core.handle(Msg(0, 5, c.REQUEST_SHORT_AUDIO_DESCRIPTOR, bytes([2, 6, 7, 10]))))
    assert sent_ops(bus) == [(5, 0, c.FEATURE_ABORT, bytes([c.REQUEST_SHORT_AUDIO_DESCRIPTOR, c.ABORT_INVALID_OP]))]
    bus.sent.clear()
    run(core.handle(Msg(0, 5, c.REQUEST_SHORT_AUDIO_DESCRIPTOR, bytes([2, 1]))))
    assert sent_ops(bus) == [(5, 0, c.REPORT_SHORT_AUDIO_DESCRIPTOR, bytes([0x09, 0x07, 0x07]))]


def test_volume_keys_to_audio_la():
    core, bus, audio = make(volume_initial=50, volume_step=2)
    run(core.handle(Msg(0, 5, c.USER_CONTROL_PRESSED, bytes([c.UI_VOLUME_UP]))))
    assert core.st.volume == 52
    assert sent_ops(bus) == [(5, 0, c.REPORT_AUDIO_STATUS, bytes([52]))]
    run(core.handle(Msg(0, 5, c.USER_CONTROL_PRESSED, bytes([c.UI_MUTE]))))
    assert core.st.user_mute
    assert sent_ops(bus)[-1] == (5, 0, c.REPORT_AUDIO_STATUS, bytes([0x80 | 52]))
    run(core.handle(Msg(0, 5, c.USER_CONTROL_RELEASED)))
    assert len(bus.sent) == 2  # no abort for RELEASED
    assert audio.calls[-1] == (52, True, False)


def test_keys_to_playback_forwarded():
    core, bus, _ = make()
    got = []
    core.on_user_key = lambda ui, pressed: got.append((ui, pressed))
    run(core.handle(Msg(0, 4, c.USER_CONTROL_PRESSED, bytes([0x01]))))
    run(core.handle(Msg(0, 4, c.USER_CONTROL_RELEASED)))
    assert got == [(0x01, True), (-1, False)]
    assert bus.sent == []


def test_active_source_mute():
    core, bus, audio = make()
    run(core.handle(Msg(0, 15, c.SET_STREAM_PATH, bytes([0x30, 0x00]))))  # TV selects our input
    assert core.st.we_are_active and audio.calls[-1][2] is True
    assert sent_ops(bus) == [(4, 15, c.ACTIVE_SOURCE, bytes([0x30, 0x00]))]
    bus.sent.clear()
    run(core.handle(Msg(8, 15, c.ACTIVE_SOURCE, bytes([0x10, 0x00]))))  # Fire TV
    assert not core.st.we_are_active and audio.calls[-1][2] is False
    assert bus.sent == []  # broadcasts never answered with an abort


def test_set_stream_path_to_us():
    core, bus, _ = make()
    run(core.handle(Msg(0, 15, c.SET_STREAM_PATH, bytes([0x30, 0x00]))))
    assert sent_ops(bus) == [(4, 15, c.ACTIVE_SOURCE, bytes([0x30, 0x00]))]
    assert core.st.we_are_active


def test_request_active_source_only_when_active():
    core, bus, _ = make()
    run(core.handle(Msg(0, 15, c.REQUEST_ACTIVE_SOURCE)))
    assert bus.sent == []
    core.st.active_pa = OUR_PA
    run(core.handle(Msg(0, 15, c.REQUEST_ACTIVE_SOURCE)))
    assert sent_ops(bus) == [(4, 15, c.ACTIVE_SOURCE, bytes([0x30, 0x00]))]


def test_standby_not_aborted():
    core, bus, _ = make()
    run(core.handle(Msg(0, 15, c.STANDBY)))
    run(core.handle(Msg(0, 5, c.STANDBY)))
    assert bus.sent == []
    assert core.st.tv_power == c.POWER_STANDBY


def test_unknown_directed_aborted_broadcast_not():
    core, bus, _ = make()
    run(core.handle(Msg(0, 4, 0x89, b"\x01")))  # VENDOR_COMMAND
    assert sent_ops(bus) == [(4, 0, c.FEATURE_ABORT, bytes([0x89, c.ABORT_UNRECOGNIZED_OP]))]
    bus.sent.clear()
    run(core.handle(Msg(0, 15, 0xA0, b"\x00\x00\x00")))  # VENDOR_COMMAND_WITH_ID broadcast
    assert bus.sent == []


def test_not_for_us_ignored():
    core, bus, _ = make()
    run(core.handle(Msg(0, 8, c.GIVE_DEVICE_POWER_STATUS)))
    assert bus.sent == []


def test_startup_initiates_arc_when_tv_on():
    core, bus, _ = make(tv_power=c.POWER_ON)
    run(core.startup_sequence())
    ops = [m.opcode for m in bus.sent]
    assert ops == [c.GIVE_DEVICE_POWER_STATUS, c.REQUEST_ACTIVE_SOURCE, c.INITIATE_ARC]


def test_startup_tv_silent():
    core, bus, _ = make(tv_power=None)
    run(core.startup_sequence())
    assert [m.opcode for m in bus.sent] == [c.GIVE_DEVICE_POWER_STATUS, c.REQUEST_ACTIVE_SOURCE]


def test_startup_no_arc_when_tv_standby():
    core, bus, _ = make(tv_power=c.POWER_STANDBY)
    run(core.startup_sequence())
    assert [m.opcode for m in bus.sent] == [c.GIVE_DEVICE_POWER_STATUS, c.REQUEST_ACTIVE_SOURCE]


def test_dry_run_sends_nothing():
    core, bus, _ = make(dry_run=True)
    for m in (
        Msg(0, 5, c.GIVE_DEVICE_POWER_STATUS),
        Msg(0, 5, c.REQUEST_ARC_INITIATION),
        Msg(0, 5, c.SYSTEM_AUDIO_MODE_REQUEST, b"\x00\x00"),
        Msg(0, 4, 0x89),
    ):
        run(core.handle(m))
    run(core.startup_sequence())
    assert bus.sent == []


def test_sam_pingpong_warning(caplog):
    core, bus, _ = make()
    with caplog.at_level("ERROR"):
        for i in range(8):
            run(core.handle(Msg(0, 5, c.SYSTEM_AUDIO_MODE_REQUEST, b"\x00\x00" if i % 2 == 0 else b"")))
    assert "ping-pong" in caplog.text


@pytest.mark.parametrize("env,err", [
    ({"KCAP_OSD_NAME": "x" * 15}, "OSD"),
    ({"KCAP_CEC_VERSION": "1.3"}, "CEC_VERSION"),
    ({"KCAP_HDMI_PORT": "tx1"}, "HDMI_PORT"),
    ({"KCAP_ENABLE_ARC": "false", "KCAP_ENABLE_PLAYBACK": "no"}, "nothing"),
])
def test_config_errors(env, err):
    with pytest.raises(ValueError, match=err):
        Config.from_env(env)


def test_config_parse():
    cfg = Config.from_env({"KCAP_HDMI_PORT": "1", "KCAP_VENDOR_ID": "0x001234", "KCAP_DRY_RUN": "true",
                           "KCAP_VOLUME_STEP": "5"})
    assert (cfg.hdmi_port, cfg.vendor_id, cfg.dry_run, cfg.volume_step) == ("1", 0x1234, True, 5)


def test_tv_power_on_clears_standby_mute_and_ignores_toggle():
    core, bus, audio = make()
    core.st.tv_power = c.POWER_ON
    # standby sequence: the TV mutes us, then goes to standby
    run(core.handle(Msg(0, 5, c.USER_CONTROL_PRESSED, bytes([c.UI_MUTE]))))
    assert core.st.user_mute
    run(core.handle(Msg(0, 15, c.STANDBY)))
    assert core.st.tv_power == c.POWER_STANDBY and core.st.user_mute
    # power-on (seen via its power status)
    run(core.handle(Msg(0, 4, c.REPORT_POWER_STATUS, bytes([c.POWER_ON]))))
    assert not core.st.user_mute and audio.calls[-1][1] is False
    # its usual post-power-on mute toggle is ignored, but answered with our status
    bus.sent.clear()
    run(core.handle(Msg(0, 5, c.USER_CONTROL_PRESSED, bytes([c.UI_MUTE]))))
    assert not core.st.user_mute
    assert sent_ops(bus) == [(5, 0, c.REPORT_AUDIO_STATUS, bytes([core.st.volume]))]
    # volume keys still work in the window
    run(core.handle(Msg(0, 5, c.USER_CONTROL_PRESSED, bytes([c.UI_VOLUME_UP]))))
    assert core.st.volume == 52


def test_arc_request_while_standby_means_power_on():
    core, bus, _ = make()
    core.st.tv_power = c.POWER_STANDBY
    core.st.user_mute = True
    run(core.handle(Msg(0, 5, c.REQUEST_ARC_INITIATION)))
    assert core.st.tv_power == c.POWER_ON and not core.st.user_mute


def test_mute_window_expires(monkeypatch):
    import kodi_cec_arc_pulse.core as coremod
    core, bus, _ = make()
    core.st.tv_power = c.POWER_STANDBY
    run(core.handle(Msg(0, 4, c.REPORT_POWER_STATUS, bytes([c.POWER_ON]))))
    t = coremod.time.monotonic()
    monkeypatch.setattr(coremod.time, "monotonic", lambda: t + coremod.MUTE_IGNORE_AFTER_POWER_ON_S + 1)
    run(core.handle(Msg(0, 5, c.USER_CONTROL_PRESSED, bytes([c.UI_MUTE]))))
    assert core.st.user_mute

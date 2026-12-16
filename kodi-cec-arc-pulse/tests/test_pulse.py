import asyncio
import json
from types import SimpleNamespace as NS

from kodi_cec_arc_pulse import cec_msgs as c
from kodi_cec_arc_pulse.audio import ArcAudio
from kodi_cec_arc_pulse.config import Config
from kodi_cec_arc_pulse.pulse import Persist, PulseLoopback, PulseSettings, alsa_source_args, is_ours, loopback_args

SETTINGS = PulseSettings(server="unix:/x", source_name="tv_arc", sink="", latency_ms=60)


class FakeVol:
    def __init__(self, v, channels=None):
        self.values = list(v) if isinstance(v, list) else [v] * channels


class FakePulse:
    """Just enough of pulsectl.Pulse."""

    def __init__(self):
        self.connected = True
        self.modules = {}  # idx -> NS(name, argument)
        self.sink_inputs = {}  # idx -> NS(owner_module, volume, mute)
        self.next = 10
        self.log = []
        self.fail_load = None

    def server_info(self):
        return NS(default_sink_name="alsa_output.usb", server_version="17.0")

    def module_list(self):
        return [NS(index=i, name=m.name, argument=m.argument) for i, m in self.modules.items()]

    def module_load(self, name, args=""):
        if self.fail_load == name:
            raise RuntimeError("Failed to load module")
        i = self.next
        self.next += 1
        self.modules[i] = NS(name=name, argument=args)
        if name == "module-loopback":
            self.sink_inputs[i + 100] = NS(index=i + 100, owner_module=i, volume=FakeVol(1.0, 2), mute=False)
        self.log.append(("load", name, i))
        return i

    def module_unload(self, i):
        self.modules.pop(i)
        for k in [k for k, si in self.sink_inputs.items() if si.owner_module == i]:
            del self.sink_inputs[k]
        self.log.append(("unload", i))

    def sink_input_list(self):
        return list(self.sink_inputs.values())

    def sink_input_volume_set(self, idx, vol):
        self.sink_inputs[idx].volume = vol
        self.log.append(("vol", idx, vol.values))

    def sink_input_mute(self, idx, mute):
        self.sink_inputs[idx].mute = mute
        self.log.append(("mute", idx, mute))

    def close(self):
        self.connected = False


def run(coro):
    return asyncio.run(coro)


def test_module_args():
    a = alsa_source_args("rockchiphdmi1ar", SETTINGS)
    assert "device=hw:CARD=rockchiphdmi1ar,DEV=0" in a and "format=s24-32le" in a and "source_name=tv_arc" in a
    lb = loopback_args("sinkX", SETTINGS)
    assert "source=tv_arc" in lb and "sink=sinkX" in lb and "latency_msec=60" in lb
    assert is_ours("module-alsa-source", a, "tv_arc") and is_ours("module-loopback", lb, "tv_arc")
    assert not is_ours("module-alsa-card", 'device_id="CODEC"', "tv_arc")


def test_load_apply_unload():
    fake = FakePulse()
    pl = PulseLoopback(SETTINGS, "rockchiphdmi1ar", pulse_factory=lambda: fake)

    async def go():
        await pl.set_audio(40, False)
        await pl.set_loaded(True, "test")
        assert pl.loaded
        src, lb = pl._mods
        assert fake.modules[src].name == "module-alsa-source" and fake.modules[lb].name == "module-loopback"
        assert "sink=alsa_output.usb" in fake.modules[lb].argument
        si = fake.sink_inputs[lb + 100]
        assert si.volume.values == [0.4, 0.4] and si.mute is False
        await pl.set_audio(40, True)
        assert si.mute is True
        await pl.set_loaded(False, "test")
        assert not pl.loaded and fake.modules == {}
        await pl.close()

    run(go())


def test_stale_modules_cleaned_on_connect():
    fake = FakePulse()
    fake.modules[1] = NS(name="module-alsa-source", argument="device=hw:CARD=x,DEV=0 source_name=tv_arc")
    fake.modules[2] = NS(name="module-loopback", argument="source=tv_arc sink=y")
    fake.modules[3] = NS(name="module-alsa-card", argument='device_id="CODEC"')
    pl = PulseLoopback(SETTINGS, "x", pulse_factory=lambda: fake)
    run(pl.ensure())
    assert set(fake.modules) == {3}
    assert [e for e in fake.log if e[0] == "unload"] == [("unload", 2), ("unload", 1)]  # loopback first


def test_failed_loopback_unloads_source():
    fake = FakePulse()
    fake.fail_load = "module-loopback"
    pl = PulseLoopback(SETTINGS, "x", pulse_factory=lambda: fake)
    run(pl.set_loaded(True, "test"))
    assert not pl.loaded and fake.modules == {}


def test_pa_restart_reloads():
    fakes = [FakePulse(), FakePulse()]
    it = iter(fakes)
    pl = PulseLoopback(SETTINGS, "x", pulse_factory=lambda: next(it))

    async def go():
        await pl.set_loaded(True, "test")
        fakes[0].connected = False  # PA died
        await pl.ensure()
        assert pl.loaded and len(fakes[1].modules) == 2

    run(go())


def test_persist(tmp_path):
    p = Persist(str(tmp_path / "sub" / "state.json"))
    assert p.load() is None
    p.save(37)
    assert json.loads((tmp_path / "sub" / "state.json").read_text()) == {"volume": 37}
    assert p.load() == 37
    (tmp_path / "sub" / "state.json").write_text("garbage")
    assert p.load() is None
    assert Persist("").load() is None


def test_arc_audio_policy(tmp_path):
    fake = FakePulse()
    cfg = Config(state_file=str(tmp_path / "s.json"), loopback_delay_ms=10)
    pl = PulseLoopback(SETTINGS, "x", pulse_factory=lambda: fake)
    aa = ArcAudio(cfg, "x", pulse=pl)

    async def go():
        assert aa.initial_volume() == 50
        aa.on_arc("initiating")
        await asyncio.sleep(0.05)
        assert not pl.loaded
        aa.on_arc("initiated")
        await asyncio.sleep(0.1)
        assert pl.loaded
        aa.apply(60, False, True)  # we are the active source
        await asyncio.sleep(0.05)
        si = next(iter(fake.sink_inputs.values()))
        assert si.mute is True and si.volume.values == [0.6, 0.6]
        assert json.loads((tmp_path / "s.json").read_text()) == {"volume": 60}
        aa.on_tv_power(c.POWER_STANDBY)
        await asyncio.sleep(0.05)
        assert not pl.loaded
        aa.on_arc("initiated")
        aa.on_arc("terminated")  # before the delay ran out: no load
        await asyncio.sleep(0.05)
        assert not pl.loaded
        await aa.close()

    run(go())
    aa2 = ArcAudio(cfg, "x", pulse=PulseLoopback(SETTINGS, "x", pulse_factory=FakePulse))
    assert aa2.initial_volume() == 60

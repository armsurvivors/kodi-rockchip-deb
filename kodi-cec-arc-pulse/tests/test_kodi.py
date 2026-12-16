import asyncio
import json

from kodi_cec_arc_pulse import cec_msgs as c
from kodi_cec_arc_pulse import cec_uapi as u
from kodi_cec_arc_pulse.cec_msgs import Msg
from kodi_cec_arc_pulse.config import Config
from kodi_cec_arc_pulse.core import Core
from kodi_cec_arc_pulse.duties import KodiDuties
from kodi_cec_arc_pulse.kodi import KodiClient

OUR_PA = 0x3000


class FakeKodi:
    """A tiny Kodi JSON-RPC TCP server: answers requests, can push notifications."""

    def __init__(self, screensaver=False):
        self.requests = []
        self.writers = []
        self.screensaver = screensaver
        self.server = None

    async def start(self):
        self.server = await asyncio.start_server(self._client, "127.0.0.1", 0)
        return self.server.sockets[0].getsockname()[1]

    async def _client(self, reader, writer):
        self.writers.append(writer)
        dec = json.JSONDecoder()
        buf = ""
        while True:
            data = await reader.read(4096)
            if not data:
                break
            buf += data.decode()
            while buf:
                try:
                    obj, end = dec.raw_decode(buf)
                except json.JSONDecodeError:
                    break
                buf = buf[end:]
                self.requests.append(obj)
                if obj["method"] == "XBMC.GetInfoBooleans":
                    res = {"System.ScreenSaverActive": self.screensaver, "System.DPMSActive": False}
                elif obj["method"] == "Player.GetActivePlayers":
                    res = []
                else:
                    res = "OK"
                # two objects in one write, no separator: like Kodi
                writer.write((json.dumps({"jsonrpc": "2.0", "method": "Other.Noise", "params": {}}) +
                              json.dumps({"jsonrpc": "2.0", "id": obj["id"], "result": res})).encode())
                await writer.drain()

    def notify(self, method):
        msg = json.dumps({"jsonrpc": "2.0", "method": method, "params": {"data": None, "sender": "xbmc"}}).encode()
        for w in self.writers:
            # split in two writes to exercise partial-object buffering
            w.write(msg[:10])
            w.write(msg[10:])

    async def stop(self):
        for w in self.writers:
            w.close()
        self.server.close()
        await self.server.wait_closed()


def test_client_requests_notifications_reconnect():
    async def go():
        fk = FakeKodi()
        port = await fk.start()
        got, conns = [], []
        kc = KodiClient("127.0.0.1", port, lambda m, p: got.append(m), lambda up: conns.append(up), retry_s=0.05)
        kc.start()
        for _ in range(100):
            if kc.connected:
                break
            await asyncio.sleep(0.01)
        assert kc.connected and conns == [True]
        assert await kc.request("Input.ButtonEvent", {"button": "up", "keymap": "R1"}) == "OK"
        fk.notify("GUI.OnScreensaverActivated")
        await asyncio.sleep(0.05)
        assert "GUI.OnScreensaverActivated" in got and "Other.Noise" in got
        await fk.stop()
        for _ in range(100):
            if not kc.connected:
                break
            await asyncio.sleep(0.01)
        assert not kc.connected and conns == [True, False]
        assert await kc.call("Input.Up") is None  # logs, doesn't raise
        await kc.close()

    asyncio.run(go())


# --- duties --------------------------------------------------------------------


class Bus:
    """CEC bus with a scripted TV: answers power polls, optionally routes to us on ACTIVE_SOURCE."""

    def __init__(self, tv_power=c.POWER_ON, tv_routes=True, wake_takes=0):
        self.sent = []
        self.tv_power = tv_power
        self.tv_routes = tv_routes
        self.wake_takes = wake_takes  # power polls answered "to-on" before "on"
        self.core = None

    def _later(self, m):
        asyncio.get_running_loop().call_soon(lambda: asyncio.ensure_future(self.core.handle(m)))

    async def transmit(self, m):
        self.sent.append(m)
        if m.opcode == c.IMAGE_VIEW_ON:
            self.tv_power = c.POWER_TO_ON
        elif m.opcode == c.GIVE_DEVICE_POWER_STATUS:
            if self.tv_power == c.POWER_TO_ON:
                if self.wake_takes <= 0:
                    self.tv_power = c.POWER_ON
                self.wake_takes -= 1
            self._later(Msg(0, m.initiator, c.REPORT_POWER_STATUS, bytes([self.tv_power])))
        elif m.opcode == c.ACTIVE_SOURCE and self.tv_routes:
            self._later(Msg(0, 15, c.ROUTING_CHANGE, bytes([0x10, 0x00, m.operands[0], m.operands[1]])))
        return Msg(m.initiator, m.destination, m.opcode, m.operands, tx_status=u.CEC_TX_STATUS_OK)


class StubKodi:
    def __init__(self):
        self.calls = []
        self.connected = True
        self.connections = 1

    async def call(self, method, params=None):
        self.calls.append((method, params))
        if method == "XBMC.GetInfoBooleans":
            return {"System.ScreenSaverActive": False, "System.DPMSActive": False}
        if method == "Player.GetActivePlayers":
            return []
        return "OK"

    def start(self):
        pass

    async def close(self):
        pass


def make(bus, **kw):
    cfg = Config(active_source_retry_delay_s=1, tv_poweron_timeout_s=3, **kw)
    core = Core(cfg, bus.transmit)
    bus.core = core
    core.st.phys_addr, core.st.la_playback, core.st.la_audio = OUR_PA, 4, 5
    core.st.tv_power = bus.tv_power
    kodi = StubKodi()
    d = KodiDuties(cfg, core, kodi)
    return d, core, kodi


def ops(bus):
    return [m.opcode for m in bus.sent]


def test_wake_from_standby_and_switch():
    async def go():
        bus = Bus(tv_power=c.POWER_STANDBY, wake_takes=1)
        d, core, _ = make(bus)
        d.on_notify("GUI.OnScreensaverDeactivated", {})
        await asyncio.wait_for(d._wake_task, 5)
        o = ops(bus)
        assert o[0] == c.IMAGE_VIEW_ON
        assert o.count(c.GIVE_DEVICE_POWER_STATUS) >= 2
        assert o.count(c.ACTIVE_SOURCE) == 1  # confirmed by the TV's ROUTING_CHANGE
        assert core.st.we_are_active and core.st.tv_power == c.POWER_ON

    asyncio.run(go())


def test_wake_retries_when_tv_ignores():
    async def go():
        bus = Bus(tv_power=c.POWER_ON, tv_routes=False)
        d, core, _ = make(bus, active_source_retries=3)
        d.wake("test")
        await asyncio.wait_for(d._wake_task, 10)
        assert ops(bus) == [c.ACTIVE_SOURCE] * 3  # TV already on: no IMAGE_VIEW_ON

    asyncio.run(go())


def test_wake_disabled():
    async def go():
        bus = Bus()
        d, _, _ = make(bus, wake_tv_on_kodi_wake=False)
        d.on_notify("System.OnWake", {})
        await asyncio.sleep(0.05)
        assert bus.sent == []

    asyncio.run(go())


def test_standby_timer_rules():
    async def go():
        bus = Bus()
        d, core, _ = make(bus)
        core.st.active_pa = 0x1000  # Fire TV on screen
        await d._standby_later(0)
        assert bus.sent == []  # only-if-active-source (default)
        core.st.active_pa = OUR_PA
        await d._standby_later(0)
        assert [(m.destination, m.opcode) for m in bus.sent] == [(0, c.STANDBY)]  # directed, not broadcast

    asyncio.run(go())


def test_standby_timer_start_cancel():
    async def go():
        bus = Bus()
        d, _, _ = make(bus, standby_after_screensaver_min=1)
        d.on_notify("GUI.OnScreensaverActivated", {})
        assert d._standby_task is not None and not d._standby_task.done()
        d.on_notify("GUI.OnScreensaverDeactivated", {})
        await asyncio.sleep(0)
        assert d._standby_task is None
        d._wake_task.cancel()

    asyncio.run(go())


def test_keys_forwarded():
    async def go():
        bus = Bus()
        d, core, kodi = make(bus)
        await core.handle(Msg(0, 4, c.USER_CONTROL_PRESSED, bytes([0x01])))
        await core.handle(Msg(0, 4, c.USER_CONTROL_RELEASED))
        await core.handle(Msg(0, 4, c.USER_CONTROL_PRESSED, bytes([0x40])))  # power: not forwarded
        await core.handle(Msg(0, 4, c.USER_CONTROL_PRESSED, bytes([0x41])))  # volume to LA4: not forwarded
        await asyncio.sleep(0.01)
        assert kodi.calls == [("Input.ButtonEvent", {"button": "up", "keymap": "R1", "holdtime": 0})]
        assert bus.sent == []

    asyncio.run(go())


def test_deck_status_follows_player():
    async def go():
        bus = Bus()
        d, core, _ = make(bus)
        d.on_notify("Player.OnPlay", {})
        await core.handle(Msg(0, 4, c.GIVE_DECK_STATUS, b"\x01"))
        assert bus.sent[-1].operands == bytes([c.DECK_INFO_PLAY])
        d.on_notify("Player.OnPause", {})
        await core.handle(Msg(0, 4, c.GIVE_DECK_STATUS, b"\x01"))
        assert bus.sent[-1].operands == bytes([c.DECK_INFO_STILL])

    asyncio.run(go())


def test_connect_no_wake_on_first_connection_but_after_kodi_restart():
    async def go():
        bus = Bus(tv_routes=True)
        d, core, kodi = make(bus)
        await d.on_connection(True)  # daemon start: first connection
        assert d._wake_task is None
        await d.on_connection(False)
        kodi.connections = 2
        await d.on_connection(True)  # Kodi came back
        assert d._wake_task is not None
        await asyncio.wait_for(d._wake_task, 5)

    asyncio.run(go())

import pytest

from kodi_cec_arc_pulse import portsel
from kodi_cec_arc_pulse.portsel import SelectionError, select_port


@pytest.fixture
def board(tmp_path, monkeypatch):
    """Fake reComputer RK3588: cec0 = TX0, cec1 = TX1, both ARC cards present."""
    dev = tmp_path / "dev"
    dev.mkdir()
    for n in (0, 1):
        (dev / f"cec{n}").touch()
    proc = tmp_path / "proc"
    for i, cid in enumerate(["rockchiphdmi0", "rockchiphdmi1", "rockchiphdmi0ar", "rockchiphdmi1ar", "CODEC"]):
        d = proc / "asound" / f"card{i}"
        d.mkdir(parents=True)
        (d / "id").write_text(cid + "\n")
    monkeypatch.setattr(portsel, "cec_port", lambda d, root="/sys": int(d[-1]))
    pas = {}

    def sel(**kw):
        args = dict(hdmi_port="auto", cec_device="", arc_card="", need_arc=True,
                    get_pa=lambda d: pas.get(d[-4:], 0xFFFF),
                    dev_glob=str(dev / "cec*"), proc_root=str(proc))
        args.update(kw)
        return select_port(**args)

    return sel, pas, proc


def test_auto_picks_connected_port(board):
    sel, pas, _ = board
    pas["cec1"] = 0x3000  # TX0 has no EDID
    p = sel()
    assert p.port == 1 and p.cec_device.endswith("cec1") and p.arc_card == "rockchiphdmi1ar"


def test_auto_waits_without_sink(board):
    sel, _, _ = board
    assert sel() is None


def test_auto_ambiguous(board):
    sel, pas, _ = board
    pas["cec0"] = 0x1000
    pas["cec1"] = 0x3000
    with pytest.raises(SelectionError, match="KCAP_HDMI_PORT"):
        sel()
    assert sel(hdmi_port="0").port == 0


def test_auto_needs_arc_card(board):
    sel, pas, proc = board
    (proc / "asound" / "card3" / "id").write_text("something\n")  # drop rockchiphdmi1ar
    pas["cec1"] = 0x3000
    assert sel() is None  # cec0 is a candidate but has no sink
    assert sel(need_arc=False).port == 1


def test_explicit_port_missing_card(board):
    sel, pas, proc = board
    (proc / "asound" / "card3" / "id").write_text("something\n")
    pas["cec1"] = 0x3000
    with pytest.raises(SelectionError, match="rockchiphdmi1ar"):
        sel(hdmi_port="1")


def test_explicit_device_and_card(board):
    sel, pas, _ = board
    pas["cec1"] = 0x3000
    p = sel(cec_device="/dev/cec1", arc_card="mycard")
    assert p.cec_device == "/dev/cec1" and p.arc_card == "mycard"

import json
import os
import sys
import types
from pathlib import Path

import pytest

from hil_power_bridge import pytest_plugin as P
from hil_power_bridge.core import PowerMap
from hil_power_bridge.from_topology import build, guess_chip
from hil_power_bridge.uart_emulator import (Pms5003Emulator, parse_pms5003_frame,
                                            pms5003_frame, select_mux_route)


# --- plugin install/uninstall with stand-in Brent modules -----------------

class _Cfg:
    def __init__(self, opts, root):
        self.opts, self.rootpath, self.warnings = opts, root, []

    def getoption(self, name):
        if name not in self.opts:
            raise ValueError(name)
        return self.opts[name]

    def issue_config_time_warning(self, w, stacklevel):
        self.warnings.append(str(w))


@pytest.fixture
def brent_stubs(monkeypatch):
    hbu = types.ModuleType("hil_board_utils")
    hbu.list_serial_ports = lambda: [types.SimpleNamespace(device="/dev/ttyACM0", location="1-1.2.3:1.0")]
    hp = types.ModuleType("hil_probe")
    hp.calls = []
    hp.release_dac = lambda *a, **k: hp.calls.append("released")
    monkeypatch.setitem(sys.modules, "hil_board_utils", hbu)
    monkeypatch.setitem(sys.modules, "hil_probe", hp)
    return hbu, hp


def _boards(tmp_path, probes):
    p = tmp_path / "hil-boards.json"
    p.write_text(json.dumps({"board": "qtpy", "location": {"hub": "1-1.2.1", "port": 1}, "probes": probes}))
    return p


def test_plugin_install_patches_and_restores(tmp_path, fake_map, brent_stubs):
    hbu, hp = brent_stubs
    path, _ = fake_map
    pm = PowerMap.load(path)
    pm.defaults["reserved_i2c"] = ["0x20"]
    old_path = os.environ["PATH"]
    old_map_env = os.environ.get("HIL_POWER_MAP")
    orig_release, orig_list = hp.release_dac, hbu.list_serial_ports
    cfg = _Cfg({"boards": str(_boards(tmp_path, {"digital_gpio": {"type": "mcp23017_gpio", "address": "0x20"}})),
                "board": None, "hil_release_dac": "auto", "power_lease": False}, tmp_path)
    P.install(cfg, pm, str(path))
    try:
        assert os.environ["PATH"].split(os.pathsep)[0] == P._STATE.shim_dir
        hp.release_dac()
        assert hp.calls == []                         # no analog_input probe -> skipped
        assert any("0x20" in w for w in cfg.warnings)  # solenoid MCP23017 clash
    finally:
        P.uninstall()
    assert os.environ["PATH"] == old_path
    assert os.environ.get("HIL_POWER_MAP") == old_map_env
    assert hp.release_dac is orig_release and hbu.list_serial_ports is orig_list


def test_plugin_keeps_release_dac_with_analog_probe(tmp_path, fake_map, brent_stubs):
    _, hp = brent_stubs
    path, _ = fake_map
    cfg = _Cfg({"boards": str(_boards(tmp_path, {"analog_input": {"type": "mcp4728_dac", "address": "0x60"}})),
                "board": None, "hil_release_dac": "auto", "power_lease": False}, tmp_path)
    P.install(cfg, PowerMap.load(path), str(path))
    try:
        hp.release_dac()
        assert hp.calls == ["released"]
    finally:
        P.uninstall()


def test_plugin_serial_port_override(tmp_path, brent_stubs):
    hbu, _ = brent_stubs
    tty = tmp_path / "ttyACM7"
    tty.write_text("")
    pm = PowerMap({"backends": {"f": {"type": "fake"}}, "targets": [
        {"id": "p4", "usb_path": "1-1.1", "backend": "f", "serial_port": str(tty)}]})
    cfg = _Cfg({"hil_release_dac": "never", "power_lease": False}, tmp_path)
    P.install(cfg, pm, str(tmp_path / "unused.json"))
    try:
        locs = {p.location for p in hbu.list_serial_ports()}
        assert {"1-1.2.3:1.0", "1-1.1:1.0"} <= locs
        tty.unlink()  # powered off: the synthetic port disappears too
        assert "1-1.1:1.0" not in {p.location for p in hbu.list_serial_ports()}
    finally:
        P.uninstall()


def test_controller_lease_acquire_release():
    seen = []

    class R:
        def __init__(self, body):
            self.body = body

        def read(self):
            return self.body

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def opener(req, timeout=None):
        seen.append((req.get_method(), req.full_url, req.data))
        return R(b'{"id": 42}' if req.get_method() == "POST" else b"")
    lease = P.ControllerLease("mcu-qtpy", base="http://ctl", token="t", opener=opener).acquire()
    lease.release()
    assert seen[0][:2] == ("POST", "http://ctl/v1/leases")
    body = json.loads(seen[0][2])
    assert (body["kind"], body["device_id"]) == ("exclusive_device", "mcu-qtpy")
    assert body["expires_at"]  # never an open-ended lease
    assert seen[1][:2] == ("DELETE", "http://ctl/v1/leases/42")


def test_controller_lease_conflict_is_usage_error():
    import io
    import urllib.error

    def opener(req, timeout=None):
        raise urllib.error.HTTPError(req.full_url, 409, "conflict", {},
                                     io.BytesIO(b'{"detail":"held by job 7"}'))
    with pytest.raises(pytest.UsageError, match="already leased.*job 7"):
        P.ControllerLease("mcu-qtpy", base="http://ctl", opener=opener).acquire()


# --- topology -> power map -------------------------------------------------

TOPO = {
    "hosts": [{"id": "rpi-hil006", "addr": "192.168.1.204"},
              {"id": "usbip-s31-d19bee", "addr": "usbip-s31-d19bee.local", "transport": "esp-usbip-bridge",
               "token_env": "HIL_BRIDGE_TOKEN_S31"}],
    "devices": [
        {"id": "mcu-qtpy-esp32s3-n4r2-hil006", "host_id": "rpi-hil006", "hub_port_path": "1-1.2.1.1",
         "solenoid_channel": 0, "build_target": "qtpy_esp32s3_n4r2",
         "serial_port": "/dev/serial/by-path/platform-fd500000.pcie-pci-0000:01:00.0-usb-0:1.2.1.1:1.0"},
        {"id": "mcu-metro-esp32p4-usbip-s31", "host_id": "tachyon", "hub_host_id": "usbip-s31-d19bee",
         "hub_port_path": "1-1.1", "power_control": "bridge-port:force", "model": "Metro ESP32-P4"},
        {"id": "mcu-pico-w-hil006", "host_id": "rpi-hil006", "hub_port_path": "1-1.2.2", "model": "Pico W"},
    ],
}


def test_from_topology_rules():
    pm, boards, notes = build(TOPO, "rpi-hil006", include_all_hosts=True)
    t = {x["id"]: x for x in pm["targets"]}
    assert t["mcu-qtpy-esp32s3-n4r2-hil006"]["backend"] == "solenoid:rpi-hil006"
    assert t["mcu-qtpy-esp32s3-n4r2-hil006"]["channel"] == 0
    assert "ssh" not in pm["backends"]["solenoid:rpi-hil006"]          # local host
    p4 = t["mcu-metro-esp32p4-usbip-s31"]
    assert (p4["backend"], p4["port"], p4["force"]) == ("bridge:usbip-s31-d19bee", "1-1.1", True)
    assert pm["backends"]["bridge:usbip-s31-d19bee"]["token_env"] == "HIL_BRIDGE_TOKEN_S31"
    assert "mcu-pico-w-hil006" not in t and any("pico" in n for n in notes)
    assert boards[0]["location"] == {"hub": "1-1.2.1", "port": 1} and boards[0]["chip"] == "esp32s3"
    PowerMap(pm)  # loads


def test_guess_chip():
    assert guess_chip({"build_target": "qtpy_esp32s3_n4r2"}) == "esp32s3"
    assert guess_chip({"model": "Feather ESP32 V2"}) == "esp32"
    assert guess_chip({"model": "Metro ESP32-P4"}) == "esp32p4"
    assert guess_chip({"model": "PyPortal"}) is None


# --- UART emulator ---------------------------------------------------------

def test_pms5003_frame_roundtrip():
    f = pms5003_frame({"pm25_standard": 12})
    assert len(f) == 32 and f[:4] == b"\x42\x4d\x00\x1c"
    assert parse_pms5003_frame(f)["pm25_standard"] == 12
    with pytest.raises(ValueError, match="checksum"):
        parse_pms5003_frame(pms5003_frame(corrupt=True))


def test_emulator_writes_frames_and_selects_mux(monkeypatch):
    written, selected = [], []

    class Ser:
        def write(self, b):
            written.append(b)

        def close(self):
            pass

    monkeypatch.setattr("hil_power_bridge.uart_emulator.select_mux_route", lambda m: selected.append(m))
    emu = Pms5003Emulator("/dev/null", period_s=0.01, mux={"url": "http://m", "group": "uartA", "channel": 1},
                          serial_factory=Ser).start()
    import time
    time.sleep(0.05)
    emu.stop()
    assert selected and written and all(len(w) == 32 for w in written)


def test_select_mux_route_request():
    seen = []

    class R:
        def read(self):
            return b"{}"

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    select_mux_route({"url": "http://mux:8080/", "group": "uartA", "channel": 2, "token": "t"},
                     opener=lambda req, timeout=None: seen.append(req) or R())
    assert seen[0].full_url == "http://mux:8080/api/groups/uartA/select/2"
    assert seen[0].get_header("Authorization") == "Bearer t"

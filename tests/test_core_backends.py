import io
import json
import urllib.error

import pytest

from hil_power_bridge import PowerBridge, PowerError, PowerMap, UnknownTarget
from hil_power_bridge import backends as B
from hil_power_bridge.core import Target, split_usb_path, usb_device_path


def test_usb_path_roundtrip():
    for hub, port in [("1", 2), ("1-1", 2), ("1-1.2.1", 1), ("3-1.3", 1)]:
        assert split_usb_path(usb_device_path(hub, port)) == (hub, port)
    assert usb_device_path("1", 2) == "1-2"
    assert usb_device_path("3-1.3", 1) == "3-1.3.1"


def test_resolve_by_id_path_and_hubport(fake_map):
    pm = PowerMap.load(fake_map[0])
    assert pm.resolve("dut-a").usb_path == "1-1.2.1.1"
    assert pm.resolve("1-1.2.1.1").id == "dut-a"
    assert pm.resolve("3-1.3:1").id == "dut-b"
    with pytest.raises(UnknownTarget):
        pm.resolve("9-9")


def test_unknown_backend_rejected():
    with pytest.raises(PowerError):
        PowerMap({"backends": {}, "targets": [{"id": "x", "backend": "nope"}]})


def test_bridge_dispatch_and_cycle(fake_map):
    pm = PowerMap.load(fake_map[0])
    fake = B.FakeBackend()
    bridge = PowerBridge(pm, backends={"fake": fake})
    bridge.off("dut-a")
    bridge.on("1-1.2.1.1")
    bridge.cycle("dut-b", 0.5)
    assert fake.calls == [("off", "dut-a", "1-1.2.1.1"), ("on", "dut-a", "1-1.2.1.1"),
                          ("cycle", "dut-b", "3-1.3.1")]


class _NoCycle:
    remote = True

    def __init__(self):
        self.calls = []

    def on(self, t):
        self.calls.append("on")

    def off(self, t):
        self.calls.append("off")


def test_cycle_falls_back_to_off_sleep_on(fake_map):
    pm = PowerMap.load(fake_map[0])
    slept = []
    b = _NoCycle()
    PowerBridge(pm, backends={"fake": b}, sleep=slept.append).cycle("dut-a", 1.5)
    assert b.calls == ["off", "on"] and slept == [1.5]


def test_verify_hub_exists_refuses_on_wrong_host(fake_map, monkeypatch):
    pm = PowerMap.load(fake_map[0])
    pm.defaults["verify_hub_exists"] = True
    monkeypatch.setattr("sys.platform", "linux")
    fake = B.FakeBackend(remote=False)
    bridge = PowerBridge(pm, backends={"fake": fake})
    with pytest.raises(PowerError, match="isn't on this host"):
        bridge.cycle("dut-a", 0)  # /sys/bus/usb/devices/1-1.2.1 doesn't exist here
    assert fake.calls == []


def test_uhubctl_backend_args_and_sudo():
    seen = []
    b = B.UhubctlBackend(path="/usr/sbin/uhubctl", sudo=True, run=lambda c: seen.append(c) or "")
    b._tool = lambda: "/usr/sbin/uhubctl"
    t = Target("d", "1-1.2.3", "u")
    b.cycle(t, 2)
    b.off(t)
    assert seen == [["sudo", "-n", "/usr/sbin/uhubctl", "-l", "1-1.2", "-p", "3", "-a", "cycle", "-d", "2"],
                    ["sudo", "-n", "/usr/sbin/uhubctl", "-l", "1-1.2", "-p", "3", "-a", "off"]]


def test_uhubctl_backend_refuses_shim(tmp_path):
    shim = tmp_path / "uhubctl"
    shim.write_text(f"#!/bin/sh\n# {B.SHIM_MARKER}\n")
    with pytest.raises(PowerError, match="shim"):
        B.UhubctlBackend(path=str(shim), sudo=False, run=lambda c: "").on(Target("d", "1-2", "u"))


def test_solenoid_backend_local_and_ssh():
    seen, slept = [], []
    b = B.SolenoidBackend(run=lambda c: seen.append(c) or "", sleep=slept.append)
    t = Target("d", "1-1.2.1.1", "s", {"channel": 3})
    b.cycle(t, 2.0)
    assert seen == [["python3", "/opt/hil/solenoid_hub_cli.py", "port_off", "3", "--off-duration", "1.0"],
                    ["python3", "/opt/hil/solenoid_hub_cli.py", "port_off", "3", "--off-duration", "1.0"],
                    ["python3", "/opt/hil/solenoid_hub_cli.py", "port_on", "3"]]
    assert slept == [0.12, 2.0]
    seen.clear()
    r = B.SolenoidBackend(ssh="pi@host", i2c_address="0x21", presses=1, run=lambda c: seen.append(c) or "")
    assert r.remote
    r.on(t)
    assert seen[0][:3] == ["ssh", "-o", "BatchMode=yes"] and seen[0][3] == "pi@host"
    assert seen[0][4] == "python3 /opt/hil/solenoid_hub_cli.py --i2c-address 0x21 port_on 3"


def test_solenoid_needs_channel():
    with pytest.raises(PowerError):
        B.SolenoidBackend(run=lambda c: "").on(Target("d", "1-2", "s"))


class _Resp:
    def __init__(self, status, body):
        self.status, self._body = status, json.dumps(body).encode()

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _opener(script, seen):
    def open_(req, timeout=None):
        seen.append((req.get_method(), req.full_url, req.data and json.loads(req.data),
                     req.get_header("Authorization")))
        status, body = script.pop(0)
        if status >= 400:
            raise urllib.error.HTTPError(req.full_url, status, "err", {}, io.BytesIO(json.dumps(body).encode()))
        return _Resp(status, body)
    return open_


def test_esp_bridge_on_off_with_token(monkeypatch):
    monkeypatch.setenv("TOK", "s3cret")
    seen = []
    b = B.EspBridgeBackend("http://bridge.local/", token_env="TOK",
                           opener=_opener([(200, {"ok": True}), (200, {"ok": True})], seen))
    t = Target("d", "1-1.1", "b", {"port": "1-1.1"})
    b.off(t)
    b.on(t)
    assert seen[0] == ("POST", "http://bridge.local/api/ports/1-1.1/off", {"force": False}, "Bearer s3cret")
    assert seen[1][1].endswith("/api/ports/1-1.1/on")


def test_esp_bridge_pending_polls_hubs():
    seen = []
    hubs_pending = [{"ports": [{"path": "1-1.1", "power": "on", "pending": True}]}]
    hubs_off = [{"ports": [{"path": "1-1.1", "power": "off"}]}]
    b = B.EspBridgeBackend("http://b", opener=_opener(
        [(202, {"pending": True}), (200, hubs_pending), (200, hubs_off)], seen), sleep=lambda s: None)
    b.off(Target("d", "1-1.1", "b"))
    assert [s[0] for s in seen] == ["POST", "GET", "GET"]


def test_esp_bridge_409_is_explained():
    b = B.EspBridgeBackend("http://b", opener=_opener([(409, {"error": "ganged"})], []))
    with pytest.raises(PowerError, match="ganged hub"):
        b.on(Target("d", "1-1", "b"))


def test_controller_backend_missing_route_message():
    b = B.ControllerBackend(base_url="http://ctl", opener=_opener([(404, {"detail": "Not Found"})], []))
    with pytest.raises(PowerError, match="no /v1/devices"):
        b.cycle(Target("mcu-x", None, "c"), 2)


def test_command_backend_templates():
    seen = []
    b = B.CommandBackend(on="relay --ch {channel} on", off="relay --ch {channel} off",
                         cycle="relay --ch {channel} pulse {off_s}", run=lambda c: seen.append(c) or "")
    t = Target("d", "1-1.4", "c", {"channel": 7})
    b.on(t)
    b.cycle(t, 3)
    assert seen == [["relay", "--ch", "7", "on"], ["relay", "--ch", "7", "pulse", "3"]]


def test_esptool_backend_cannot_power_off():
    seen = []
    b = B.EsptoolResetBackend(run=lambda c: seen.append(c) or "")
    t = Target("d", "1-2", "e", {"chip": "esp32s3"}, serial_port="/dev/ttyACM0")
    with pytest.raises(PowerError, match="no power switch"):
        b.off(t)
    b.cycle(t, 1)
    assert seen[0][:5] == ["esptool.py", "--chip", "esp32s3", "--port", "/dev/ttyACM0"]


def test_create_rejects_unknown_type():
    with pytest.raises(PowerError):
        B.create("x", {"type": "zigbee"})


class _Run:
    def __init__(self, code=0, out="", err=""):
        self.calls, self.code, self.out, self.err = [], code, out, err

    def __call__(self, argv):
        self.calls.append(argv)
        from types import SimpleNamespace
        return SimpleNamespace(returncode=self.code, stdout=self.out, stderr=self.err)


def test_esp_bridge_on_reattaches_after_enumeration():
    seen, run = [], _Run()
    b = B.EspBridgeBackend("http://192.168.1.147", usbip_reattach=True, runner=run,
                           sleep=lambda s: None, opener=_opener(
                               [(200, {"ok": True}), (404, {"error": "absent"}), (200, {"busid": "1-1.2"})], seen))
    b.on(Target("d", "1-1.2", "b"))
    assert [s[1].split("/api")[1] for s in seen] == ["/ports/1-1.2/on", "/usb/devices/1-1.2",
                                                     "/usb/devices/1-1.2"]
    assert run.calls == [["sudo", "-n", "usbip", "attach", "-r", "192.168.1.147", "-b", "1-1.2"]]


def test_esp_bridge_reattach_tolerates_already_attached():
    run = _Run(code=1, err="usbip: error: device is already attached")
    b = B.EspBridgeBackend("http://b", runner=run, sleep=lambda s: None,
                           opener=_opener([(200, {"ok": True}), (200, {})], []))
    b.on(Target("d", "1-1.2", "b", {"usbip_reattach": True}))
    assert len(run.calls) == 1


def test_esp_bridge_no_reattach_by_default():
    run = _Run()
    b = B.EspBridgeBackend("http://b", runner=run, opener=_opener([(200, {"ok": True})], []))
    b.on(Target("d", "1-1.2", "b"))
    assert run.calls == []


def test_esp_bridge_reattach_times_out_when_device_never_enumerates():
    b = B.EspBridgeBackend("http://b", usbip_reattach=True, enum_timeout_s=0, runner=_Run(),
                           sleep=lambda s: None,
                           opener=_opener([(200, {"ok": True}), (404, {}), (404, {})], []))
    with pytest.raises(PowerError, match="did not enumerate"):
        b.on(Target("d", "1-1.2", "b"))


_USBIP_PORT_OUT = """Imported USB devices
====================
Port 00: <Port in Use> at Full Speed(12Mbps)
       QinHeng Electronics : unknown product (1a86:55d4)
       3-1 -> usbip://192.168.1.147:3240/1-1.2
           -> remote bus/dev 001/005
Port 01: <Port in Use> at Full Speed(12Mbps)
       Silicon Labs : CP210x UART Bridge (10c4:ea60)
       3-2 -> usbip://192.168.1.147:3240/1-1.3.4.1
           -> remote bus/dev 001/007
"""


def test_esp_bridge_off_detaches_matching_usbip_port():
    run = _Run(out=_USBIP_PORT_OUT)
    b = B.EspBridgeBackend("http://192.168.1.147", usbip_reattach=True, runner=run,
                           opener=_opener([(200, {"ok": True})], []))
    b.off(Target("d", "1-1.2", "b"))
    assert run.calls == [["sudo", "-n", "usbip", "port"],
                         ["sudo", "-n", "usbip", "detach", "-p", "00"]]


def test_esp_bridge_off_without_reattach_leaves_usbip_alone():
    run = _Run(out=_USBIP_PORT_OUT)
    b = B.EspBridgeBackend("http://192.168.1.147", runner=run, opener=_opener([(200, {"ok": True})], []))
    b.off(Target("d", "1-1.2", "b"))
    assert run.calls == []

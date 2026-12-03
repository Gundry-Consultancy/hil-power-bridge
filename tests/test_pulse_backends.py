"""Hardware-free tests for the general pwm_input probe (hil_power_bridge.pulse):
the Capture maths, PulseProbe's Brent-compatible API, and the serial_pulsein,
sump and sigrok backends against fakes that speak their wire protocols."""

import struct

import pytest

from hil_power_bridge import pulse
from hil_power_bridge.pulse.base import (Capture, PulseProbe, PulseProbeError,
                                         edges_from_samples)
from hil_power_bridge.pulse.serial_pulsein import SerialPulseInBackend, parse_cap
from hil_power_bridge.pulse.sigrok import SigrokBackend, parse_vcd
from hil_power_bridge.pulse.sump import SumpBackend, parse_metadata, plan


def pwm_edges(duty, period_us, periods, phase_us=37.0, start_high=False):
    """Edge times of a PWM signal starting low (or high) at t=0."""
    high = duty * period_us
    edges, t = [], phase_us
    for _ in range(periods):
        if start_high:
            edges += [t + high, t + period_us]
        else:
            edges += [t, t + high]
        t += period_us
    return Capture(start_high, edges)


# --- Capture / PulseProbe --------------------------------------------------
def test_lengths_start_at_the_first_rising_edge():
    assert Capture(False, [10, 30, 110, 130]).lengths() == [20, 80, 20]
    # starts high: the first edge falls, so lengths start at the second
    assert Capture(True, [5, 25, 45, 125]).lengths() == [20, 80]
    assert Capture(True, [5]).lengths() == []


def test_edges_from_samples():
    cap = edges_from_samples([0, 0, 2, 2, 2, 0, 0, 2], bit=1, period_us=0.5)
    assert cap.initial_level is False
    assert cap.edges_us == [1.0, 2.5, 3.5]


class ScriptedBackend:
    """capture() returns a PWM signal of duty/period sized to the window."""

    def __init__(self, duty=0.25, period_us=200.0, still=None):
        self.duty, self.period_us, self.still = duty, period_us, still
        self.windows = []
        self.closed = False

    def channel(self, name):
        return name

    def capture(self, ch, window_s, max_edges):
        self.windows.append(window_s)
        if self.still is not None:
            return Capture(self.still, [])
        n = int(window_s * 1e6 / self.period_us)
        cap = pwm_edges(self.duty, self.period_us, n)
        cap.edges_us = cap.edges_us[:max_edges]
        return cap

    def level(self, ch):
        return bool(self.still)

    def close(self):
        self.closed = True


def test_measure_like_brents():
    b = ScriptedBackend(duty=0.25, period_us=200.0)
    p = PulseProbe(b, {"D21": "x"})
    duty, period = p.measure("D21", periods=100)
    assert duty == pytest.approx(0.25)
    assert period == pytest.approx(200.0)
    # 100 periods at 5 kHz need more than the first 20 ms window
    assert b.windows[0] == pytest.approx(0.02) and len(b.windows) == 2


def test_capture_times_out_on_a_still_line():
    p = PulseProbe(ScriptedBackend(still=True), {"D21": "x"})
    with pytest.raises(PulseProbeError):
        p.capture("D21", 10, timeout=0.5)


def test_count_pulses_counts_edges():
    assert PulseProbe(ScriptedBackend(still=False), {"D21": "x"}).count_pulses("D21", 0.5) == 0
    p = PulseProbe(ScriptedBackend(duty=0.5, period_us=200.0), {"D21": "x"})
    assert p.count_pulses("D21", 0.01) == 100


def test_non_streaming_backend_skips_recording():
    p = PulseProbe(ScriptedBackend(), {"D21": "x"})
    with pytest.raises(pytest.skip.Exception):
        p.start_record("D21", 100)


def test_registry_lists_every_type_and_rejects_unknown():
    assert set(pulse.PROBE_TYPES) >= {"pi_gpio", "serial_pulsein", "sump",
                                      "sigrok", "esp_usbip_bridge", "p4hil",
                                      "siglent_scpi"}
    with pytest.raises(PulseProbeError, match="must be one of"):
        pulse.make_probe({"type": "nope", "pin_map": {"D21": 0}})
    with pytest.raises(PulseProbeError, match="reserved"):
        pulse.make_probe({"type": "wch_metro", "pin_map": {"D21": 0}})


# --- serial_pulsein --------------------------------------------------------
class FakeCounter:
    """A pulse counter on a fake serial port, answering the hil-pulse
    protocol from a Capture."""

    def __init__(self, cap, level=True, idn="hil-pulse,arduino,1"):
        self.cap, self.lvl, self.idn = cap, level, idn
        self.out, self.sent, self.timeout = b"", [], None

    def __call__(self, port, baud, timeout):
        return self

    def reset_input_buffer(self):
        pass

    def write(self, data):
        line = data.decode().strip()
        self.sent.append(line)
        parts = line.split()
        if parts == ["*IDN?"]:
            r = self.idn
        elif parts[0] == "CAP":
            n = int(parts[3])
            e = self.cap.edges_us[:n]
            r = f"CAP {int(self.cap.initial_level)} {len(e)} " + " ".join(
                str(round(t)) for t in e)
        elif parts[0] == "LVL?":
            r = "1" if self.lvl else "0"
        else:
            r = "ERR unknown command"
        self.out += (r + "\n").encode()

    def readline(self):
        line, _, self.out = self.out.partition(b"\n")
        return line + b"\n" if line or _ else b""

    def close(self):
        pass


def test_serial_pulsein_measures():
    fake = FakeCounter(pwm_edges(0.75, 1000.0, 400))
    p = PulseProbe(SerialPulseInBackend({"port": "/dev/x"}, serial_factory=fake),
                   {"D21": "D5"})
    duty, period = p.measure("D21", periods=100)
    assert duty == pytest.approx(0.75, abs=0.002)
    assert period == pytest.approx(1000.0, abs=1)
    assert fake.sent[0] == "*IDN?"
    assert fake.sent[1].startswith("CAP D5 ")
    assert p.level("D21") is True


def test_serial_pulsein_refuses_a_wrong_device():
    fake = FakeCounter(Capture(False, []), idn="Adafruit CircuitPython 9")
    b = SerialPulseInBackend({"port": "/dev/x"}, serial_factory=fake)
    with pytest.raises(PulseProbeError, match="isn't a pulse counter"):
        b.level("D5")


def test_parse_cap_errors():
    with pytest.raises(PulseProbeError):
        parse_cap("ERR bad pin")
    with pytest.raises(PulseProbeError, match="said 3"):
        parse_cap("CAP 0 3 1 2")


# --- sump ------------------------------------------------------------------
class FakeSump:
    """A SUMP device holding a PWM signal on channel 2, sampled at whatever
    rate the divider asks for."""

    def __init__(self, duty=0.5, period_us=200.0, ch=2, clock=100e6,
                 meta=b"\x01Fake LA\x00\x21\x00\x01\x00\x00\x23\x01\x31\x2d\x00\x00"):
        self.duty, self.period_us, self.ch, self.clock = duty, period_us, ch, clock
        self.meta = meta
        self.out, self.timeout = b"", None
        self.divider = self.samples = None
        self.writes = []

    def __call__(self, port, baud, timeout):
        return self

    def reset_input_buffer(self):
        self.out = b""

    def write(self, data):
        self.writes.append(bytes(data))
        i = 0
        while i < len(data):
            op = data[i]
            if op >= 0x80:
                val = struct.unpack("<I", data[i + 1:i + 5])[0]
                if op == 0x80:
                    self.divider = val
                elif op == 0x81:
                    self.samples = ((val & 0xFFFF) + 1) * 4
                i += 5
                continue
            if op == 0x02:
                self.out += b"1ALS"
            elif op == 0x04:
                self.out += self.meta
            elif op == 0x01:
                rate = self.clock / (self.divider + 1)
                data_ = bytearray()
                for k in range(self.samples):
                    t = (k / rate * 1e6) % self.period_us
                    data_.append((1 << self.ch) if t < self.duty * self.period_us else 0)
                self.out += bytes(reversed(data_))
            i += 1

    def read(self, n):
        out, self.out = self.out[:n], self.out[n:]
        return out

    def close(self):
        pass


def test_sump_metadata_and_plan():
    meta = parse_metadata(b"\x01Fake LA\x00\x21\x00\x01\x00\x00\x23\x01\x31\x2d\x00\x00")
    assert meta[0x01] == "Fake LA"
    assert meta[0x21] == 65536 and meta[0x23] == 20_000_000
    divider, rate, samples = plan(0.02, 100e6, 20e6, 65536)
    assert samples <= 65536 and samples % 4 == 0
    assert samples / rate >= 0.02 * 0.99


def test_sump_measures_duty():
    fake = FakeSump(duty=0.3, period_us=200.0, ch=2)
    p = PulseProbe(SumpBackend({"port": "/dev/x"}, serial_factory=fake), {"D21": "D2"})
    duty, period = p.measure("D21", periods=50)
    assert duty == pytest.approx(0.3, abs=0.01)
    assert period == pytest.approx(200.0, rel=0.01)
    assert fake.writes[0] == bytes(5)   # reset first


def test_sump_rejects_a_non_sump_port():
    fake = FakeSump()
    fake.write = lambda data: None
    b = SumpBackend({"port": "/dev/x"}, serial_factory=fake)
    with pytest.raises(PulseProbeError, match="isn't a SUMP"):
        b.level(0)


def test_sump_channel_names():
    b = SumpBackend({"port": "/dev/x"})
    assert [b.channel(c) for c in (0, "D7", "ch3")] == [0, 7, 3]
    with pytest.raises(PulseProbeError):
        b.channel("D8")


# --- sigrok ----------------------------------------------------------------
VCD = """$date x $end
$version libsigrok 0.5.2 $end
$timescale 1 ns $end
$scope module libsigrok $end
$var wire 1 ! D0 $end
$var wire 1 " D1 $end
$upscope $end
$enddefinitions $end
#0 0! 1"
#50000 1!
#100000 0!
#250000 1! 0"
#300000 1!
#450000 0!
"""


def test_parse_vcd():
    cap = parse_vcd(VCD, "D0")
    assert cap.initial_level is False
    # the repeated 1 at 300us isn't an edge
    assert cap.edges_us == [50.0, 100.0, 250.0, 450.0]
    assert parse_vcd(VCD, "D1").edges_us == [250.0]
    with pytest.raises(PulseProbeError, match="no channel"):
        parse_vcd(VCD, "D5")


def test_sigrok_backend_runs_sigrok_cli():
    calls = []

    def run(cmd, **kw):
        calls.append(cmd)
        return type("R", (), {"returncode": 0, "stdout": VCD, "stderr": ""})()
    b = SigrokBackend({"driver": "fx2lafw:conn=1.4", "samplerate_hz": 8_000_000},
                      run=run)
    cap = b.capture("D0", 0.5, 100)
    assert cap.edges_us == [50.0, 100.0, 250.0, 450.0]
    assert calls[0][:4] == [b.cli, "--driver", "fx2lafw:conn=1.4", "--channels"]
    assert "samplerate=8000000" in calls[0] and "500ms" in calls[0]
    assert b.level("D0") is False   # last edge at 450us falls


def test_sigrok_failure_is_a_probe_error():
    def run(cmd, **kw):
        return type("R", (), {"returncode": 1, "stdout": "",
                              "stderr": "No devices found."})()
    with pytest.raises(PulseProbeError, match="No devices found"):
        SigrokBackend({}, run=run).capture("D0", 0.1, 10)


# --- esp-perfetto-logic profile (esp_usbip_bridge / p4hil) -----------------
from hil_power_bridge.pulse.base import Capabilities, require
from hil_power_bridge.pulse.sump import unpack
from hil_power_bridge.pulse.usbip_bridge import UsbipBridgeBackend, find_port
from hil_power_bridge.pulse.p4hil import P4HilBackend

ESP_META = (b"\x01ESP Perfetto Logic\x00"
            b"\x05" + b"0x85:ext_read_count,0x83:pin_map,0x84:enable_pin,0x05:set_format" + b"\x00"
            b"\x21\x01\x00\x00\x00" b"\x23\x04\xc4\xb4\x00" b"\x00")   # 16 MiB, 80 MHz


class FakePerfetto(FakeSump):
    """esp-perfetto-logic: divider base = its max rate, exact count via 0x85,
    oldest sample first, 4-bit samples packed LSB-first."""

    def __init__(self, duty=0.4, period_us=200.0, ch=1):
        super().__init__(duty, period_us, ch, clock=80e6, meta=ESP_META)
        self.ext = None

    def write(self, data):
        if data[0] == 0x85:
            self.ext = struct.unpack("<I", data[1:5])[0]
            self.writes.append(bytes(data))
            return
        if data[0] == 0x01:
            rate = self.clock / (self.divider + 1)
            n = self.ext
            vals = [((1 << self.ch) if ((k / rate * 1e6) % self.period_us)
                     < self.duty * self.period_us else 0) for k in range(n)]
            packed = bytearray((n + 1) // 2)
            for k, v in enumerate(vals):
                packed[k // 2] |= v << (4 * (k % 2))
            self.out += bytes(packed)
            return
        super().write(data)


def test_unpack_widths():
    assert unpack(bytes([0x21, 0x43]), 4, 4, newest_first=False) == [1, 2, 3, 4]
    assert unpack(bytes([1, 2, 3]), 8, 3, newest_first=True) == [3, 2, 1]
    assert unpack(bytes([0x34, 0x12]), 16, 1, newest_first=False) == [0x1234]


def test_bridge_analyser_uses_the_esp_perfetto_profile():
    fake = FakePerfetto(duty=0.4, period_us=200.0, ch=1)
    ports = lambda: [type("P", (), {"vid": 0xCAFE, "pid": 0x4001,
                                    "serial_number": "x", "device": "/dev/ttyACM7"})()]
    b = UsbipBridgeBackend({"pin_map": {"D21": 1}}, serial_factory=fake, list_ports=ports)
    p = PulseProbe(b, {"D21": 1})
    duty, period = p.measure("D21", periods=50)
    assert b.port == "/dev/ttyACM7" and b.profile == "esp_perfetto"
    assert b.clock_hz == 80e6 and b.width == 4
    assert duty == pytest.approx(0.4, abs=0.01)
    assert period == pytest.approx(200.0, rel=0.01)
    caps = p.capabilities
    assert caps.max_sample_hz == 80e6 and caps.decode


def test_bridge_analyser_missing_says_how_to_attach():
    with pytest.raises(PulseProbeError, match="usbip"):
        find_port(list_ports=lambda: [])


class FakeHarness:
    def __init__(self):
        self.out, self.sent = b"", []

    def write(self, data):
        cmd = data.decode().strip()
        self.sent.append(cmd)
        self.out += (b"Chickadee,esp-harness,123,1.0\n" if cmd == "*IDN?"
                     else b"1\n" if cmd == "GPIO:READ? 10" else b"0\n")

    def readline(self):
        line, _, self.out = self.out.partition(b"\n")
        return line + b"\n"

    def close(self):
        pass


def test_p4hil_reads_level_through_esp_harness():
    harness = FakeHarness()
    b = P4HilBackend({"port": "/dev/la", "scpi_port": "/dev/h",
                      "scpi_pins": {"1": 10}},
                     serial_factory=lambda port, baud, timeout: harness)
    assert b.level(1) is True
    assert harness.sent == ["*IDN?", "GPIO:READ? 10"]


# --- capabilities ------------------------------------------------------------
def test_capability_shortfalls():
    gpio = Capabilities(max_sample_hz=20_000, resolution_s=1e-6)
    assert gpio.shortfall(5_000) is None                  # 10k edges/s
    assert "needs 40,000/s" in gpio.shortfall(20_000)
    la = Capabilities(max_sample_hz=1e6, resolution_s=1e-6)
    assert la.shortfall(5_000, duty_tolerance=0.006) is None
    assert "edge resolution" in Capabilities(max_sample_hz=1e5, resolution_s=1e-5
                                             ).shortfall(5_000, duty_tolerance=0.006)
    scope = Capabilities(kinds=frozenset({"digital", "analog"}),
                         max_sample_hz=2e9, bandwidth_hz=200e6)
    assert scope.shortfall(5_000, kind="analog") is None
    assert "bandwidth" in scope.shortfall(300e6)
    assert "not 'power'" in scope.shortfall(1, kind="power")


def test_require_skips_an_incapable_probe():
    p = PulseProbe(ScriptedBackend(), {"D21": "x"})
    p.backend.capabilities = lambda: Capabilities(max_sample_hz=1_000)
    with pytest.raises(pytest.skip.Exception, match="needs 10,000/s"):
        require(p, 5_000)
    require(object(), 5_000)   # Brent's own class: assumed capable


# --- bridge capabilities discovery --------------------------------------------
import io
import json as _json


def _caps_opener(features):
    def opener(url, timeout):
        assert url == "http://bridge.test/api/capabilities"
        return io.BytesIO(_json.dumps({"api_version": "1.0", "features": features}).encode())
    return opener


def test_bridge_capabilities_give_vid_pid_busid_and_rate():
    feature = {"version": 1, "protocol": "sump", "max_rate_hz": 80_000_000,
               "channels": 16, "default_gpios": [38, 39, 40, 42],
               "usbip_busid": "2-1", "vid_pid": "cafe:4001"}
    fake = FakePerfetto(duty=0.25, period_us=200.0, ch=0)
    ports = lambda: [type("P", (), {"vid": 0xCAFE, "pid": 0x4001,
                                    "serial_number": "s", "device": "/dev/ttyACM3"})()]
    b = UsbipBridgeBackend({"url": "http://bridge.test"}, serial_factory=fake,
                           list_ports=ports, opener=_caps_opener({"logic_analyzer": feature}))
    duty, _ = PulseProbe(b, {"D21": 0}).measure("D21", periods=20)
    assert b.port == "/dev/ttyACM3" and b.feature["default_gpios"] == [38, 39, 40, 42]
    assert duty == pytest.approx(0.25, abs=0.01)


def test_bridge_without_the_feature_says_so():
    b = UsbipBridgeBackend({"url": "http://bridge.test"}, list_ports=lambda: [],
                           opener=_caps_opener({"serial_capture": {"version": 1}}))
    with pytest.raises(PulseProbeError, match="no logic_analyzer feature"):
        b._open()


def test_missing_analyser_hint_uses_the_advertised_busid():
    b = UsbipBridgeBackend({"url": "http://bridge.test"}, list_ports=lambda: [],
                           opener=_caps_opener({"logic_analyzer": {"usbip_busid": "2-3"}}))
    with pytest.raises(PulseProbeError, match=r"-b 2-3"):
        b._open()


# --- esp-perfetto depth -------------------------------------------------------
NO_PSRAM_META = (b"\x01ESP Perfetto Logic\x00"
                 b"\x05" + b"0x85:ext_read_count" + b"\x00"
                 b"\x21\x00\x00\x00\x00" b"\x23\x04\xc4\xb4\x00" b"\x00")   # 0 bytes, 80 MHz


def test_esp_perfetto_depth_follows_its_sample_memory():
    fake = FakePerfetto(duty=0.5, period_us=200.0, ch=0)
    fake.meta = NO_PSRAM_META
    b = SumpBackend({"port": "/dev/x"}, serial_factory=fake)
    duty, period = PulseProbe(b, {"D21": 0}).measure("D21", periods=20)
    # 0 bytes reported: its 16 KB SRAM buffer, 4-bit samples
    assert b.depth == 16 * 1024 * 8 // 4
    assert fake.ext <= b.depth
    assert duty == pytest.approx(0.5, abs=0.01)
    assert period == pytest.approx(200.0, rel=0.01)
    # with 16 MiB of PSRAM the cap is ESP_PERFETTO_MAX_SAMPLES
    fake2 = FakePerfetto()
    b2 = SumpBackend({"port": "/dev/x"}, serial_factory=fake2)
    b2.level(0)
    assert b2.depth == 1_000_000


def test_bridge_capability_max_samples_caps_depth():
    feature = {"usbip_busid": "2-1", "vid_pid": "cafe:4001", "max_samples": 8192}
    fake = FakePerfetto(duty=0.5, period_us=200.0, ch=0)
    ports = lambda: [type("P", (), {"vid": 0xCAFE, "pid": 0x4001,
                                    "serial_number": "s", "device": "/dev/ttyACM3"})()]
    b = UsbipBridgeBackend({"url": "http://bridge.test"}, serial_factory=fake,
                           list_ports=ports, opener=_caps_opener({"logic_analyzer": feature}))
    b.level(0)
    assert b.depth == 8192 and fake.ext <= 8192


# --- read timeout over slow links --------------------------------------------
class TimedPerfetto(FakePerfetto):
    """Records the timeout each read ran with; can cut a capture short."""

    def __init__(self, cut_to=None, **kw):
        super().__init__(**kw)
        self.read_timeouts, self.cut_to = [], cut_to

    def read(self, n):
        self.read_timeouts.append((n, self.timeout))
        if self.cut_to is not None and n > 4096:   # the capture, not metadata
            out, self.cut_to = self.out[:self.cut_to], None
            self.out = self.out[len(out):]      # the rest arrives "late"
            return out
        return super().read(n)


def _bridge(fake, **cfg):
    ports = lambda: [type("P", (), {"vid": 0xCAFE, "pid": 0x4001,
                                    "serial_number": "s", "device": "/dev/ttyACM3"})()]
    feature = {"usbip_busid": "2-1", "vid_pid": "cafe:4001", "max_samples": 112640}
    return UsbipBridgeBackend({"url": "http://bridge.test", **cfg}, serial_factory=fake,
                              list_ports=ports, opener=_caps_opener({"logic_analyzer": feature}))


def test_read_timeout_budgets_transfer_at_link_speed():
    fake = TimedPerfetto(duty=0.5, period_us=200.0, ch=0)
    b = _bridge(fake)                        # default 8 KiB/s for USB/IP
    b.capture(0, 0.5, 10_000)
    n, timeout = fake.read_timeouts[-1]
    assert 50_000 < n <= 56320                # up to 112640 4-bit samples
    assert timeout >= n / (8 * 1024) + b.timeout_s     # >= ~9.9 s
    fast = TimedPerfetto(duty=0.5, period_us=200.0, ch=0)
    _bridge(fast, link_bytes_per_s=1e9).capture(0, 0.5, 10_000)
    assert fast.read_timeouts[-1][1] < timeout


def test_short_read_drains_and_resets_before_failing():
    fake = TimedPerfetto(cut_to=1000, duty=0.5, period_us=200.0, ch=0)
    b = _bridge(fake)
    with pytest.raises(PulseProbeError, match=r"1000 of \d+ bytes .* at 8 KiB/s"):
        b.capture(0, 0.5, 10_000)
    assert fake.writes[-1] == bytes(5)       # reset sent
    assert fake.out == b""                   # the late tail was drained


# --- vanished port ---------------------------------------------------------
class VanishingPerfetto(FakePerfetto):
    """Works until vanish(); then every read raises, as pyserial does once
    the usbip link is reset by the peer."""

    def __init__(self, error, **kw):
        super().__init__(**kw)
        self.error, self.gone, self.closed = error, False, False

    def read(self, n):
        if self.gone:
            raise self.error
        return super().read(n)

    def close(self):
        self.closed = True


@pytest.mark.parametrize("error", [OSError(104, "Connection reset by peer"),
                                   __import__("serial").PortNotOpenError()])
def test_vanished_port_is_a_probe_error_and_reopens(error):
    fake = VanishingPerfetto(error, duty=0.5, period_us=200.0, ch=0)
    opens = []

    def factory(port, baud, timeout):
        opens.append(port)
        return fake
    b = SumpBackend({"port": "/dev/x"}, serial_factory=factory)
    b.level(0)
    fake.gone = True
    with pytest.raises(PulseProbeError, match="went away mid-capture"):
        b.level(0)
    assert fake.closed and b._ser is None
    fake.gone, fake.out = False, b""
    b.level(0)                    # reopened on the next call
    assert len(opens) == 2

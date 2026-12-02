"""Hardware-free tests for the siglent_scpi pwm_input probe, against a fake
SCPI socket. The contract against Brent's real hil_probe.py (that our plugin
makes his pulse_probe fixture build this probe) runs when HIL_BRENT_DIR is
set, like test_brent_contract.py:

    HIL_BRENT_DIR=<worktree>/hil pytest tests/test_scope_probe.py
"""

import importlib
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from hil_power_bridge.pulse import siglent as scope_probe
from hil_power_bridge.pulse.siglent import (SiglentPulseProbe, ScopeError,
                                          parse_pava, tdiv_for)

CONFIG = {"type": "siglent_scpi", "host": "scope.test", "pin_map": {"D21": "c1"}}


class FakeScope:
    """A socket that answers PAVA? queries from a {(channel, what): value}
    table (a list of values answers successive queries) and records writes."""

    def __init__(self, values):
        self.values = {k: (list(v) if isinstance(v, list) else [v])
                       for k, v in values.items()}
        self.sent = []
        self._out = b""
        self.closed = False

    def __call__(self, addr, timeout):
        self.addr = addr
        return self

    def settimeout(self, t):
        pass

    # the bench's set-up before the probe touches it
    settings = {":TIMebase:SCALe": "5.00E-05", ":TRIGger:EDGE:SOURce": "C2",
                ":TRIGger:EDGE:LEVel": "1.00E+00", ":TRIGger:MODE": "NORMal"}

    def sendall(self, data):
        cmd = data.decode().strip()
        self.sent.append(cmd)
        if cmd == "*OPC?":
            self._out += b"1\n"
        elif cmd.endswith("?") and "PAVA?" not in cmd:
            self._out += (self.settings[cmd[:-1]] + "\n").encode()
        elif "PAVA?" not in cmd:
            key, _, value = cmd.partition(" ")
            if key in self.settings:
                self.settings = {**self.settings, key: value}
        else:
            ch, _, what = cmd.partition(":PAVA? ")
            vals = self.values.get((ch, what), ["****"])
            v = vals.pop(0) if len(vals) > 1 else vals[0]
            unit = {"DUTY": "%", "PER": "s", "FREQ": "Hz"}.get(what, "V")
            text = v if isinstance(v, str) else f"{v:.6E}{unit}"
            self._out += f"{ch}:PAVA {what},{text}\n".encode()

    def recv(self, n):
        out, self._out = self._out[:n], self._out[n:]
        return out

    def close(self):
        self.closed = True


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    monkeypatch.setattr(scope_probe.time, "sleep", lambda s: None)


def test_parse_pava():
    assert parse_pava("C1:PAVA DUTY,6.23E+00%") == pytest.approx(6.23)
    assert parse_pava("C1:PAVA PER,2.00E-04s") == pytest.approx(2e-4)
    assert parse_pava("C1:PAVA MIN,-2.71E-02V") == pytest.approx(-0.0271)
    assert parse_pava("C1:PAVA DUTY,****") is None
    with pytest.raises(ScopeError):
        parse_pava("C1:PAVA DUTY,garbage")


def test_tdiv_for_picks_the_next_125_step():
    assert tdiv_for(2e-3) == pytest.approx(200e-6)   # 10 periods of 5 kHz
    assert tdiv_for(0.5) == pytest.approx(50e-3)     # QUIET_WINDOW
    assert tdiv_for(3e-3) == pytest.approx(500e-6)


def test_config_validation():
    with pytest.raises(ValueError):
        SiglentPulseProbe({**CONFIG, "host": None})
    with pytest.raises(ValueError):
        SiglentPulseProbe({**CONFIG, "pin_map": {"D21": "C9"}})
    p = SiglentPulseProbe(CONFIG, connect=FakeScope({}))
    assert p.pin_map == {"D21": "C1"}
    with pytest.raises(ValueError):
        p.measure("D99")


def test_measure_waits_for_two_agreeing_readings():
    # first DUTY is the old 25% still on screen, then 50% twice
    fake = FakeScope({("C1", "PER"): 2e-4, ("C1", "DUTY"): [25.0, 50.0, 50.0]})
    p = SiglentPulseProbe(CONFIG, connect=fake)
    duty, period_us = p.measure("D21")
    assert duty == pytest.approx(0.50)
    assert period_us == pytest.approx(200.0)
    assert ":CHANnel1:SWITch ON" in fake.sent
    assert ":TRIGger:EDGE:SOURce C1" in fake.sent
    assert ":TRIGger:MODE AUTO" in fake.sent
    # retuned to 10 periods on screen, and read back
    assert fake.settings[":TIMebase:SCALe"] == "2.000E-04"


def test_timebase_that_does_not_stick_is_an_error():
    class Stubborn(FakeScope):
        def sendall(self, data):
            if data.startswith(b":TIMebase:SCALe "):
                self.sent.append(data.decode().strip())
                return   # dropped, as the scope did after a legacy TRSE
            super().sendall(data)
    fake = Stubborn({("C1", "MEAN"): 3.3})
    p = SiglentPulseProbe(CONFIG, connect=fake)
    with pytest.raises(ScopeError, match="reads back"):
        p.level("D21")


def test_close_restores_the_bench_setup():
    fake = FakeScope({("C1", "PER"): 2e-4, ("C1", "DUTY"): 50.0})
    p = SiglentPulseProbe(CONFIG, connect=fake)
    p.measure("D21")
    assert fake.settings[":TRIGger:EDGE:SOURce"] == "C1"
    p.close()
    assert fake.settings == FakeScope.settings


def test_measure_gives_up_on_a_still_line():
    fake = FakeScope({("C1", "PER"): "****"})
    p = SiglentPulseProbe(CONFIG, connect=fake)
    with pytest.raises(ScopeError, match="no stable PWM"):
        p.measure("D21")


def test_count_pulses_zero_on_a_still_line():
    fake = FakeScope({("C1", "MAX"): 3.31, ("C1", "MIN"): 3.28})
    p = SiglentPulseProbe(CONFIG, connect=fake)
    assert p.count_pulses("D21", 0.5) == 0
    assert fake.settings[":TIMebase:SCALe"] == "5.000E-02"


def test_count_pulses_counts_a_toggling_line():
    fake = FakeScope({("C1", "MAX"): 3.3, ("C1", "MIN"): 0.0,
                      ("C1", "FREQ"): 5000.0})
    p = SiglentPulseProbe(CONFIG, connect=fake)
    assert p.count_pulses("D21", 0.5) == 2500


def test_level_from_mean():
    p = SiglentPulseProbe(CONFIG, connect=FakeScope({("C1", "MEAN"): 3.29}))
    assert p.level("D21") is True
    p = SiglentPulseProbe(CONFIG, connect=FakeScope({("C1", "MEAN"): 0.01}))
    assert p.level("D21") is False


def test_recording_skips_instead_of_failing():
    p = SiglentPulseProbe(CONFIG, connect=FakeScope({}))
    with pytest.raises(pytest.skip.Exception):
        p.start_record("D21", 100)


def test_close_closes_the_socket():
    fake = FakeScope({("C1", "MEAN"): 3.3})
    p = SiglentPulseProbe(CONFIG, connect=fake)
    p.level("D21")
    p.close()
    assert fake.closed


# --- contract against Brent's real hil_probe.py --------------------------
BRENT = os.environ.get("HIL_BRENT_DIR")
brent_only = pytest.mark.skipif(
    not BRENT or not (Path(BRENT) / "hil_probe.py").is_file(),
    reason="set HIL_BRENT_DIR to Brent's hil/ directory")


@pytest.fixture
def plugin_on_brent(monkeypatch):
    monkeypatch.syspath_prepend(BRENT)
    for name in ("hil_probe", "hil_board_utils"):
        sys.modules.pop(name, None)
    hp = importlib.import_module("hil_probe")
    importlib.import_module("hil_board_utils")
    from hil_power_bridge import pytest_plugin
    config = SimpleNamespace(getoption=lambda name: BRENT if name == "hil_dir" else None,
                             rootpath=BRENT)
    pytest_plugin.install_probes(config)
    yield hp, pytest_plugin
    pytest_plugin.uninstall()
    for name in ("hil_probe", "hil_board_utils"):
        sys.modules.pop(name, None)


@brent_only
def test_brent_pulse_probe_fixture_builds_the_scope_probe(plugin_on_brent):
    """His pulse_probe fixture does hil_probe.PulseInProbe(config)."""
    hp, _ = plugin_on_brent
    assert "siglent_scpi" in hp.PROBE_TYPES["pwm_input"]
    assert "pi_gpio" in hp.PROBE_TYPES["pwm_input"]
    probe = hp.PulseInProbe(CONFIG)
    assert isinstance(probe, SiglentPulseProbe)
    # the pwm tests' pwm_pin fixture: the first DUT pin in pin_map
    assert next(iter(probe.pin_map)) == "D21"
    for method in ("measure", "count_pulses", "level", "start_record",
                   "stop_record", "close"):
        assert callable(getattr(probe, method))
        assert callable(getattr(hp.PulseInProbe.__wrapped__, method))


@brent_only
def test_brents_pi_gpio_is_a_case_of_our_general_probe(plugin_on_brent):
    """His own pi_gpio config builds our PulseProbe over the gpiod backend,
    with the same API his tests use; every one of our types is accepted."""
    from hil_power_bridge import pulse
    from hil_power_bridge.pulse.base import PulseProbe
    from hil_power_bridge.pulse.gpiod_backend import GpiodBackend
    hp, _ = plugin_on_brent
    assert set(pulse.PROBE_TYPES) <= set(hp.PROBE_TYPES["pwm_input"])
    probe = hp.PulseInProbe({"type": "pi_gpio", "pin_map": {"D21": "D16"}})
    assert isinstance(probe, PulseProbe)
    assert isinstance(probe.backend, GpiodBackend)
    assert probe.pin_map == {"D21": 16}
    for method in ("capture", "measure", "count_pulses", "level",
                   "start_record", "stop_record", "close"):
        assert callable(getattr(probe, method))
        assert hasattr(hp.PulseInProbe.__wrapped__, method), method


@brent_only
def test_native_pi_gpio_option_keeps_his_class(monkeypatch):
    monkeypatch.syspath_prepend(BRENT)
    for name in ("hil_probe", "hil_board_utils"):
        sys.modules.pop(name, None)
    hp = importlib.import_module("hil_probe")
    from hil_power_bridge import pytest_plugin
    built = []
    monkeypatch.setattr(hp, "PulseInProbe",
                        lambda config: built.append(config) or "brents")
    opts = {"hil_dir": BRENT, "hil_native_pi_gpio": True}
    pytest_plugin.install_probes(SimpleNamespace(getoption=opts.get, rootpath=BRENT))
    try:
        assert hp.PulseInProbe({"type": "pi_gpio", "pin_map": {"D21": "D16"}}) == "brents"
        assert not isinstance(hp.PulseInProbe(CONFIG), str)   # others: ours
    finally:
        pytest_plugin.uninstall()
        for name in ("hil_probe", "hil_board_utils"):
            sys.modules.pop(name, None)


@brent_only
def test_bad_scope_config_is_his_probe_error(plugin_on_brent):
    """His fixture turns ProbeError into a clean pytest.fail."""
    hp, _ = plugin_on_brent
    with pytest.raises(hp.ProbeError):
        hp.PulseInProbe({**CONFIG, "host": None})


@brent_only
def test_uninstall_restores_his_probe(plugin_on_brent):
    hp, plugin = plugin_on_brent
    plugin.uninstall()
    assert "siglent_scpi" not in hp.PROBE_TYPES["pwm_input"]
    assert not hasattr(hp.PulseInProbe, "__wrapped__")

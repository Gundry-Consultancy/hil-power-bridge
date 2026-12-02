"""pytest plugin that makes Brent's HIL harness use our power control and
bench, without editing his files. Load it with

    pytest -p hil_power_bridge.pytest_plugin --power-map power-map.json firmware ...

What it does (all reversible, all at pytest_configure):

1. uhubctl shim: writes a ``uhubctl`` wrapper (map path baked in) into a temp
   dir and puts that dir FIRST on PATH. hil_board_utils.find_uhubctl()
   searches PATH before its /usr/sbin fallback, so every _power_on/_power_off/
   _power_cycle/power_cycle_board/SerialMonitor.port_reset goes through our
   backends, and his pre-power hooks still run (they're called before the
   subprocess). Don't pass his --uhubctl option.
2. release_dac guard: his autouse ``release_dac`` fixture writes to an
   MCP4728 at 0x60 on the host's I2C bus after EVERY test and fails the test
   if nothing answers. A plugin can't override a conftest fixture, so we wrap
   the module attribute ``hil_probe.release_dac``: with --hil-release-dac=auto
   (default) it only runs when the board entry has an ``analog_input`` probe.
3. serial_port override (USB/IP, by-id): for targets in the power map with a
   ``serial_port``, hil_board_utils.list_serial_ports() also returns that
   port with the target's usb_path as its location, so find_port /
   wait_for_port / wait_for_port_gone (which all match on location) work
   for ports whose real USB location is a vhci/other path.
4. Reserved I2C addresses: warns when a board entry probe uses an address in
   ``defaults.reserved_i2c`` (e.g. the solenoid driver's MCP23017 at 0x20 -
   Brent's digital_gpio probe defaults to 0x20 too).
5. Optional controller lease (--power-lease): POST /v1/leases
   exclusive_device for --power-lease-device for the session, DELETE at exit,
   so the controller won't schedule a job on the DUT while we drive it.
6. Optional UART emulator (map "uart_emulator"): for tests under uart/,
   streams PMS5003 frames from a host serial port into the DUT's RX, after
   selecting the mux route if one is configured. See uart_emulator.py.
7. General pwm_input probes (no power map needed): hil_probe.PulseInProbe
   and PROBE_TYPES are wrapped so Brent's pulse_probe fixture builds every
   pwm_input probe, his pi_gpio included, through hil_power_bridge.pulse:
   pi_gpio, serial_pulsein, sump, sigrok, esp_usbip_bridge, p4hil,
   siglent_scpi. --hil-native-pi-gpio keeps his class for pi_gpio.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import sys
import tempfile
import urllib.request
from pathlib import Path
from types import SimpleNamespace

import pytest

from .core import PowerBridge, PowerMap
from .shim import install_shim

log = logging.getLogger("hil_power_bridge")

_STATE = SimpleNamespace(shim_dir=None, old_path=None, old_map_env=None, patches=[],
                         lease=None, power_map=None, map_path=None, entry=None, hbu=None)


def pytest_addoption(parser):
    g = parser.getgroup("hil_power_bridge")
    g.addoption("--power-map", default=os.environ.get("HIL_POWER_MAP"),
                help="power map JSON/YAML (default $HIL_POWER_MAP); no map = plugin inactive")
    g.addoption("--hil-dir", default=os.environ.get("HIL_DIR"),
                help="Brent's hil/ dir, if hil_board_utils isn't imported yet")
    g.addoption("--hil-release-dac", choices=("auto", "always", "never"), default="auto",
                help="when Brent's after-test MCP4728 release runs (auto: only with an "
                     "analog_input probe in the board entry)")
    g.addoption("--hil-native-pi-gpio", action="store_true",
                help="build pi_gpio pwm_input probes with Brent's own PulseInProbe "
                     "instead of our general pulse probe's gpiod backend")
    g.addoption("--power-lease", action="store_true",
                help="hold a controller exclusive_device lease for the session")
    g.addoption("--power-lease-device", default=None,
                help="controller device id for --power-lease (default: the only map target)")


def _opt(config, name, default=None):
    try:
        return config.getoption(name)
    except (ValueError, AttributeError):
        return default


def _import_brent(config):
    """hil_board_utils / hil_probe by their TOP-LEVEL names (the names his
    conftest imports them as), so we patch the same module objects."""
    mods = {}
    for name in ("hil_board_utils", "hil_probe"):
        if name in sys.modules:
            mods[name] = sys.modules[name]
    if len(mods) == 2:
        return mods
    candidates = [_opt(config, "hil_dir")]
    root = Path(str(config.rootpath))
    candidates += [root, root / "hil", root.parent]
    for c in candidates:
        if c and (Path(c) / "hil_board_utils.py").is_file():
            if str(c) not in sys.path:
                sys.path.insert(0, str(c))
            break
    for name in ("hil_board_utils", "hil_probe"):
        if name not in mods:
            try:
                mods[name] = __import__(name)
            except ImportError:
                log.warning("hil_power_bridge: %s not importable; set --hil-dir", name)
    return mods


def _patch(obj, attr, new):
    _STATE.patches.append((obj, attr, getattr(obj, attr)))
    setattr(obj, attr, new)


def _board_entry(config):
    path = _opt(config, "boards")
    if not path:
        return None
    try:
        data = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return None
    entries = data if isinstance(data, list) else [data]
    name = _opt(config, "board")
    for e in entries:
        if isinstance(e, dict) and (name is None or e.get("board") == name):
            return e
    return None


def reserved_probe_conflicts(entry, reserved):
    """[(role, address)] for probes in a board entry whose I2C address is reserved."""
    out = []
    reserved = {int(str(a), 0) for a in reserved or []}
    for role, cfg in ((entry or {}).get("probes") or {}).items():
        addr = (cfg or {}).get("address")
        if addr is not None and int(str(addr), 0) in reserved:
            out.append((role, addr))
    return out


def _synthetic_ports(power_map):
    out = []
    for t in power_map.targets:
        if t.serial_port and t.usb_path and os.path.exists(t.serial_port):
            # device stays the stable by-path/by-id name, not the ttyACMn it
            # points at: his analog/digital tests fail if board.port changes
            # name across power cycles, which ttyACMn does on a busy host.
            out.append(SimpleNamespace(device=t.serial_port,
                                       location=f"{t.usb_path}:1.0",
                                       description=f"hil_power_bridge {t.id}"))
    return out


def install(config, power_map: PowerMap, map_path: str):
    _STATE.power_map, _STATE.map_path = power_map, map_path
    # 1. the shim, first on PATH
    _STATE.shim_dir = tempfile.mkdtemp(prefix="hil-power-shim-")
    shim = install_shim(_STATE.shim_dir, map_path)
    _STATE.old_path = os.environ.get("PATH", "")
    _STATE.old_map_env = os.environ.get("HIL_POWER_MAP")
    os.environ["PATH"] = _STATE.shim_dir + os.pathsep + _STATE.old_path
    os.environ["HIL_POWER_MAP"] = str(Path(map_path).resolve())
    log.info("hil_power_bridge: uhubctl shim %s", shim)

    mods = _import_brent(config)
    entry = _board_entry(config)
    _STATE.entry, _STATE.hbu = entry, mods.get("hil_board_utils")

    # 2. release_dac guard
    hp = mods.get("hil_probe")
    policy = _opt(config, "hil_release_dac", "auto")
    if hp is not None and hasattr(hp, "release_dac") and policy != "always":
        has_dac = bool(((entry or {}).get("probes") or {}).get("analog_input"))
        if policy == "never" or not has_dac:
            original = hp.release_dac

            def release_dac(*a, **k):
                log.debug("hil_power_bridge: skipped release_dac (no analog_input probe)")
            release_dac.__wrapped__ = original
            _patch(hp, "release_dac", release_dac)

    # 3. serial_port override
    hbu = mods.get("hil_board_utils")
    if (hbu is not None and hasattr(hbu, "list_serial_ports")
            and any(t.serial_port for t in power_map.targets)):
        original_list = hbu.list_serial_ports

        def list_serial_ports():
            real = list(original_list())
            synth = _synthetic_ports(power_map)
            taken = {os.path.realpath(p.device) for p in synth}
            return [p for p in real if os.path.realpath(p.device) not in taken] + synth
        _patch(hbu, "list_serial_ports", list_serial_ports)

    # 4. reserved I2C addresses
    for role, addr in reserved_probe_conflicts(entry, power_map.defaults.get("reserved_i2c")):
        msg = (f"board entry probe {role!r} uses I2C {addr}, reserved on this host "
               f"(e.g. the solenoid driver's MCP23017); it would drive the hub solenoids")
        config.issue_config_time_warning(pytest.PytestConfigWarning(msg), stacklevel=2)

    # 5. lease
    if _opt(config, "power_lease"):
        device = _opt(config, "power_lease_device") or (
            power_map.targets[0].params.get("device_id", power_map.targets[0].id)
            if len(power_map.targets) == 1 else None)
        if not device:
            raise pytest.UsageError("--power-lease needs --power-lease-device")
        _STATE.lease = ControllerLease(device).acquire()


def uninstall():
    if _STATE.lease is not None:
        try:
            _STATE.lease.release()
        finally:
            _STATE.lease = None
    for obj, attr, old in reversed(_STATE.patches):
        setattr(obj, attr, old)
    _STATE.patches.clear()
    if _STATE.old_path is not None:
        os.environ["PATH"] = _STATE.old_path
        _STATE.old_path = None
        if _STATE.old_map_env is None:
            os.environ.pop("HIL_POWER_MAP", None)
        else:
            os.environ["HIL_POWER_MAP"] = _STATE.old_map_env
    _STATE.power_map = _STATE.entry = _STATE.hbu = None
    if _STATE.shim_dir:
        shutil.rmtree(_STATE.shim_dir, ignore_errors=True)
        _STATE.shim_dir = None


class ControllerLease:
    """POST /v1/leases {"kind":"exclusive_device","device_id"} -> id; DELETE /v1/leases/{id}."""

    # A SIGKILLed pytest never DELETEs its lease; the controller sets no
    # default expiry, so always send one.
    DEFAULT_TTL_S = 4 * 3600

    def __init__(self, device_id, base=None, token=None, opener=None, ttl_s=DEFAULT_TTL_S):
        self.device_id = device_id
        self.ttl_s = ttl_s
        self.base = (base or os.environ.get("HIL_API_BASE", "")).rstrip("/")
        self.token = token or os.environ.get("HIL_API_TOKEN")
        self._open = opener or urllib.request.urlopen
        self.id = None

    def _req(self, method, path, body=None):
        req = urllib.request.Request(self.base + path, method=method,
                                     data=json.dumps(body).encode() if body is not None else None)
        req.add_header("Content-Type", "application/json")
        if self.token:
            req.add_header("Authorization", f"Bearer {self.token}")
        with self._open(req, timeout=15) as resp:
            raw = resp.read()
        return json.loads(raw) if raw else None

    def acquire(self):
        if not self.base:
            raise pytest.UsageError("--power-lease needs $HIL_API_BASE (and $HIL_API_TOKEN)")
        import datetime
        import urllib.error

        expires = (datetime.datetime.now(datetime.timezone.utc)
                   + datetime.timedelta(seconds=self.ttl_s)).isoformat(timespec="seconds")
        try:
            body = self._req("POST", "/v1/leases", {"kind": "exclusive_device",
                                                    "device_id": self.device_id,
                                                    "expires_at": expires})
        except urllib.error.HTTPError as e:
            detail = e.read().decode(errors="replace")[:300]
            if e.code == 409:
                raise pytest.UsageError(f"{self.device_id} is already leased (a controller job "
                                        f"or another session holds it): {detail}") from e
            raise pytest.UsageError(f"lease on {self.device_id} failed: HTTP {e.code} {detail}") from e
        except urllib.error.URLError as e:
            raise pytest.UsageError(f"controller {self.base} unreachable: {e.reason}") from e
        self.id = body["id"]
        log.info("hil_power_bridge: lease %s on %s", self.id, self.device_id)
        return self

    def release(self):
        if self.id is not None:
            self._req("DELETE", f"/v1/leases/{self.id}")
            self.id = None


def install_probes(config):
    """Route Brent's ``pwm_input`` probes through our general pulse probe
    (hil_power_bridge.pulse), without a power map. His pulse_probe fixture
    calls hil_probe.PulseInProbe(config) and checks the type against
    hil_probe.PROBE_TYPES, so both are wrapped: every type, his ``pi_gpio``
    included, is built by pulse.make_probe. --hil-native-pi-gpio sends
    ``pi_gpio`` back to his own class instead."""
    from . import pulse

    hp = _import_brent(config).get("hil_probe")
    if hp is None or not hasattr(hp, "PulseInProbe") or not hasattr(hp, "PROBE_TYPES"):
        return
    types = dict(hp.PROBE_TYPES)
    types["pwm_input"] = tuple(dict.fromkeys(
        tuple(types.get("pwm_input", ())) + pulse.PROBE_TYPES))
    _patch(hp, "PROBE_TYPES", types)
    original = hp.PulseInProbe
    native_pi_gpio = bool(_opt(config, "hil_native_pi_gpio", False))

    def PulseInProbe(probe_config, *a, **k):
        if native_pi_gpio and (probe_config or {}).get("type") == "pi_gpio":
            return original(probe_config, *a, **k)
        return pulse.make_probe(probe_config)
    PulseInProbe.__wrapped__ = original
    _patch(hp, "PulseInProbe", PulseInProbe)


@pytest.hookimpl(trylast=True)
def pytest_configure(config):
    install_probes(config)
    map_path = _opt(config, "power_map")
    if not map_path:
        return
    install(config, PowerMap.load(map_path), map_path)


def pytest_unconfigure(config):
    uninstall()


@pytest.fixture(scope="session")
def hil_power():
    """The PowerBridge for new tests: hil_power.cycle("<target id or usb path>")."""
    if _STATE.power_map is None:
        pytest.skip("no --power-map")
    return PowerBridge(_STATE.power_map)


@pytest.fixture(autouse=True)
def _hil_uart_emulator(request):
    """Feed Brent's uart/ tests from the map's uart_emulator, if configured."""
    cfg = _STATE.power_map.uart_emulator if _STATE.power_map else None
    path = str(getattr(request.node, "path", getattr(request.node, "fspath", "")))
    in_uart = (os.sep + "uart" + os.sep) in path or "/uart/" in path
    if not cfg or not in_uart:
        yield None
        return
    from .uart_emulator import emulator_from_config

    emu = emulator_from_config(cfg)
    hbu, entry = _STATE.hbu, _STATE.entry
    if hbu is not None and entry and "location" in entry:
        # Brent's rule: nothing may drive DUT pins through a power change or
        # flash. Pause (TX held low via break) until the DUT's port is back.
        def powered():
            try:
                loc = entry["location"]
                path = hbu.usb_device_path(loc["hub"], loc["port"])
                return bool(hbu.match_serial_ports(hbu.list_serial_ports(), path))
            except Exception:  # noqa: BLE001 - treat as unpowered
                return False
        emu.is_dut_powered = powered
        hbu.add_pre_power_hook(emu.pause)
    emu.start()
    try:
        yield emu
    finally:
        if hbu is not None and hasattr(hbu, "remove_pre_power_hook"):
            hbu.remove_pre_power_hook(emu.pause)
        emu.stop()

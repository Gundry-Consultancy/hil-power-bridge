"""pwm_input probe ``siglent_scpi``: a networked Siglent oscilloscope (SCPI over
raw TCP, port 5025), for Brent's PWM tests on benches without a Pi GPIO wired
to the DUT's PWM pin.

Board entry::

    "pwm_input": {"type": "siglent_scpi", "host": "192.168.1.131",
                  "pin_map": {"D21": "C1"}}

Optional keys: ``port`` (5025), ``threshold_v`` (1.65, the logic threshold
for level()), ``timeout_s`` (5).

It offers the subset of hil_probe.PulseInProbe that the pwm tests use:
``pin_map``, ``measure()``, ``count_pulses()``, ``level()`` and ``close()``.
A scope cannot timestamp single edges against the host clock, so
``capture()``, ``start_record()`` and ``stop_record()`` skip the calling test
(test_duty_update_timing) rather than fail it.

Only the scope's DUTY, PER, FREQ and MEAN/MAX/MIN measurements are used: its
WID (positive width) read back 412us on a 200us period on 2026-12-02, so it is
not trusted.

The plugin installs it by wrapping ``hil_probe.PulseInProbe`` (see
pulse.make_probe, via pytest_plugin.install_probes); Brent's files are not edited.
"""

from __future__ import annotations

import logging
import math
import re
import socket
import time

from .base import PulseProbeError

log = logging.getLogger("hil_power_bridge.scope")

PROBE_TYPE = "siglent_scpi"
DEFAULT_PORT = 5025
DEFAULT_THRESHOLD_V = 1.65
DEFAULT_TIMEOUT_S = 5.0
CHANNELS = ("C1", "C2", "C3", "C4")
# Horizontal divisions on the SDS800X HD screen.
DIVISIONS = 10
# PWM periods measure() puts on screen.
PERIODS_ON_SCREEN = 10
# measure() retries until two readings this far apart agree, so it never
# reports a duty from before the DUT's last write.
SETTLE_S = 0.25
STABLE_DUTY = 0.002      # duty fraction
STABLE_PERIOD = 0.002    # fraction of the period
MEASURE_ATTEMPTS = 12
# The 1-2-5 time/div steps the scope offers, in seconds.
_TDIV_STEPS = [m * 10.0 ** e for e in range(-9, 2) for m in (1, 2, 5)]
# The set-up _arm() changes, saved on first use and put back by close().
_RESTORE = (":TIMebase:SCALe", ":TRIGger:EDGE:SOURce", ":TRIGger:EDGE:LEVel",
            ":TRIGger:MODE")
_VALUE_RE = re.compile(r",\s*([-+]?[0-9.]+(?:[Ee][-+]?[0-9]+)?)")


class ScopeError(PulseProbeError):
    """The scope didn't answer, or answered with something unusable."""


def parse_pava(reply):
    """The number in a ``C1:PAVA DUTY,6.23E+00%`` reply, or None when the
    scope has no value (``****``, e.g. DUTY or FREQ on a still line)."""
    if "*" in reply.split(",", 1)[-1]:
        return None
    m = _VALUE_RE.search(reply)
    if not m:
        raise ScopeError(f"unparseable measurement reply {reply!r}")
    return float(m.group(1))


def tdiv_for(seconds_on_screen):
    """The smallest scope time/div step that fits seconds_on_screen across
    the screen."""
    want = seconds_on_screen / DIVISIONS
    for step in _TDIV_STEPS:
        if step >= want * 0.999:
            return step
    return _TDIV_STEPS[-1]


class SiglentPulseProbe:
    """See the module docstring."""

    def __init__(self, config, connect=socket.create_connection):
        if config.get("type") != PROBE_TYPE:
            raise ValueError(f"pwm_input probe type must be {PROBE_TYPE!r}")
        self.host = config.get("host")
        if not self.host:
            raise ValueError("siglent_scpi pwm_input probe needs a 'host'")
        self.port = int(config.get("port", DEFAULT_PORT))
        self.threshold_v = float(config.get("threshold_v", DEFAULT_THRESHOLD_V))
        self.timeout_s = float(config.get("timeout_s", DEFAULT_TIMEOUT_S))
        self.bandwidth_hz = float(config.get("bandwidth_hz", 200e6))
        self.sample_hz = float(config.get("sample_hz", 2e9))
        self.name = f"siglent_scpi probe {self.host}"
        pin_map = config.get("pin_map")
        if not isinstance(pin_map, dict) or not pin_map:
            raise ValueError("siglent_scpi pwm_input probe needs a 'pin_map' "
                             "of DUT pin -> scope channel, e.g. {\"D21\": \"C1\"}")
        self.pin_map = {}
        for dut, ch in pin_map.items():
            ch = str(ch).upper()
            if ch not in CHANNELS:
                raise ValueError(f"scope channel {ch!r} for {dut!r} must be one "
                                 f"of {CHANNELS}")
            self.pin_map[dut] = ch
        self._connect = connect
        self._sock = None
        self._buf = b""
        self._tdiv = None
        self._armed = None
        self._saved = None
        log.info("scope probe %s:%d: %s", self.host, self.port, self.pin_map)

    @property
    def capabilities(self):
        """A 4-channel analog scope: logic levels and edge timing, and also
        analog voltage (ringing, spikes, rise/fall) and protocol decode on
        the instrument. Not power: it measures voltage, not current.
        SDS824X HD: 200 MHz bandwidth, 2 GSa/s ("bandwidth_hz",
        "sample_hz" override)."""
        from .base import Capabilities
        return Capabilities(kinds=frozenset({"digital", "analog"}),
                            channels=len(CHANNELS),
                            max_sample_hz=self.sample_hz,
                            resolution_s=1 / self.sample_hz,
                            bandwidth_hz=self.bandwidth_hz, decode=True)

    # --- SCPI transport ---------------------------------------------------
    def _socket(self):
        if self._sock is None:
            self._sock = self._connect((self.host, self.port), self.timeout_s)
            self._sock.settimeout(self.timeout_s)
            self._buf = b""
        return self._sock

    def write(self, cmd):
        self._socket().sendall(cmd.encode() + b"\n")

    def query(self, cmd):
        self.write(cmd)
        sock = self._socket()
        while b"\n" not in self._buf:
            try:
                chunk = sock.recv(4096)
            except socket.timeout as e:
                raise ScopeError(f"{self.host}: no reply to {cmd!r}") from e
            if not chunk:
                self.close()
                raise ScopeError(f"{self.host}: closed the connection on {cmd!r}")
            self._buf += chunk
        line, self._buf = self._buf.split(b"\n", 1)
        return line.decode(errors="replace").strip()

    def _value(self, ch, what):
        return parse_pava(self.query(f"{ch}:PAVA? {what}"))

    # --- set-up -----------------------------------------------------------
    def _channel(self, dut_pin):
        if dut_pin not in self.pin_map:
            raise ValueError(f"DUT pin {dut_pin!r} isn't in the scope probe's "
                             f"pin_map {sorted(self.pin_map)}")
        return self.pin_map[dut_pin]

    def _arm(self, ch, tdiv):
        """Channel on, free-running edge trigger on it at the threshold,
        and time/div tdiv, read back to confirm. Each batch ends in *OPC?:
        on 2026-12-02 the SDS824X HD silently dropped a TRLV and TDIV sent
        straight after the legacy TRSE command."""
        n = ch[1:]
        if self._saved is None:
            # what the bench had, for close() to put back
            self._saved = {q: self.query(q + "?") for q in _RESTORE}
        if not self._armed == ch:
            for cmd in (f":CHANnel{n}:SWITch ON", ":TRIGger:TYPE EDGE",
                        f":TRIGger:EDGE:SOURce {ch}",
                        f":TRIGger:EDGE:LEVel {self.threshold_v:.3f}",
                        ":TRIGger:MODE AUTO"):
                self.write(cmd)
            self.query("*OPC?")
            self._armed = ch
        if tdiv != self._tdiv:
            self.write(f":TIMebase:SCALe {tdiv:.3E}")
            got = parse_pava("," + self.query(":TIMebase:SCALe?"))
            if got is None or abs(got - tdiv) > tdiv * 0.01:
                raise ScopeError(f"{self.host}: asked for {tdiv:.3E}s/div, "
                                 f"scope reads back {got}")
            self._tdiv = tdiv

    # --- PulseInProbe API -------------------------------------------------
    def measure(self, dut_pin, periods=100, timeout=2):
        """The pin's duty (0-1) and period in us, once two readings
        SETTLE_S apart agree. ``periods`` and ``timeout`` are accepted for
        PulseInProbe compatibility; the scope averages over the
        PERIODS_ON_SCREEN periods it shows."""
        ch = self._channel(dut_pin)
        self._arm(ch, self._tdiv or tdiv_for(1e-3))
        last = None
        for _ in range(MEASURE_ATTEMPTS):
            time.sleep(SETTLE_S)
            period = self._value(ch, "PER")
            if period is None or period <= 0:
                last = None
                continue
            tdiv = tdiv_for(period * PERIODS_ON_SCREEN)
            if tdiv != self._tdiv:
                self._arm(ch, tdiv)
                last = None
                continue
            duty = self._value(ch, "DUTY")
            if duty is None:
                last = None
                continue
            now = (duty / 100.0, period * 1e6)
            if last and (abs(now[0] - last[0]) <= STABLE_DUTY
                         and abs(now[1] - last[1]) <= STABLE_PERIOD * now[1]):
                log.info("scope %s %s: duty %.3f%% period %.2fus", dut_pin, ch,
                         now[0] * 100, now[1])
                return now
            last = now
        raise ScopeError(f"{dut_pin} ({ch}): no stable PWM reading after "
                         f"{MEASURE_ATTEMPTS} tries (is it toggling?)")

    def count_pulses(self, dut_pin, window):
        """How many pulses the pin showed over the last ``window`` seconds:
        0 for a still line (its swing under half the threshold), else the
        scope's frequency times the window, rounded up."""
        ch = self._channel(dut_pin)
        self._arm(ch, tdiv_for(window))
        time.sleep(window + SETTLE_S)
        vmax, vmin = self._value(ch, "MAX"), self._value(ch, "MIN")
        if vmax is not None and vmin is not None \
                and vmax - vmin < self.threshold_v / 2:
            return 0
        freq = self._value(ch, "FREQ")
        if freq is None:
            # It swings but the scope can't time a whole period: a handful
            # of edges in the window
            return 1
        return max(1, math.ceil(freq * window))

    def level(self, dut_pin):
        """The pin's logic level from its mean voltage."""
        ch = self._channel(dut_pin)
        self._arm(ch, self._tdiv or tdiv_for(1e-3))
        time.sleep(SETTLE_S)
        mean = self._value(ch, "MEAN")
        if mean is None:
            raise ScopeError(f"{dut_pin} ({ch}): no mean voltage")
        return mean > self.threshold_v

    def _unsupported(self, what):
        import pytest
        pytest.skip(f"scope pwm_input probe can't {what}: it has no host-clock "
                    f"edge timestamps (needs a pi_gpio probe)")

    def capture(self, dut_pin, count, timeout=2):
        self._unsupported("capture single pulses")

    def start_record(self, dut_pin, max_pulses):
        self._unsupported("record edges against the host clock")

    def stop_record(self, dut_pin):
        self._unsupported("record edges against the host clock")

    def close(self):
        """Put back the timebase and trigger set-up the bench had, then
        disconnect."""
        if self._sock is not None:
            try:
                if self._saved:
                    for q, value in self._saved.items():
                        self.write(f"{q} {value}")
                    self.query("*OPC?")
            except (OSError, ScopeError) as e:
                log.warning("scope %s: couldn't restore its set-up: %s",
                            self.host, e)
            try:
                self._sock.close()
            finally:
                self._sock = None
                self._tdiv = None
                self._armed = None
                self._saved = None

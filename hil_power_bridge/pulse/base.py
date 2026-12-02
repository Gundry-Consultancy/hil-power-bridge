"""The general pwm_input probe: Brent's hil_probe.PulseInProbe API on top of
any capture device that can do two things,

- capture(channel, window_s, max_edges): the line's level when the capture
  started and the time of every edge after it (a Capture), and
- level(channel): the line's level now,

plus, optionally, streaming (start_stream/stop_stream) for edge recordings
aligned to the host clock, which test_duty_update_timing needs.

Brent's own pi_gpio probe (host gpiod edges) is one such backend
(gpiod_backend.py); a scope, which measures rather than timestamps, is a
probe of its own with the same API (siglent.py).
"""

from __future__ import annotations

import logging
import statistics
import time
from dataclasses import dataclass, field

log = logging.getLogger("hil_power_bridge.pulse")


class PulseProbeError(Exception):
    """A capture device failed or answered with something unusable."""


class PulseProbeTimeout(PulseProbeError, AssertionError):
    """Fewer pulses than asked for within the timeout (a test failure, like
    Brent's ProbeTimeout)."""


def errors():
    """(ProbeError, ProbeTimeout) to raise: Brent's, when his hil_probe is
    loaded, so his fixtures and tests catch ours; else our own."""
    import sys
    hp = sys.modules.get("hil_probe")
    if hp is not None and hasattr(hp, "ProbeError"):
        return hp.ProbeError, getattr(hp, "ProbeTimeout", hp.ProbeError)
    return PulseProbeError, PulseProbeTimeout


def fail(message, timeout=False):
    """Raise the right probe error class."""
    error, timeout_error = errors()
    raise (timeout_error if timeout else error)(message)


@dataclass(frozen=True)
class Capabilities:
    """What a probe can observe, so a test can state what it needs.

    kinds: "digital" (logic levels / edge timing; every pwm_input probe),
    "analog" (voltages, ringing, spikes, rise/fall: a scope), "power"
    (supply current: reserved for a future PPK2-style monitor).
    max_sample_hz: samples/s for a sampling device (logic analyser, scope),
    or sustained edges/s for an edge-event device (host gpiod, a
    microcontroller's interrupts). A square wave of f needs 2f edges/s.
    resolution_s: the timing quantum of one edge (1/sample rate, or the
    event timestamp's resolution). bandwidth_hz: analog front-end limit,
    when it binds before max_sample_hz does. host_clock_aligned: can
    start_record/stop_record against time.time(). decode: can decode
    protocols from what it captures (informational)."""

    kinds: frozenset = frozenset({"digital"})
    channels: int = 1
    max_sample_hz: float = 0.0
    resolution_s: float | None = None
    bandwidth_hz: float | None = None
    host_clock_aligned: bool = False
    decode: bool = False

    def shortfall(self, signal_hz, kind="digital", oversample=2.0,
                  duty_tolerance=None):
        """Why this probe can't follow a ``signal_hz`` signal of ``kind``
        at ``oversample`` x the signal rate (and, given duty_tolerance,
        time one edge to that fraction of a period); None if it can."""
        if kind not in self.kinds:
            return f"it observes {sorted(self.kinds)}, not {kind!r}"
        need = signal_hz * oversample
        if self.max_sample_hz < need:
            return (f"it sustains {self.max_sample_hz:,.0f}/s, a "
                    f"{signal_hz:,.0f} Hz signal needs {need:,.0f}/s "
                    f"({oversample:g}x)")
        if self.bandwidth_hz is not None and self.bandwidth_hz < signal_hz:
            return (f"its {self.bandwidth_hz:,.0f} Hz bandwidth is under "
                    f"{signal_hz:,.0f} Hz")
        if duty_tolerance is not None and self.resolution_s is not None:
            quantum = self.resolution_s * signal_hz
            if quantum > duty_tolerance:
                return (f"its {self.resolution_s * 1e6:g}us edge resolution "
                        f"is {quantum:.2%} of a {signal_hz:,.0f} Hz period, "
                        f"over the {duty_tolerance:.2%} tolerance")
        return None


def require(probe, signal_hz, kind="digital", oversample=2.0,
            duty_tolerance=None):
    """Skip the calling test unless ``probe`` can follow the signal (see
    Capabilities.shortfall). Probes without ``capabilities`` (Brent's own
    class) are assumed capable."""
    caps = getattr(probe, "capabilities", None)
    if caps is None:
        return
    why = caps.shortfall(signal_hz, kind, oversample, duty_tolerance)
    if why:
        import pytest
        pytest.skip(f"{getattr(probe, 'name', type(probe).__name__)} can't "
                    f"measure this: {why}")


@dataclass
class Capture:
    """One capture of a line: its level when the capture began, then each
    edge's time in us from then, ascending. Levels alternate from
    initial_level, so edge i leaves the line at ``not initial_level`` for
    even i. ``t0`` is the time.time() the capture began, when the backend
    knows it (needed only for host-clock-aligned recordings)."""

    initial_level: bool
    edges_us: list = field(default_factory=list)
    t0: float | None = None
    overflowed: bool = False

    def level_after(self, i):
        return (not self.initial_level) if i % 2 == 0 else self.initial_level

    def lengths(self):
        """Pulse lengths in us between edges, from the first rising edge:
        high first (Brent's capture()/stop_record() convention)."""
        start = next((i for i in range(len(self.edges_us)) if self.level_after(i)),
                     None)
        if start is None:
            return []
        e = self.edges_us[start:]
        return [b - a for a, b in zip(e, e[1:])]


def edges_from_samples(samples, bit, period_us):
    """A Capture from logic samples (ints, oldest first) sampled every
    period_us: the edges of ``bit``."""
    if not samples:
        return Capture(False, [])
    mask = 1 << bit
    prev = bool(samples[0] & mask)
    initial, edges = prev, []
    for i, s in enumerate(samples):
        v = bool(s & mask)
        if v != prev:
            edges.append(i * period_us)
            prev = v
    return Capture(initial, edges)


def missed_edges(lengths, period_us):
    """How many edges a capture of a period_us signal's pulse lengths missed
    (Brent's hil_probe.missed_edges)."""
    return max(round(2 * sum(lengths) / period_us) - len(lengths), 0)


class PulseProbe:
    """hil_probe.PulseInProbe's API over a capture backend.

    backend: an object with capture(channel, window_s, max_edges) ->
    Capture, level(channel) -> bool, close(), and optionally
    start_stream(channel, max_edges) -> t0 and stop_stream(channel) ->
    Capture. pin_map: DUT pin -> the backend's channel."""

    # Times measure() recaptures after one misses edges
    STALL_RETRIES = 2
    # capture() starts with this window and grows it 4x up to the timeout
    FIRST_WINDOW_S = 0.02

    def __init__(self, backend, pin_map, name="pulse probe"):
        if not isinstance(pin_map, dict) or not pin_map:
            fail("pwm_input probe 'pin_map' must be an object of DUT pin -> "
                 "capture channel, e.g. {\"D21\": \"D0\"}")
        self.backend = backend
        self.name = name
        self.pin_map = {dut: backend.channel(ch) for dut, ch in pin_map.items()}
        self._recording = set()
        log.info("%s: %s", name, self.pin_map)

    @property
    def capabilities(self):
        """The backend's Capabilities (see Capabilities); recording is
        host-clock aligned only when the backend streams."""
        caps = self.backend.capabilities()
        streams = hasattr(self.backend, "start_stream")
        if caps.host_clock_aligned != streams:
            from dataclasses import replace
            caps = replace(caps, host_clock_aligned=streams)
        return caps

    def _channel(self, dut_pin):
        if dut_pin not in self.pin_map:
            fail(f"DUT pin {dut_pin!r} isn't in the {self.name}'s pin_map "
                 f"{sorted(self.pin_map)}")
        return self.pin_map[dut_pin]

    def capture(self, dut_pin, count, timeout=2):
        """count pulse lengths of dut_pin in us, high first."""
        ch = self._channel(dut_pin)
        window = min(self.FIRST_WINDOW_S, timeout)
        while True:
            cap = self.backend.capture(ch, window, count + 2)
            lengths = cap.lengths()
            if len(lengths) >= count:
                return lengths[:count]
            if window >= timeout:
                fail(f"{dut_pin}: only {len(lengths)} of {count} pulses within "
                     f"{timeout}s, is it toggling?", timeout=True)
            window = min(window * 4, timeout)

    def measure(self, dut_pin, periods=100, timeout=2):
        """dut_pin's duty (0-1) and mean period in us over ``periods``
        periods (Brent's PulseInProbe.measure)."""
        for attempt in range(self.STALL_RETRIES + 1):
            lengths = self.capture(dut_pin, 2 * periods, timeout)
            pairs = [h + l for h, l in zip(lengths[0::2], lengths[1::2])]
            missed = missed_edges(lengths, statistics.median(pairs))
            if not missed:
                break
            log.warning("%s capture %d missed %d edges", dut_pin, attempt + 1,
                        missed)
        else:
            fail(f"{dut_pin}: all {self.STALL_RETRIES + 1} captures missed "
                 f"edges, last {missed}")
        high = lengths[0::2]
        pairs = [h + l for h, l in zip(high, lengths[1::2])]
        duty = sum(high) / sum(pairs)
        period_us = statistics.mean(pairs)
        log.info("%s %s duty %.2f%% period %.1fus over %d periods", self.name,
                 dut_pin, duty * 100, period_us, periods)
        return duty, period_us

    def count_pulses(self, dut_pin, window):
        """How many edges dut_pin had over ``window`` seconds (0 when it
        held one level), as Brent's counts them."""
        cap = self.backend.capture(self._channel(dut_pin), window, 1_000_000)
        return len(cap.edges_us)

    def _no_stream(self):
        import pytest
        pytest.skip(f"{self.name} ({type(self.backend).__name__}) can't record "
                    f"edges against the host clock")

    def start_record(self, dut_pin, max_pulses):
        """Start a host-clock-aligned recording; returns its time.time()
        start. Skips the test on backends that can't stream."""
        if not hasattr(self.backend, "start_stream"):
            self._no_stream()
        t0 = self.backend.start_stream(self._channel(dut_pin), max_pulses + 2)
        self._recording.add(dut_pin)
        return t0

    def stop_record(self, dut_pin):
        """The recording's pulse lengths, in us, high first."""
        if not hasattr(self.backend, "stop_stream"):
            self._no_stream()
        self._recording.discard(dut_pin)
        cap = self.backend.stop_stream(self._channel(dut_pin))
        if cap.overflowed:
            fail(f"{dut_pin}: recording filled ({len(cap.edges_us)} edges), "
                 f"its end is lost")
        return cap.lengths()

    def level(self, dut_pin):
        return bool(self.backend.level(self._channel(dut_pin)))

    def close(self):
        for dut_pin in list(self._recording):
            try:
                self.backend.stop_stream(self._channel(dut_pin))
            except Exception as e:  # pylint: disable=broad-except
                log.warning("%s: ending recording on %s: %s", self.name,
                            dut_pin, e)
        self._recording.clear()
        self.backend.close()


def wait(seconds):
    """time.sleep, patchable in tests."""
    time.sleep(seconds)

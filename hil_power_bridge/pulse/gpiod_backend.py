"""Backend ``pi_gpio``: the host's own GPIO, timestamped by the kernel
(gpiod v2 edge events). This is Brent's hil_probe.PulseInProbe as one case
of the general probe; its Pi 5 RP1 PCIe keep-alive (hil_probe._PcieKeepAlive,
needed for pulses under ~43us) is reused when his hil_probe is importable.

Config: {"type": "pi_gpio", "pin_map": {"D21": "D16"}, "chip":
"/dev/gpiochip0"}. A channel is a Blinka board pin name ("D16"), "GPIO16"
or a line number.
"""

from __future__ import annotations

import logging
import re
import threading
import time

from .base import Capture, fail

log = logging.getLogger("hil_power_bridge.pulse.gpiod")

DEFAULT_CHIP = "/dev/gpiochip0"
# The kernel's queue of unread edges (gpiod's maximum).
EVENT_BUFFER = 1024
POLL_S = 0.01


def line_number(name):
    """A gpiochip line number for a board pin name, GPIOn or a number."""
    if isinstance(name, int):
        return name
    try:
        import board  # Blinka, as Brent's probe uses
        pin = getattr(board, str(name), None)
        if pin is not None:
            return pin.id
    except (ImportError, NotImplementedError, RuntimeError):
        pass
    m = re.fullmatch(r"(?:GPIO|D)?(\d+)", str(name).upper())
    if not m:
        fail(f"pi_gpio channel {name!r} isn't a board pin, GPIOn or number")
    return int(m.group(1))


class _Recorder:
    """Edges of one line, read by a background thread until stop()."""

    def __init__(self, chip, line, max_edges):
        import gpiod
        from gpiod.line import Clock, Direction, Edge

        self.max_edges = max_edges
        self.edges_ns, self.overflowed = [], False
        self._req = gpiod.request_lines(
            chip, consumer="hil-power-bridge-pulse",
            event_buffer_size=EVENT_BUFFER,
            config={line: gpiod.LineSettings(
                direction=Direction.INPUT, edge_detection=Edge.BOTH,
                event_clock=Clock.MONOTONIC)})
        self.t0 = time.time()
        self.start_ns = time.monotonic_ns()
        self.initial = bool(self._req.get_value(line).value)
        self._stop, self._error = threading.Event(), None
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _read(self, timeout):
        if not self._req.wait_edge_events(timeout):
            return False
        for e in self._req.read_edge_events(EVENT_BUFFER):
            if len(self.edges_ns) >= self.max_edges:
                self.overflowed = True
            else:
                self.edges_ns.append(e.timestamp_ns)
        return True

    def _run(self):
        try:
            while not self._stop.is_set():
                self._read(POLL_S)
            while self._read(0):
                pass
        except Exception as e:  # pylint: disable=broad-except
            self._error = e

    def full(self):
        return len(self.edges_ns) >= self.max_edges

    def stop(self):
        self._stop.set()
        self._thread.join(timeout=2)
        try:
            self._req.release()
        except Exception:  # pylint: disable=broad-except
            pass
        if self._error is not None:
            fail(f"gpiod edge reader failed: {self._error!r}")
        return Capture(self.initial,
                       [(t - self.start_ns) / 1000 for t in self.edges_ns],
                       t0=self.t0, overflowed=self.overflowed)


class GpiodBackend:
    def __init__(self, config):
        self.chip = config.get("chip", DEFAULT_CHIP)
        self.max_edge_hz = config.get("max_edge_hz", 20_000)
        self._streams = {}
        self._keepalive = None

    def channel(self, name):
        return line_number(name)

    def capabilities(self):
        """Kernel-timestamped edges (ns clock, ~1us of jitter with the Pi 5
        keep-alive); the sustained edge rate is bounded by the reader
        thread and the 1024-event kernel queue. Brent's bench measured 5 kHz
        PWM (10k edges/s) reliably; "max_edge_hz" overrides the 20k
        default."""
        from .base import Capabilities
        return Capabilities(kinds=frozenset({"digital"}), channels=28,
                            max_sample_hz=float(self.max_edge_hz),
                            resolution_s=1e-6, host_clock_aligned=True)

    def _keep_awake(self):
        if self._keepalive is None:
            try:
                import hil_probe
                self._keepalive = hil_probe._PcieKeepAlive()
            except (ImportError, AttributeError):
                self._keepalive = False

    def _recorder(self, line, max_edges):
        self._keep_awake()
        self._end(line)
        try:
            return _Recorder(self.chip, line, max_edges)
        except OSError as e:
            fail(f"can't watch {self.chip} line {line}: {e}")

    def _end(self, line):
        rec = self._streams.pop(line, None)
        return rec.stop() if rec else None

    def capture(self, line, window_s, max_edges):
        rec = self._recorder(line, max_edges)
        deadline = time.monotonic() + window_s
        try:
            while time.monotonic() < deadline and not rec.full():
                time.sleep(0.005)
        finally:
            cap = rec.stop()
        return cap

    def start_stream(self, line, max_edges):
        rec = self._recorder(line, max_edges)
        self._streams[line] = rec
        return rec.t0

    def stop_stream(self, line):
        cap = self._end(line)
        if cap is None:
            fail(f"no recording on line {line}")
        return cap

    def level(self, line):
        """With the host pin's pull-down on, so an undriven DUT pin reads
        low (as Brent's level())."""
        import gpiod
        from gpiod.line import Bias, Direction
        self._end(line)
        req = gpiod.request_lines(self.chip, consumer="hil-power-bridge-level",
                                  config={line: gpiod.LineSettings(
                                      direction=Direction.INPUT,
                                      bias=Bias.PULL_DOWN)})
        try:
            time.sleep(0.01)
            return bool(req.get_value(line).value)
        finally:
            req.release()

    def close(self):
        for line in list(self._streams):
            self._end(line)
        if self._keepalive:
            self._keepalive.stop()
        self._keepalive = None

"""Backend ``serial_pulsein``: a microcontroller on USB serial running our
pulse-capture firmware (firmware/pulse_counter/: an Arduino sketch for
ESP32/RP2/SAMD boards, or a CircuitPython code.py using pulseio.PulseIn).

Config: {"type": "serial_pulsein", "port": "/dev/serial/by-id/usb-...",
"pin_map": {"D21": "D5"}}; optional "baud" (115200; ignored by native USB
CDC) and "timeout_s" (on top of each capture's window, default 3).

Line protocol (ASCII, "\\n"-terminated, one reply line per command):

    *IDN?                         -> hil-pulse,<impl>,<version>
    CAP <pin> <window_us> <max>   -> CAP <initial 0|1> <n> <t1> ... <tn>
    LVL? <pin>                    -> 0 | 1
    anything wrong                -> ERR <message>

CAP watches <pin> for up to <window_us> microseconds or until <max> edges,
and replies with the level when it began and each edge's time in us from
then. A PulseIn-based implementation that can't see the time to its first
edge reports t1 = 0; lengths and counts are still right.
"""

from __future__ import annotations

import logging

from .base import Capture, fail

log = logging.getLogger("hil_power_bridge.pulse.serial")

PROTOCOL = "hil-pulse"


def parse_cap(reply):
    """A Capture from a ``CAP <initial> <n> <t1> ...`` reply."""
    parts = reply.split()
    if not parts or parts[0] == "ERR":
        fail(f"pulse counter: {reply!r}")
    if parts[0] != "CAP" or len(parts) < 3:
        fail(f"pulse counter: unexpected reply {reply[:80]!r}")
    initial, n = parts[1] == "1", int(parts[2])
    edges = [float(t) for t in parts[3:]]
    if len(edges) != n:
        fail(f"pulse counter: said {n} edges, sent {len(edges)}")
    return Capture(initial, edges)


class SerialPulseInBackend:
    def __init__(self, config, serial_factory=None):
        self.port = config.get("port")
        if not self.port:
            fail("serial_pulsein pwm_input probe needs a 'port'")
        self.baud = int(config.get("baud", 115200))
        self.timeout_s = float(config.get("timeout_s", 3.0))
        # interrupt/PulseIn edge rates vary by chip and core: 20k edges/s
        # (a 10 kHz square wave) is safe for the Arduino sketch on ESP32,
        # RP2 and SAMD51; set "max_edge_hz" per board when characterised
        self.max_edge_hz = float(config.get("max_edge_hz", 20_000))
        self.channels = int(config.get("channels", 1))
        self._factory = serial_factory
        self._ser = None

    def capabilities(self):
        from .base import Capabilities
        return Capabilities(kinds=frozenset({"digital"}), channels=self.channels,
                            max_sample_hz=self.max_edge_hz, resolution_s=1e-6)

    def _serial(self):
        if self._ser is None:
            if self._factory is None:
                import serial  # pyserial
                self._factory = serial.Serial
            self._ser = self._factory(self.port, self.baud, timeout=self.timeout_s)
            self._ser.reset_input_buffer()
            idn = self._query("*IDN?", self.timeout_s)
            if not idn.startswith(PROTOCOL):
                self.close()
                fail(f"{self.port} isn't a pulse counter: *IDN? -> {idn!r}")
            log.info("pulse counter on %s: %s", self.port, idn)
        return self._ser

    def _query(self, cmd, timeout_s):
        ser = self._ser
        ser.timeout = timeout_s
        ser.write((cmd + "\n").encode())
        line = ser.readline().decode(errors="replace").strip()
        if not line:
            fail(f"pulse counter {self.port}: no reply to {cmd!r} within "
                 f"{timeout_s}s")
        return line

    def channel(self, name):
        name = str(name)
        if not name or any(c.isspace() for c in name):
            fail(f"serial_pulsein channel {name!r} must be one pin name")
        return name

    def capture(self, pin, window_s, max_edges):
        self._serial()
        reply = self._query(f"CAP {pin} {int(window_s * 1e6)} {int(max_edges)}",
                            window_s + self.timeout_s)
        return parse_cap(reply)

    def level(self, pin):
        self._serial()
        reply = self._query(f"LVL? {pin}", self.timeout_s)
        if reply not in ("0", "1"):
            fail(f"pulse counter {self.port}: LVL? {pin} -> {reply!r}")
        return reply == "1"

    def close(self):
        if self._ser is not None:
            try:
                self._ser.close()
            finally:
                self._ser = None

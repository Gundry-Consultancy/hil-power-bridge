"""Host-side UART sensor emulator for Brent's uart/ tests (PMS5003).

The host writes PMS5003 frames out of one of its own serial ports into the
DUT's RX pin (the board entry's uart_sensor ``pin_rx``), optionally through
a mux route selected over the mux API first. The DUT's TX is wired back to
the host's RX but nothing needs to be read: drvUartPm25 only reads.

PMS5003 frame (32 bytes, 9600 8N1): 0x42 0x4D, length 28 (BE u16), 13 BE u16
data words (PM1.0/2.5/10 standard, PM1.0/2.5/10 environmental, particle
counts >0.3/0.5/1.0/2.5/5.0/10 um per 0.1 L, reserved), checksum = sum of
the first 30 bytes (BE u16).

Power map config:

    "uart_emulator": {
      "type": "pms5003",
      "port": "/dev/serial/by-id/usb-...-if00-port0",   # host side TX -> DUT RX
      "baud": 9600,
      "period_s": 1.0,
      "values": {"pm10_standard": 3, "pm25_standard": 5, "pm100_standard": 7},
      "mux": {"url": "http://uart-mux.local:8080", "token_env": "HIL_UART_MUX_TOKEN",
              "group": "uartA", "channel": 0}
    }
"""

from __future__ import annotations

import json
import os
import struct
import threading
import time
import urllib.request
from typing import Any

FIELDS = ("pm10_standard", "pm25_standard", "pm100_standard",
          "pm10_env", "pm25_env", "pm100_env",
          "particles_03um", "particles_05um", "particles_10um",
          "particles_25um", "particles_50um", "particles_100um")

DEFAULT_VALUES = {"pm10_standard": 3, "pm25_standard": 5, "pm100_standard": 7,
                  "pm10_env": 3, "pm25_env": 5, "pm100_env": 7,
                  "particles_03um": 600, "particles_05um": 180, "particles_10um": 40,
                  "particles_25um": 6, "particles_50um": 2, "particles_100um": 1}


def pms5003_frame(values: dict[str, int] | None = None, *, corrupt: bool = False) -> bytes:
    v = {**DEFAULT_VALUES, **(values or {})}
    words = [int(v[f]) & 0xFFFF for f in FIELDS] + [0]  # + reserved
    body = b"\x42\x4d" + struct.pack(">H", 28) + struct.pack(">13H", *words)
    checksum = sum(body) & 0xFFFF
    if corrupt:
        checksum ^= 0x0001
    return body + struct.pack(">H", checksum)


def parse_pms5003_frame(frame: bytes) -> dict[str, int]:
    if len(frame) != 32 or frame[:2] != b"\x42\x4d":
        raise ValueError("not a PMS5003 frame")
    if struct.unpack(">H", frame[30:32])[0] != (sum(frame[:30]) & 0xFFFF):
        raise ValueError("bad checksum")
    words = struct.unpack(">13H", frame[4:30])
    return dict(zip(FIELDS, words))


def select_mux_route(mux: dict[str, Any], opener=None) -> None:
    """POST {url}/api/groups/{group}/select/{channel} (break-before-make).
    NOTE: today's mux API isolates EVERY group first, so this mux must be a
    separate instance from the I2C strand mux (see REVIEW.md)."""
    opener = opener or urllib.request.urlopen
    req = urllib.request.Request(
        f"{mux['url'].rstrip('/')}/api/groups/{mux['group']}/select/{int(mux['channel'])}",
        data=b"{}", method="POST")
    req.add_header("Content-Type", "application/json")
    token = mux.get("token") or (os.environ.get(mux["token_env"]) if mux.get("token_env") else None)
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    with opener(req, timeout=10) as resp:
        json.loads(resp.read() or b"{}")


class Pms5003Emulator:
    """Streams frames every period_s. pause() (registered as one of Brent's
    pre-power hooks) stops the frames and holds TX low with a serial break,
    so an idle-high adapter TX doesn't back-power a DUT that is switched off.
    Frames resume once is_dut_powered() has been true for stable_s, at
    least min_pause_s after the pause. Hardware: still fit ~1 kohm in
    series on emulator TX -> DUT RX."""

    def __init__(self, port: str, baud: int = 9600, period_s: float = 1.0,
                 values: dict[str, int] | None = None, mux: dict | None = None,
                 serial_factory=None, is_dut_powered=None, min_pause_s: float = 1.0,
                 stable_s: float = 2.0):
        self.port, self.baud, self.period_s = port, baud, period_s
        self.is_dut_powered = is_dut_powered or (lambda: True)
        self.min_pause_s, self.stable_s = min_pause_s, stable_s
        self._paused_at: float | None = None
        self._powered_since: float | None = None
        self._lock = threading.Lock()
        self.pauses = 0
        self.values = values
        self.mux = mux
        self._serial_factory = serial_factory
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._ser = None
        self.frames_sent = 0

    def start(self) -> "Pms5003Emulator":
        if self.mux:
            select_mux_route(self.mux)
        if self._serial_factory is None:
            import serial  # pyserial

            self._serial_factory = lambda: serial.Serial(self.port, self.baud, timeout=0)
        self._ser = self._serial_factory()
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="pms5003-emulator", daemon=True)
        self._thread.start()
        return self

    def pause(self) -> None:
        with self._lock:
            self._paused_at = time.monotonic()
            self._powered_since = None
            self.pauses += 1
            ser = self._ser
        if ser is not None:
            try:
                ser.break_condition = True  # TX low while the DUT may be off
            except (AttributeError, OSError):
                pass

    def _may_send(self) -> bool:
        with self._lock:
            if self._paused_at is None:
                return True
            now = time.monotonic()
            if now - self._paused_at < self.min_pause_s or not self.is_dut_powered():
                self._powered_since = None
                return False
            if self._powered_since is None:
                self._powered_since = now
            if now - self._powered_since < self.stable_s:
                return False
            self._paused_at = None
        try:
            self._ser.break_condition = False
        except (AttributeError, OSError):
            pass
        return True

    def _run(self) -> None:
        frame = pms5003_frame(self.values)
        while not self._stop.is_set():
            if self._may_send():
                self._ser.write(frame)
                self.frames_sent += 1
                self._stop.wait(self.period_s)
            else:
                self._stop.wait(0.1)

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=5)
        if self._ser is not None:
            self._ser.close()
            self._ser = None


def emulator_from_config(cfg: dict[str, Any]) -> Pms5003Emulator:
    kind = cfg.get("type", "pms5003")
    if kind != "pms5003":
        raise ValueError(f"uart_emulator type {kind!r} not supported yet")
    return Pms5003Emulator(cfg["port"], int(cfg.get("baud", 9600)), float(cfg.get("period_s", 1.0)),
                           cfg.get("values"), cfg.get("mux"))

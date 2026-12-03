"""Backend ``sump``: any logic analyser speaking the SUMP / Open Bench Logic
Sniffer serial protocol, which covers the Bus Pirate 5/6/7 (its SUMP
"logic analyzer" binary mode, on its second CDC port), RP2040/RP2350
SUMP firmwares (pico-sump and friends), ESP32 SUMP sniffers, and P4HIL or
WCH boards that expose one.

Config: {"type": "sump", "port": "/dev/serial/by-id/...-if03",
"pin_map": {"D21": 0}}; optional "baud" (115200), "clock_hz" (the divider
base, 100 MHz per the protocol), "max_rate_hz" and "depth" (sample memory;
read from the device's metadata when it reports them, else 1 MHz / 32768),
"timeout_s" (3).

Only 8 channels (group 0) are captured; a channel is 0-7, "D0"-"D7" or
"CH0"-"CH7". Captures trigger immediately (mask 0), so a window fits in
``depth`` samples at the highest rate that does. The read timeout is the
capture time + the bytes over "link_bytes_per_s" (when set: e.g. USB/IP
over Wi-Fi) + "timeout_s"; a short read resets the device and drains what
it still sends, so the next capture can't start on stale bytes.

Profiles ("profile": "ols" | "esp_perfetto", auto-detected):
- ols: the OLS spec. Divider base 100 MHz, newest sample first, one byte a
  sample for 8 channels.
- esp_perfetto: adafruit/esp-perfetto-logic (the esp-usbip-bridge / P4HIL
  logic analyser, read from its sump.c). Its metadata key 0x05 lists
  "0x85:ext_read_count,...". Divider base = its max rate (key 0x23), oldest
  sample first, samples packed LSB-first at a power-of-two width covering
  its highest used channel (4 bits for its default D0-D3), and an exact
  read count through 0x85. "gpio_map" {channel: gpio} remaps its channels
  with 0x83; "data_width" overrides the width.
"""

from __future__ import annotations

import logging
import re
import struct
import time

from .base import Capture, edges_from_samples, fail

log = logging.getLogger("hil_power_bridge.pulse.sump")

RESET, RUN, ID, METADATA, SET_FORMAT = 0x00, 0x01, 0x02, 0x04, 0x05
SET_DIVIDER, SET_COUNTS, SET_FLAGS = 0x80, 0x81, 0x82
# esp-perfetto-logic extensions
SET_PIN_MAP, SET_READ_COUNT_EXT = 0x83, 0x85
ESP_PERFETTO_MARK = "ext_read_count"
ESP_PERFETTO_DEFAULT_WIDTH = 4   # its Kconfig default maps D0-D3
# its fallback buffer when it reports no PSRAM sample memory
ESP_PERFETTO_SRAM_BYTES = 16 * 1024
# never ask for more than this in one capture (a 20 ms window at 50 MHz)
ESP_PERFETTO_MAX_SAMPLES = 1_000_000
TRIG_MASK, TRIG_VALUES, TRIG_CONFIG = 0xC0, 0xC1, 0xC2
# flags: disable channel groups 1-3, keeping 8 channels, 1 byte a sample
FLAGS_8CH = 0x38
# trigger config: start the capture (stage 0 armed, mask 0 = immediately)
TRIG_START = 0x08000000
DEFAULT_CLOCK_HZ = 100_000_000
DEFAULT_MAX_RATE_HZ = 1_000_000
DEFAULT_DEPTH = 32768
MAX_COUNT_SAMPLES = 4 * 65536   # the 16-bit read count, in 4-sample units


def long_cmd(op, value):
    return bytes([op]) + struct.pack("<I", value & 0xFFFFFFFF)


def parse_metadata(data):
    """SUMP metadata bytes -> {key: value} (strings 0x01-0x1F, uint32 BE
    0x20-0x3F, uint8 0x40-0x5F, ended by 0x00)."""
    out, i = {}, 0
    while i < len(data):
        key = data[i]
        i += 1
        if key == 0x00:
            break
        if key < 0x20:
            end = data.index(0, i) if 0 in data[i:] else len(data)
            out[key] = data[i:end].decode(errors="replace")
            i = end + 1
        elif key < 0x40:
            out[key] = struct.unpack(">I", data[i:i + 4])[0]
            i += 4
        elif key < 0x60:
            out[key] = data[i]
            i += 1
        else:
            break
    return out


def unpack(data, width, samples, newest_first):
    """Sample ints (oldest first) from SUMP data: one byte each (width 8),
    two bytes LE (16), or packed LSB-first (1/2/4)."""
    if width == 8:
        out = list(data[:samples])
    elif width == 16:
        out = [data[2 * i] | (data[2 * i + 1] << 8) for i in range(samples)]
    else:
        mask, per_byte = (1 << width) - 1, 8 // width
        out = [(data[i // per_byte] >> ((i % per_byte) * width)) & mask
               for i in range(samples)]
    return out[::-1] if newest_first else out


def data_bytes(samples, width):
    if width >= 16:
        return samples * 2
    if width == 8:
        return samples
    return (samples * width + 7) // 8


def plan(window_s, clock_hz, max_rate_hz, depth, max_count=MAX_COUNT_SAMPLES):
    """(divider, rate_hz, samples) covering window_s within depth."""
    depth = min(depth, max_count)
    rate = min(max_rate_hz, depth / max(window_s, 1e-6))
    divider = max(0, int(clock_hz / rate + 0.999999) - 1)
    rate = clock_hz / (divider + 1)
    samples = min(depth, int(window_s * rate) + 4)
    samples = max(16, (samples + 3) // 4 * 4)
    return divider, rate, samples


class SumpBackend:
    def __init__(self, config, serial_factory=None):
        self.port = config.get("port")
        if not self.port:
            fail("sump pwm_input probe needs a 'port'")
        self.baud = int(config.get("baud", 115200))
        self.timeout_s = float(config.get("timeout_s", 3.0))
        # throughput of the link the samples come over, for the read
        # timeout: None = a local serial port, fast enough not to matter
        link = config.get("link_bytes_per_s")
        self.link_bytes_per_s = float(link) if link else None
        self.clock_hz = config.get("clock_hz")
        self.max_rate_hz = config.get("max_rate_hz")
        self.depth = config.get("depth")
        self.profile = config.get("profile")
        self.gpio_map = {int(k): int(v) for k, v in
                         (config.get("gpio_map") or {}).items()}
        self.width = config.get("data_width")
        self._factory = serial_factory
        self._ser = None

    def _open(self):
        """The serial port to use (subclasses may discover it)."""
        return self.port

    def capabilities(self):
        """Its max sample rate (from the device's metadata once opened).
        The resolution is the best case: a window longer than depth / max
        rate is sampled slower (see plan())."""
        from .base import Capabilities
        try:
            self._serial()
        except Exception:  # pylint: disable=broad-except
            pass
        rate = float(self.max_rate_hz or DEFAULT_MAX_RATE_HZ)
        return Capabilities(kinds=frozenset({"digital"}),
                            channels=8 if self.width in (None, 8) else self.width,
                            max_sample_hz=rate, resolution_s=1 / rate,
                            decode=True)

    def channel(self, name):
        m = re.fullmatch(r"(?:D|CH)?([0-7])", str(name).upper())
        if not m:
            fail(f"sump channel {name!r} must be 0-7 / D0-D7")
        return int(m.group(1))

    def _serial(self):
        if self._ser is None:
            if self._factory is None:
                import serial
                self._factory = serial.Serial
            self.port = self._open()
            ser = self._ser = self._factory(self.port, self.baud,
                                            timeout=self.timeout_s)
            ser.write(bytes([RESET] * 5))
            ser.reset_input_buffer()
            ser.write(bytes([ID]))
            ident = ser.read(4)
            if ident != b"1ALS":
                self.close()
                fail(f"{self.port} isn't a SUMP device: ID -> {ident!r}")
            meta = {}
            try:
                ser.write(bytes([METADATA]))
                ser.timeout = 0.5
                meta = parse_metadata(ser.read(512))
            except Exception:  # pylint: disable=broad-except
                pass
            ser.timeout = self.timeout_s
            if self.profile is None:
                self.profile = ("esp_perfetto"
                                if ESP_PERFETTO_MARK in str(meta.get(0x05, ""))
                                else "ols")
            self.max_rate_hz = float(self.max_rate_hz or meta.get(0x23)
                                     or DEFAULT_MAX_RATE_HZ)
            if self.profile == "esp_perfetto":
                # its divider divides its max rate
                self.clock_hz = float(self.clock_hz or self.max_rate_hz)
                for ch, gpio in sorted(self.gpio_map.items()):
                    ser.write(bytes([SET_PIN_MAP, ch, gpio & 0xFF, 0, 0]))
                top = max(self.gpio_map, default=ESP_PERFETTO_DEFAULT_WIDTH - 1)
                width = 1
                while width <= top:
                    width <<= 1
                self.width = int(self.width or max(width, 1))
                # its sample memory (key 0x21) is the free PSRAM in bytes,
                # or 0 when it fell back to its 16 KB internal SRAM buffer
                # (the S31, whose internal DMA RAM is also tight)
                mem = int(meta.get(0x21) or 0) or ESP_PERFETTO_SRAM_BYTES
                self.depth = int(self.depth or min(
                    ESP_PERFETTO_MAX_SAMPLES, mem * 8 // self.width))
            else:
                self.clock_hz = float(self.clock_hz or DEFAULT_CLOCK_HZ)
                self.depth = int(self.depth or meta.get(0x21) or DEFAULT_DEPTH)
                self.width = 8
            log.info("SUMP %s %s (%s): %.0f Hz max, %d samples, %d-bit",
                     self.port, meta.get(0x01, "?"), self.profile,
                     self.max_rate_hz, self.depth, self.width)
        return self._ser

    def _run(self, window_s):
        """One capture. A port that vanished mid-run (a bridge rebooted and
        its usbip link reset, a board unplugged) is a probe error, and the
        dead port is dropped so the next call reopens it."""
        try:
            return self._run_once(window_s)
        except OSError as e:   # pyserial's SerialException / PortNotOpenError
            dead = self._ser
            self._ser = None
            try:
                if dead is not None:
                    dead.close()
            except Exception:  # pylint: disable=broad-except
                pass
            fail(f"SUMP {self.port}: the port went away mid-capture "
                 f"({type(e).__name__}: {e}); reattach it and retry")

    def _run_once(self, window_s):
        ser = self._serial()
        esp = self.profile == "esp_perfetto"
        divider, rate, samples = plan(
            window_s, self.clock_hz, self.max_rate_hz, self.depth,
            max_count=self.depth if esp else MAX_COUNT_SAMPLES)
        count = min(samples // 4, 65536) - 1
        ser.write(long_cmd(SET_DIVIDER, divider))
        ser.write(long_cmd(SET_COUNTS, count | (count << 16)))
        if esp:
            ser.write(long_cmd(SET_READ_COUNT_EXT, samples))
        ser.write(long_cmd(SET_FLAGS, FLAGS_8CH))
        ser.write(long_cmd(TRIG_MASK, 0))
        ser.write(long_cmd(TRIG_VALUES, 0))
        ser.write(long_cmd(TRIG_CONFIG, TRIG_START))
        ser.write(bytes([RUN]))
        need = data_bytes(samples, self.width)
        # capture time + transfer time at the link's throughput + slack
        transfer_s = need / self.link_bytes_per_s if self.link_bytes_per_s else 0
        ser.timeout = samples / rate + transfer_s + self.timeout_s
        data = ser.read(need)
        ser.timeout = self.timeout_s
        if len(data) < need:
            self._drain()
            fail(f"SUMP {self.port}: {len(data)} of {need} bytes "
                 f"({samples} samples) within {samples / rate + transfer_s + self.timeout_s:.1f}s"
                 + (f" at {self.link_bytes_per_s / 1024:g} KiB/s" if self.link_bytes_per_s else ""))
        # OLS sends the newest sample first; esp-perfetto-logic the oldest
        return unpack(data, self.width, samples, newest_first=not esp), 1e6 / rate

    def _drain(self, quiet_s=0.5, limit_s=30.0):
        """After a short read, reset the device and discard what it still
        sends, so the next capture doesn't start on a stale tail."""
        ser = self._ser
        try:
            ser.write(bytes([RESET] * 5))
            ser.timeout = quiet_s
            deadline = time.monotonic() + limit_s
            while time.monotonic() < deadline and ser.read(4096):
                pass
        except Exception:  # pylint: disable=broad-except
            pass
        finally:
            ser.timeout = self.timeout_s

    def capture(self, ch, window_s, max_edges):
        samples, period_us = self._run(window_s)
        cap = edges_from_samples(samples, ch, period_us)
        if len(cap.edges_us) > max_edges:
            cap.edges_us = cap.edges_us[:max_edges]
        return cap

    def level(self, ch):
        samples, _ = self._run(1e-4)
        return bool(samples[-1] & (1 << ch))

    def close(self):
        if self._ser is not None:
            try:
                self._ser.write(bytes([RESET] * 5))
                self._ser.close()
            except Exception:  # pylint: disable=broad-except
                pass
            self._ser = None

"""Backend ``p4hil``: an ESP32-P4 HIL board (tannewt's adafruit/esp-harness
"P4HIL", as built into esp-usbip-bridge's p4hil config). Edge timing comes
from its esp-perfetto-logic SUMP analyser (the esp_usbip_bridge backend:
VID:PID CAFE:4001); esp-harness itself has no measurement commands, only
``GPIO:READ? <pin>`` (checked 2026-12-02), which this uses for level() when
an SCPI port is given.

Config: {"type": "p4hil", "pin_map": {"D21": 0}, "gpio_map": {"0": 10},
"scpi_port": "/dev/ttyACM1", "scpi_pins": {"0": 10}}. "scpi_pins" maps an
analyser channel to the harness GPIO wired to the same DUT pin; without
"scpi_port", level() comes from a short capture. Other keys as for
esp_usbip_bridge / sump.
"""

from __future__ import annotations

from .base import fail
from .usbip_bridge import UsbipBridgeBackend


class P4HilBackend(UsbipBridgeBackend):
    def __init__(self, config, serial_factory=None, list_ports=None):
        super().__init__(config, serial_factory=serial_factory,
                         list_ports=list_ports)
        self.scpi_port = config.get("scpi_port")
        self.scpi_pins = {int(k): v for k, v in
                          (config.get("scpi_pins") or {}).items()}
        self._scpi = None

    def _harness(self):
        if self._scpi is None:
            factory = self._factory
            if factory is None:
                import serial
                factory = serial.Serial
            self._scpi = factory(self.scpi_port, 115200, timeout=self.timeout_s)
            self._scpi.write(b"*IDN?\n")
            idn = self._scpi.readline().decode(errors="replace").strip()
            if "esp-harness" not in idn:
                fail(f"{self.scpi_port} isn't an esp-harness: *IDN? -> {idn!r}")
        return self._scpi

    def level(self, ch):
        if not self.scpi_port or ch not in self.scpi_pins:
            return super().level(ch)
        h = self._harness()
        h.write(f"GPIO:READ? {self.scpi_pins[ch]}\n".encode())
        reply = h.readline().decode(errors="replace").strip()
        if reply not in ("0", "1"):
            fail(f"esp-harness GPIO:READ? {self.scpi_pins[ch]} -> {reply!r}")
        return reply == "1"

    def close(self):
        super().close()
        if self._scpi is not None:
            try:
                self._scpi.close()
            finally:
                self._scpi = None

"""Backend ``esp_usbip_bridge``: the logic analyser an esp-usbip-bridge
serves as a virtual USB/IP device: "ESP Perfetto Logic Analyzer", VID:PID
CAFE:4001, adafruit/esp-perfetto-logic (PARLIO RX capture, SUMP protocol
with Perfetto extensions, up to 80 MHz, 16 channels; D0-D3 default to
GPIO10-13). Once attached with usbip it is a CDC-ACM port on this host,
spoken to by the SUMP backend's esp_perfetto profile.

Where it exists (checked 2026-12-02 across the bridge's branches):
CONFIG_USBIP_VIRTUAL_LOGIC_ANALYZER is on in the default and p4hil
sdkconfigs (ESP32-P4 bridges) and OFF on the S31 coreboard ("the
esp-perfetto-logic components are only pulled in on esp32p4"). So an S31
bridge has no logic capture until that is ported: the API extension this
backend is waiting for. With both virtual devices on, the analyser is
USB/IP busid 2-1 and the esp-harness SCPI device 2-2.

Config: {"type": "esp_usbip_bridge", "pin_map": {"D21": 0},
"gpio_map": {"0": 10}}; the port is found by VID:PID unless "port" names
it; "serial_number" picks one of several analysers. Other keys as for
``sump``.
"""

from __future__ import annotations

from .base import fail
from .sump import SumpBackend

VID, PID = 0xCAFE, 0x4001


def find_port(vid=VID, pid=PID, serial_number=None, list_ports=None):
    """The device path of the USB serial port with vid:pid (and
    serial_number, when given)."""
    if list_ports is None:
        from serial.tools import list_ports as lp
        list_ports = lp.comports
    found = [p for p in list_ports()
             if p.vid == vid and p.pid == pid
             and (serial_number is None or p.serial_number == serial_number)]
    if not found:
        fail(f"no USB device {vid:04x}:{pid:04x} on this host: attach the "
             f"bridge's logic analyser with usbip first (busid 2-1 on a P4 "
             f"bridge; S31 bridges don't build it yet)")
    if len(found) > 1:
        fail(f"{len(found)} devices {vid:04x}:{pid:04x}; set 'serial_number' "
             f"or 'port': {[p.device for p in found]}")
    return found[0].device


class UsbipBridgeBackend(SumpBackend):
    def __init__(self, config, serial_factory=None, list_ports=None):
        super().__init__({**config, "port": config.get("port") or "auto",
                          "profile": config.get("profile", "esp_perfetto")},
                         serial_factory=serial_factory)
        self._explicit = config.get("port")
        self._serial_number = config.get("serial_number")
        self._list_ports = list_ports
        self.decode = True

    def _open(self):
        return self._explicit or find_port(serial_number=self._serial_number,
                                           list_ports=self._list_ports)

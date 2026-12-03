"""Backend ``esp_usbip_bridge``: the logic analyser an esp-usbip-bridge
serves as a virtual USB/IP device: "ESP Perfetto Logic Analyzer", VID:PID
CAFE:4001, adafruit/esp-perfetto-logic (PARLIO RX capture, SUMP protocol
with Perfetto extensions, up to 80 MHz, 16 channels). Once attached with
usbip it is a CDC-ACM port on this host, spoken to by the SUMP backend's
esp_perfetto profile.

Where it exists: CONFIG_USBIP_VIRTUAL_LOGIC_ANALYZER is on in the ESP32-P4
builds (default, p4hil; D0-D3 = GPIO10-13). As of 2026-12-02 an S31 port
is in progress on tyeth/esp-usbip-bridge claude/s31-logic-analyzer (D0-D3 =
GPIO38/39/40/42 proposed; PARLIO RX ports unchanged). Builds that have it
advertise it in ``GET /api/capabilities`` (no auth)::

    features.logic_analyzer: {version, protocol: "sump", max_rate_hz,
                              channels, default_gpios, usbip_busid,
                              vid_pid: "cafe:4001", max_samples?}

``max_samples`` (optional) caps one capture; otherwise the depth comes
from the SUMP metadata's sample memory (0 means its 16 KB SRAM buffer).

With both virtual devices on, the analyser takes the first virtual busid
(2-1) and the esp-harness SCPI device the next (2-2).

Config: {"type": "esp_usbip_bridge", "pin_map": {"D21": 0}}, plus
- "url": the bridge (e.g. "http://usbip-s31-d19bee.local"): its
  capabilities give the analyser's vid:pid, busid and max rate, and a bridge
  without the feature is reported as such;
- "port" (skip discovery), "serial_number" (pick one of several),
  "gpio_map" {"0": 38} (remap channels), other keys as for ``sump``.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request

from .base import fail
from .sump import SumpBackend

VID, PID = 0xCAFE, 0x4001
DEFAULT_BUSID = "2-1"
# USB/IP CDC over Wi-Fi moved 10-25 KiB/s on the S31 (2026-12-03); budget
# the read timeout at the slow end ("link_bytes_per_s" overrides, e.g. lower
# over Tailscale), so a full 56 KB capture gets ~7 s plus slack
USBIP_LINK_BYTES_PER_S = 8 * 1024


def logic_analyzer_feature(url, opener=urllib.request.urlopen, timeout_s=5.0):
    """The bridge's ``features.logic_analyzer`` from GET /api/capabilities,
    or None when its build has no analyser."""
    try:
        with opener(url.rstrip("/") + "/api/capabilities", timeout=timeout_s) as r:
            caps = json.loads(r.read() or b"{}")
    except (urllib.error.URLError, OSError, ValueError) as e:
        fail(f"bridge {url}: can't read /api/capabilities: {e}")
    return (caps.get("features") or {}).get("logic_analyzer")


def parse_vid_pid(text):
    try:
        vid, pid = str(text).split(":")
        return int(vid, 16), int(pid, 16)
    except ValueError:
        fail(f"bad vid_pid {text!r} (want 'cafe:4001')")


def find_port(vid=VID, pid=PID, serial_number=None, list_ports=None,
              busid=DEFAULT_BUSID, bridge=None):
    """The device path of the USB serial port with vid:pid (and
    serial_number, when given)."""
    if list_ports is None:
        from serial.tools import list_ports as lp
        list_ports = lp.comports
    found = [p for p in list_ports()
             if p.vid == vid and p.pid == pid
             and (serial_number is None or p.serial_number == serial_number)]
    if not found:
        import urllib.parse
        host = (urllib.parse.urlparse(bridge).hostname or bridge) if bridge \
            else "<bridge>"
        fail(f"no USB device {vid:04x}:{pid:04x} on this host: attach the "
             f"bridge's logic analyser with usbip first "
             f"(usbip attach -r {host} -b {busid})")
    if len(found) > 1:
        fail(f"{len(found)} devices {vid:04x}:{pid:04x}; set 'serial_number' "
             f"or 'port': {[p.device for p in found]}")
    return found[0].device


class UsbipBridgeBackend(SumpBackend):
    def __init__(self, config, serial_factory=None, list_ports=None,
                 opener=urllib.request.urlopen):
        super().__init__({**config, "port": config.get("port") or "auto",
                          "profile": config.get("profile", "esp_perfetto"),
                          "link_bytes_per_s": config.get(
                              "link_bytes_per_s", USBIP_LINK_BYTES_PER_S)},
                         serial_factory=serial_factory)
        self._explicit = config.get("port")
        self._serial_number = config.get("serial_number")
        self._list_ports = list_ports
        self.url = config.get("url")
        self._opener = opener
        self.feature = None
        self.decode = True

    def _open(self):
        vid, pid, busid = VID, PID, DEFAULT_BUSID
        if self.url:
            self.feature = logic_analyzer_feature(self.url, self._opener)
            if not self.feature:
                fail(f"bridge {self.url} advertises no logic_analyzer feature: "
                     f"its build lacks CONFIG_USBIP_VIRTUAL_LOGIC_ANALYZER")
            vid, pid = parse_vid_pid(self.feature.get("vid_pid", "cafe:4001"))
            busid = self.feature.get("usbip_busid", busid)
            if self.max_rate_hz is None and self.feature.get("max_rate_hz"):
                self.max_rate_hz = float(self.feature["max_rate_hz"])
            if self.depth is None and self.feature.get("max_samples"):
                self.depth = int(self.feature["max_samples"])
        return self._explicit or find_port(vid, pid, self._serial_number,
                                           self._list_ports, busid, self.url)

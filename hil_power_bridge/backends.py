"""Power backends. Each has on(target), off(target), optionally
cycle(target, off_s) and status(target), and a ``remote`` flag (True when it
doesn't act on this host's USB tree, so the sysfs hub check is skipped).

Types (the "type" in a power map backend config):

  uhubctl     real uhubctl, per-port power switching hubs (ppps)
  solenoid    tyeth's MCP23017 solenoid driver pressing a hub's per-port
              soft-latch buttons, via the controller's solenoid_hub_cli.py
              (locally, or over ssh)
  esp_bridge  ESP32-S31 (or other) esp-usbip-bridge hub-port power over HTTP
  controller  the HIL controller (PROPOSED /v1/devices/{id}/power route)
  command     any shell command per action (relay boards, Tasmota/Shelly
              plugs, ykush, ...), templated with the target's fields
  esptool     reset-only fallback: cycle = esptool hard/watchdog reset;
              on is a no-op, off raises (it cannot cut power)
  fake        records calls (tests, dry runs); optional JSONL log file
"""

from __future__ import annotations

import json
import re
import os
import shlex
import shutil
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from .core import PowerError, Target

SHIM_MARKER = "hil_power_bridge uhubctl shim"


def _run(cmd: list[str], timeout: float = 60) -> str:
    try:
        r = subprocess.run(cmd, check=True, capture_output=True, text=True, timeout=timeout)
    except OSError as e:
        raise PowerError(f"cannot run {cmd[0]}: {e}") from e
    except subprocess.TimeoutExpired as e:
        raise PowerError(f"timed out: {' '.join(cmd)}") from e
    except subprocess.CalledProcessError as e:
        raise PowerError(f"{' '.join(cmd)} failed (exit {e.returncode}):\n{e.stdout}{e.stderr}") from e
    return r.stdout


def _fmt(template: str, target: Target, **extra: Any) -> str:
    fields = {"id": target.id, "usb_path": target.usb_path or "",
              "serial_port": target.serial_port or "", **target.params, **extra}
    if target.hub_port:
        fields.setdefault("hub", target.hub_port[0])
        fields.setdefault("port", target.hub_port[1])
    return template.format(**fields)


class UhubctlBackend:
    """Real uhubctl. Refuses to call the shim (recursion guard)."""

    remote = False

    def __init__(self, path: str = "/usr/sbin/uhubctl", sudo: bool = True, run=_run):
        self.path = path
        self.sudo = sudo
        self._run = run

    def _tool(self) -> str:
        tool = shutil.which(self.path) or self.path
        try:
            head = Path(tool).read_bytes()[:4096]
        except OSError:
            head = b""
        if SHIM_MARKER.encode() in head:
            raise PowerError(f"uhubctl backend points at the hil_power_bridge shim ({tool}); "
                             "set an absolute path to the real uhubctl")
        return tool

    def _location(self, target: Target) -> tuple[str, int]:
        hub = target.params.get("hub")
        port = target.params.get("port")
        if hub is not None and port is not None:
            return str(hub), int(port)
        if target.hub_port is None:
            raise PowerError(f"{target.id}: uhubctl needs usb_path or hub/port")
        return target.hub_port

    def _call(self, target: Target, action: str, delay: float | None = None) -> str:
        hub, port = self._location(target)
        args = ["-l", hub, "-p", str(port), "-a", action]
        if delay is not None:
            args += ["-d", str(delay)]
        tool = self._tool()
        return self._run((["sudo", "-n"] if self.sudo else []) + [tool, *args])

    def on(self, target: Target) -> None:
        self._call(target, "on")

    def off(self, target: Target) -> None:
        self._call(target, "off")

    def cycle(self, target: Target, off_s: float) -> None:
        self._call(target, "cycle", off_s)

    def status(self, target: Target) -> str:
        hub, port = self._location(target)
        out = self._run((["sudo", "-n"] if self.sudo else []) + [self._tool(), "-l", hub, "-p", str(port)])
        return "off" if " off" in out else "power"


class SolenoidBackend:
    """controller scripts/solenoid_hub_cli.py: channel = target 'channel'.

    Mirrors the controller's SolenoidHubAdapter: OFF is pressed ``presses``
    times ``gap_s`` apart (a latching solenoid can miss one), ON is a short
    pulse. ``ssh`` (e.g. "pi@192.168.1.204") runs the CLI on another host.
    """

    def __init__(self, cli: str = "/opt/hil/solenoid_hub_cli.py", python: str = "python3",
                 ssh: str | None = None, ssh_key: str | None = None,
                 i2c_address: str | None = None, sudo: bool = False,
                 off_hold_s: float = 1.0, presses: int = 2, gap_s: float = 0.12,
                 post_off_s: float = 0.0, run=_run, sleep=time.sleep):
        self.cli, self.python, self.ssh, self.ssh_key = cli, python, ssh, ssh_key
        self.i2c_address, self.sudo = i2c_address, sudo
        self.off_hold_s, self.presses, self.gap_s, self.post_off_s = off_hold_s, presses, gap_s, post_off_s
        self._run, self._sleep = run, sleep
        self.remote = ssh is not None

    def _channel(self, target: Target) -> int:
        ch = target.params.get("channel")
        if ch is None:
            raise PowerError(f"{target.id}: solenoid backend needs 'channel'")
        return int(ch)

    def _cmd(self, *args: str) -> list[str]:
        cmd = (["sudo", "-n"] if self.sudo else []) + [self.python, self.cli]
        if self.i2c_address:
            cmd += ["--i2c-address", str(self.i2c_address)]
        cmd += list(args)
        if self.ssh:
            ssh = ["ssh", "-o", "BatchMode=yes"]
            if self.ssh_key:
                ssh += ["-i", self.ssh_key]
            return [*ssh, self.ssh, " ".join(shlex.quote(c) for c in cmd)]
        return cmd

    def on(self, target: Target) -> None:
        self._run(self._cmd("port_on", str(self._channel(target))))

    def off(self, target: Target) -> None:
        ch = str(self._channel(target))
        for i in range(max(1, self.presses)):
            if i:
                self._sleep(self.gap_s)
            self._run(self._cmd("port_off", ch, "--off-duration", str(self.off_hold_s)))
        if self.post_off_s > 0:
            self._sleep(self.post_off_s)

    def cycle(self, target: Target, off_s: float) -> None:
        self.off(target)
        self._sleep(off_s)
        self.on(target)


class EspBridgeBackend:
    """esp-usbip-bridge hub-port power: POST /api/ports/{port}/on|off {"force"}.

    The target's ``port`` param (default: its usb_path) is the BRIDGE-side hub
    port path (controller ``hub_port_path``). 409 = ganged hub or a port that
    leads to another hub (set ``force``); 202 = pending, polled via
    GET /api/usb/hubs until the port's power matches.
    After power returns, a USB/IP-attached tty is gone on the receiving host.
    With ``usbip_reattach`` on (backend config, or the target's param), ``on()``
    waits up to ``enum_timeout_s`` for the bridge to list the device again
    (GET /api/usb/devices/{busid}) and then runs ``attach_cmd`` on this host.
    ``attach_cmd`` is an argv list with ``{server}`` (the bridge's host) and
    ``{busid}`` placeholders; "already attached"/"busy" answers count as done.
    """

    remote = True

    DEFAULT_ATTACH_CMD = ["sudo", "-n", "usbip", "attach", "-r", "{server}", "-b", "{busid}"]

    def __init__(self, url: str, token_env: str | None = None, token: str | None = None,
                 force: bool = False, timeout_s: float = 10.0, pending_timeout_s: float = 10.0,
                 usbip_reattach: bool = False, attach_cmd: list[str] | None = None,
                 enum_timeout_s: float = 20.0, opener=None, sleep=time.sleep, runner=None):
        self.url = url.rstrip("/")
        self.token = token or (os.environ.get(token_env) if token_env else None)
        self.force = force
        self.timeout_s = timeout_s
        self.pending_timeout_s = pending_timeout_s
        self.usbip_reattach = usbip_reattach
        self.attach_cmd = list(attach_cmd or self.DEFAULT_ATTACH_CMD)
        self.enum_timeout_s = enum_timeout_s
        self._open = opener or urllib.request.urlopen
        self._sleep = sleep
        self._run = runner or (lambda argv: subprocess.run(argv, capture_output=True, text=True,
                                                            timeout=30))

    def _request(self, method: str, path: str, body: dict | None = None) -> tuple[int, Any]:
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.url + path, data=data, method=method)
        req.add_header("Content-Type", "application/json")
        if self.token:
            req.add_header("Authorization", f"Bearer {self.token}")
        try:
            with self._open(req, timeout=self.timeout_s) as resp:
                raw = resp.read()
                status = resp.status
        except urllib.error.HTTPError as e:
            raw, status = e.read(), e.code
        except urllib.error.URLError as e:
            raise PowerError(f"bridge {self.url} unreachable: {e.reason}") from e
        try:
            payload = json.loads(raw or b"null")
        except ValueError:
            payload = raw.decode(errors="replace")
        return status, payload

    def _port(self, target: Target) -> str:
        port = target.params.get("port") or target.usb_path
        if not port:
            raise PowerError(f"{target.id}: esp_bridge needs 'port' (bridge hub_port_path)")
        return str(port)

    def _switch(self, target: Target, action: str) -> None:
        port = self._port(target)
        force = bool(target.params.get("force", self.force))
        status, payload = self._request("POST", f"/api/ports/{port}/{action}", {"force": force})
        if status == 409:
            raise PowerError(f"bridge {self.url} port {port}: 409 {payload} (ganged hub or a "
                             "port leading to another hub; set force only if you mean it)")
        if status == 401:
            raise PowerError(f"bridge {self.url}: 401 unauthorized (token env?)")
        if status >= 400:
            raise PowerError(f"bridge {self.url} port {port} {action}: HTTP {status} {payload}")
        if status == 202 or (isinstance(payload, dict) and payload.get("pending")):
            self._wait(port, action == "on")

    def _wait(self, port: str, want_on: bool) -> None:
        deadline = time.monotonic() + self.pending_timeout_s
        while time.monotonic() < deadline:
            status, hubs = self._request("GET", "/api/usb/hubs")
            if status == 200 and _bridge_port_power(hubs, port) is want_on:
                return
            self._sleep(0.2)
        raise PowerError(f"bridge {self.url} port {port}: still pending after "
                         f"{self.pending_timeout_s}s")

    def on(self, target: Target) -> None:
        self._switch(target, "on")
        if target.params.get("usbip_reattach", self.usbip_reattach):
            self.reattach(target)

    def off(self, target: Target) -> None:
        self._switch(target, "off")
        if target.params.get("usbip_reattach", self.usbip_reattach):
            self.detach(target)

    def _server(self) -> str:
        return urllib.parse.urlparse(self.url).hostname or self.url

    def detach(self, target: Target) -> None:
        """Drop this host's USB/IP import of the target, so its tty disappears
        when the bridge cuts power (the vhci port otherwise lingers)."""
        busid, server = self._port(target), self._server()
        res = self._run(["sudo", "-n", "usbip", "port"])
        current = None
        for line in (res.stdout or "").splitlines():
            m = re.match(r"\s*Port\s+(\d+):", line)
            if m:
                current = m.group(1)
            elif current is not None and f"usbip://{server}:" in line and line.rstrip().endswith(f"/{busid}"):
                self._run(["sudo", "-n", "usbip", "detach", "-p", current])
                current = None

    def reattach(self, target: Target) -> None:
        """Wait for the device to enumerate on the bridge, then attach it here."""
        busid = self._port(target)
        deadline = time.monotonic() + self.enum_timeout_s
        while True:
            status, _ = self._request("GET", f"/api/usb/devices/{busid}")
            if status == 200:
                break
            if time.monotonic() >= deadline:
                raise PowerError(f"bridge {self.url} port {busid}: device did not enumerate "
                                 f"within {self.enum_timeout_s}s after power on")
            self._sleep(0.5)
        server = self._server()
        argv = [a.format(server=server, busid=busid) for a in self.attach_cmd]
        res = self._run(argv)
        out = f"{res.stdout or ''}{res.stderr or ''}".lower()
        if res.returncode != 0 and not any(s in out for s in ("already", "busy", "in use")):
            raise PowerError(f"usbip attach {server} {busid} failed ({res.returncode}): "
                             f"{out.strip()[:200]}")

    def status(self, target: Target) -> str:
        status, hubs = self._request("GET", "/api/usb/hubs")
        power = _bridge_port_power(hubs, self._port(target)) if status == 200 else None
        return {True: "power", False: "off"}.get(power, "unknown")


def _bridge_port_power(hubs: Any, port_path: str) -> bool | None:
    items = hubs.get("hubs", hubs) if isinstance(hubs, dict) else hubs
    # Same shape the controller's find_hub_port() reads: [{ports: [{path,
    # power: "on"|"off", desired, pending, mismatch, ...}]}]
    for hub in items or []:
        for p in hub.get("ports") or []:
            if p.get("path") == port_path:
                if p.get("pending") or p.get("mismatch"):
                    return None
                power = p.get("power")
                if isinstance(power, bool):
                    return power
                return {"on": True, "off": False}.get(str(power).lower())
    return None


class ControllerBackend:
    """HIL controller. PROPOSED route (does not exist yet, see REVIEW.md):
    POST {base}/v1/devices/{device_id}/power {"action": "on"|"off"|"cycle", "off_s": n}
    with Authorization: Bearer $HIL_API_TOKEN. It would let the controller own
    every backend (solenoid, bridge, future uhubctl) and enforce leases."""

    remote = True

    def __init__(self, base_url: str | None = None, base_url_env: str = "HIL_API_BASE",
                 token_env: str = "HIL_API_TOKEN", opener=None, timeout_s: float = 60.0):
        self.base = (base_url or os.environ.get(base_url_env) or "").rstrip("/")
        self.token = os.environ.get(token_env)
        self._open = opener or urllib.request.urlopen
        self.timeout_s = timeout_s

    def _post(self, target: Target, body: dict) -> None:
        if not self.base:
            raise PowerError("controller backend: no base URL ($HIL_API_BASE)")
        device = target.params.get("device_id", target.id)
        req = urllib.request.Request(f"{self.base}/v1/devices/{device}/power",
                                     data=json.dumps(body).encode(), method="POST")
        req.add_header("Content-Type", "application/json")
        if self.token:
            req.add_header("Authorization", f"Bearer {self.token}")
        try:
            with self._open(req, timeout=self.timeout_s):
                return
        except urllib.error.HTTPError as e:
            if e.code in (404, 405):
                raise PowerError("controller has no /v1/devices/{id}/power route yet "
                                 "(proposed in REVIEW.md); use the solenoid/esp_bridge "
                                 "backend directly") from e
            raise PowerError(f"controller power {body}: HTTP {e.code} {e.read()!r}") from e
        except urllib.error.URLError as e:
            raise PowerError(f"controller {self.base} unreachable: {e.reason}") from e

    def on(self, target: Target) -> None:
        self._post(target, {"action": "on"})

    def off(self, target: Target) -> None:
        self._post(target, {"action": "off"})

    def cycle(self, target: Target, off_s: float) -> None:
        self._post(target, {"action": "cycle", "off_s": off_s})


class CommandBackend:
    """Shell command per action, str.format()-ed with the target's fields:
    {id} {usb_path} {hub} {port} {serial_port} {off_s} and any target params.
    e.g. Tasmota: {"on": "curl -fsS http://plug-{plug}/cm?cmnd=Power%20On", ...}"""

    def __init__(self, on: str, off: str, cycle: str | None = None, remote: bool = True, run=_run):
        self.templates = {"on": on, "off": off, "cycle": cycle}
        self.remote = remote
        self._run = run

    def _do(self, action: str, target: Target, **extra: Any) -> None:
        self._run(shlex.split(_fmt(self.templates[action], target, **extra)))

    def on(self, target: Target) -> None:
        self._do("on", target)

    def off(self, target: Target) -> None:
        self._do("off", target)

    def cycle(self, target: Target, off_s: float) -> None:
        if self.templates["cycle"]:
            self._do("cycle", target, off_s=off_s)
        else:
            self.off(target)
            time.sleep(off_s)
            self.on(target)


class EsptoolResetBackend:
    """Not a power switch. cycle = esptool reset (watchdog, then hard via
    DTR/RTS); on = no-op; off raises, loudly, so confirm_off tests fail
    instead of silently passing without a power cut."""

    remote = False

    def __init__(self, esptool: str = "esptool.py", chip: str = "auto", run=_run):
        self.esptool, self.chip, self._run = esptool, chip, run

    def on(self, target: Target) -> None:
        return None

    def off(self, target: Target) -> None:
        raise PowerError(f"{target.id}: no power switch (esptool reset only); "
                         "a power-off test can't run on this DUT")

    def cycle(self, target: Target, off_s: float) -> None:
        if not target.serial_port:
            raise PowerError(f"{target.id}: esptool reset needs serial_port")
        chip = str(target.params.get("chip", self.chip))
        base = [self.esptool, "--chip", chip, "--port", target.serial_port]
        try:
            self._run([*base, "--after", "watchdog_reset", "flash_id"])
        except PowerError:
            self._run([*base, "--after", "hard_reset", "flash_id"])


class FakeBackend:
    """Records (action, target id, usb_path); with ``log`` also appends JSON
    lines to that file, so a shim subprocess's calls can be asserted on."""

    def __init__(self, log: str | None = None, remote: bool = True, fail: str | None = None):
        self.calls: list[tuple[str, str, str | None]] = []
        self.log = log
        self.remote = remote
        self.fail = fail

    def _rec(self, action: str, target: Target, **extra: Any) -> None:
        if self.fail == action:
            raise PowerError(f"fake failure on {action}")
        self.calls.append((action, target.id, target.usb_path))
        if self.log:
            with open(self.log, "a", encoding="utf-8") as f:
                f.write(json.dumps({"action": action, "id": target.id,
                                    "usb_path": target.usb_path, **extra}) + "\n")

    def on(self, target: Target) -> None:
        self._rec("on", target)

    def off(self, target: Target) -> None:
        self._rec("off", target)

    def cycle(self, target: Target, off_s: float) -> None:
        self._rec("cycle", target, off_s=off_s)

    def status(self, target: Target) -> str:
        last = None
        if self.log and os.path.exists(self.log):
            for line in Path(self.log).read_text(encoding="utf-8").splitlines():
                rec = json.loads(line)
                if rec["id"] == target.id:
                    last = rec["action"]
        return "off" if last == "off" else "power"


TYPES = {
    "uhubctl": UhubctlBackend,
    "solenoid": SolenoidBackend,
    "esp_bridge": EspBridgeBackend,
    "controller": ControllerBackend,
    "command": CommandBackend,
    "esptool": EsptoolResetBackend,
    "fake": FakeBackend,
}


def create(name: str, config: dict[str, Any]):
    cfg = dict(config)
    kind = cfg.pop("type", None)
    if kind not in TYPES:
        raise PowerError(f"backend {name!r}: unknown type {kind!r} (have {sorted(TYPES)})")
    cfg.pop("comment", None)
    return TYPES[kind](**cfg)

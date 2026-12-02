"""Hardware-agnostic DUT power control: a map of targets -> backends.

A *power map* (JSON, or YAML when PyYAML is installed) names backends and
targets:

    {
      "backends": {
        "solenoid-hil006": {"type": "solenoid", "cli": "/opt/hil/solenoid_hub_cli.py"},
        "s31-d19bee": {"type": "esp_bridge", "url": "http://usbip-s31-d19bee.local",
                        "token_env": "HIL_BRIDGE_TOKEN_S31"}
      },
      "targets": [
        {"id": "mcu-qtpy-esp32s3-n4r2-hil006", "usb_path": "1-1.2.1.1",
         "backend": "solenoid-hil006", "channel": 0}
      ],
      "defaults": {"off_s": 2.0, "verify_hub_exists": true}
    }

A target is looked up by its id, its physical USB path ("1-1.2.1.1", the
same string Brent's ``usb_device_path(hub, port)`` builds and the
controller's ``hub_port_path`` holds) or "hub:port".
"""

from __future__ import annotations

import json
import os
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

ACTIONS = ("on", "off", "cycle")


class PowerError(RuntimeError):
    """A power operation failed or isn't possible for the target."""


class UnknownTarget(PowerError):
    pass


@dataclass(frozen=True)
class Target:
    id: str
    usb_path: str | None
    backend: str
    params: dict[str, Any] = field(default_factory=dict)
    serial_port: str | None = None

    @property
    def hub_port(self) -> tuple[str, int] | None:
        """(hub, port) as uhubctl names them: "1-1.2.1.1" -> ("1-1.2.1", 1)."""
        return split_usb_path(self.usb_path) if self.usb_path else None


def usb_device_path(hub: str, port: int | str) -> str:
    """Same rule as hil_board_utils.usb_device_path: root hubs join with '-'."""
    sep = "-" if str(hub).isdigit() else "."
    return f"{hub}{sep}{port}"


def split_usb_path(path: str) -> tuple[str, int]:
    """Inverse of usb_device_path: "1-1.2.3" -> ("1-1.2", 3), "1-2" -> ("1", 2)."""
    if "." in path:
        hub, port = path.rsplit(".", 1)
    elif "-" in path:
        hub, port = path.split("-", 1)
    else:
        raise ValueError(f"not a USB device path: {path!r}")
    return hub, int(port)


def load_document(path: str | os.PathLike) -> dict[str, Any]:
    text = Path(path).read_text(encoding="utf-8")
    if str(path).endswith((".yaml", ".yml")):
        try:
            import yaml  # type: ignore[import-untyped]
        except ImportError as e:  # pragma: no cover - env dependent
            raise PowerError(f"{path}: PyYAML is needed for YAML files") from e
        return yaml.safe_load(text) or {}
    return json.loads(text)


class PowerMap:
    def __init__(self, data: dict[str, Any]):
        self.data = data
        self.defaults: dict[str, Any] = dict(data.get("defaults") or {})
        self.backend_configs: dict[str, dict[str, Any]] = dict(data.get("backends") or {})
        self.targets: list[Target] = []
        for raw in data.get("targets") or []:
            raw = dict(raw)
            tid = raw.pop("id")
            backend = raw.pop("backend")
            if backend not in self.backend_configs:
                raise PowerError(f"target {tid!r}: unknown backend {backend!r}")
            self.targets.append(Target(
                id=tid, usb_path=raw.pop("usb_path", None), backend=backend,
                serial_port=raw.pop("serial_port", None), params=raw))
        self.uhubctl_passthrough: str | None = data.get("uhubctl_passthrough")
        self.uart_emulator: dict[str, Any] | None = data.get("uart_emulator")

    @classmethod
    def load(cls, path: str | os.PathLike) -> "PowerMap":
        return cls(load_document(path))

    def resolve(self, key: str) -> Target:
        for t in self.targets:
            if key in (t.id, t.usb_path):
                return t
        if ":" in key:
            hub, port = key.rsplit(":", 1)
            return self.resolve(usb_device_path(hub, port))
        raise UnknownTarget(f"no power target for {key!r}")

    def find(self, key: str) -> Target | None:
        try:
            return self.resolve(key)
        except UnknownTarget:
            return None


class PowerBridge:
    """The agnostic API: on/off/cycle(target) routed to the target's backend."""

    def __init__(self, power_map: PowerMap, backends: dict[str, Any] | None = None,
                 sleep=time.sleep):
        from . import backends as _b

        self.map = power_map
        self._sleep = sleep
        self._backends = dict(backends or {})
        for name, cfg in power_map.backend_configs.items():
            if name not in self._backends:
                self._backends[name] = _b.create(name, cfg)

    def backend_for(self, target: Target):
        return self._backends[target.backend]

    def _check(self, target: Target, action: str) -> None:
        # Guard against a map for another host: the DUT's parent hub must be
        # here before we press anything (the DUT itself may already be off).
        if not self.map.defaults.get("verify_hub_exists", False):
            return
        if not sys.platform.startswith("linux") or not target.usb_path:
            return
        if self.backend_for(target).remote:
            return
        hub, _ = split_usb_path(target.usb_path)
        sysfs = Path("/sys/bus/usb/devices") / hub
        if not sysfs.exists():
            raise PowerError(f"{target.id}: hub {hub} isn't on this host ({sysfs} missing); "
                             f"refusing to {action} - is the power map for another host?")

    def on(self, key: str) -> Target:
        t = self.map.resolve(key)
        self._check(t, "on")
        self.backend_for(t).on(t)
        return t

    def off(self, key: str) -> Target:
        t = self.map.resolve(key)
        self._check(t, "off")
        self.backend_for(t).off(t)
        return t

    def cycle(self, key: str, off_s: float | None = None) -> Target:
        t = self.map.resolve(key)
        self._check(t, "cycle")
        off_s = float(self.map.defaults.get("off_s", 2.0) if off_s is None else off_s)
        b = self.backend_for(t)
        if hasattr(b, "cycle"):
            b.cycle(t, off_s)
        else:
            b.off(t)
            self._sleep(off_s)
            b.on(t)
        return t

    def status(self, key: str) -> str:
        t = self.map.resolve(key)
        b = self.backend_for(t)
        return b.status(t) if hasattr(b, "status") else "unknown"

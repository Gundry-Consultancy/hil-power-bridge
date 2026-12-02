"""Build a power map (and Brent-style board entries) from the controller's
topology export (GET /v1/topology/export, YAML; or a topology.yaml/.json file).

    python -m hil_power_bridge.from_topology topology.yaml --host rpi-hil006 \
        --out power-map.json [--boards-out hil-boards.json]

Rules (same as the controller's _stage_power_cycle):
  power_control bridge-port[:force] -> esp_bridge backend on the hub host
  solenoid_channel set              -> solenoid backend (local when the hub
                                       host is --host, else over ssh)
  otherwise, Espressif chip         -> esptool (reset only, no power-off)
Targets are keyed by hub_port_path (the physical USB path).
"""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any

from .core import load_document, split_usb_path

CHIP_HINTS = (("esp32p4", "esp32p4"), ("esp32s3", "esp32s3"), ("esp32-s3", "esp32s3"),
              ("esp32s2", "esp32s2"), ("esp32-s2", "esp32s2"), ("esp32c6", "esp32c6"),
              ("esp32c5", "esp32c5"), ("esp32c3", "esp32c3"), ("esp32h2", "esp32h2"),
              ("esp32c2", "esp32c2"), ("esp32", "esp32"))


def guess_chip(device: dict[str, Any]) -> str | None:
    text = " ".join(str(device.get(k) or "") for k in ("build_target", "model", "id")).lower()
    text = text.replace("_", "").replace(" ", "").replace("-", "")
    for hint, chip in CHIP_HINTS:
        if hint.replace("-", "") in text:
            return chip
    return None


def build(topology: dict[str, Any], host: str, ssh_user: str = "pi",
          include_all_hosts: bool = False) -> tuple[dict[str, Any], list[dict[str, Any]], list[str]]:
    hosts = {h["id"]: h for h in topology.get("hosts") or []}
    backends: dict[str, dict[str, Any]] = {}
    targets: list[dict[str, Any]] = []
    boards: list[dict[str, Any]] = []
    notes: list[str] = []
    for d in topology.get("devices") or []:
        hub_host = d.get("hub_host_id") or d.get("host_id")
        if not include_all_hosts and d.get("host_id") != host and hub_host != host:
            continue
        path = d.get("hub_port_path")
        pc = d.get("power_control") or ""
        target: dict[str, Any] = {"id": d["id"], "usb_path": path}
        if d.get("serial_port"):
            target["serial_port"] = d["serial_port"]
        if pc.startswith("bridge-port"):
            h = hosts.get(hub_host, {})
            name = f"bridge:{hub_host}"
            backends.setdefault(name, {"type": "esp_bridge", "url": f"http://{h.get('addr', hub_host)}",
                                       "token_env": h.get("token_env")})
            target.update(backend=name, port=path, force=pc.endswith(":force"))
        elif d.get("solenoid_channel") is not None:
            name = f"solenoid:{hub_host}"
            cfg: dict[str, Any] = {"type": "solenoid"}
            if hub_host != host:
                cfg["ssh"] = f"{hosts.get(hub_host, {}).get('ssh_user') or ssh_user}@" \
                             f"{hosts.get(hub_host, {}).get('addr', hub_host)}"
            backends.setdefault(name, cfg)
            target.update(backend=name, channel=int(d["solenoid_channel"]))
        elif guess_chip(d):
            backends.setdefault("esptool", {"type": "esptool"})
            target.update(backend="esptool", chip=guess_chip(d))
            notes.append(f"{d['id']}: no power switch, esptool reset only (power-off tests will fail)")
        else:
            notes.append(f"{d['id']}: no power control; skipped")
            continue
        targets.append(target)
        chip = guess_chip(d)
        if path and chip and d.get("host_id") == host:
            try:
                hub, port = split_usb_path(path)
            except ValueError:
                continue
            boards.append({
                "board": d.get("build_target") or d["id"],
                "wippersnapper_boards_id": None,
                "chip": chip, "flash_baud": 921600, "read_baud": 115200,
                "location": {"hub": hub, "port": port},
                "serial_port": d.get("serial_port"),
                "firmware_dir": None,
                "api_tests": ["checkin/", "mqtt_buffers/", "sleep/"],
                "system_tests": ["provisioning/", "network/", "mqtt/"],
                "skip_tests": [], "probes": {},
                "_comment": f"generated from controller device {d['id']}; fill "
                            "wippersnapper_boards_id, firmware_dir and probes",
            })
    power_map = {"backends": backends, "targets": targets,
                 "defaults": {"off_s": 2.0, "verify_hub_exists": True, "reserved_i2c": ["0x20"]}}
    return power_map, boards, notes


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser()
    p.add_argument("topology")
    p.add_argument("--host", required=True, help="the bench host pytest runs on, e.g. rpi-hil006")
    p.add_argument("--out", default="-")
    p.add_argument("--boards-out")
    p.add_argument("--ssh-user", default="pi")
    a = p.parse_args(argv)
    power_map, boards, notes = build(load_document(a.topology), a.host, a.ssh_user)
    text = json.dumps(power_map, indent=2)
    if a.out == "-":
        print(text)
    else:
        with open(a.out, "w", encoding="utf-8") as f:
            f.write(text + "\n")
    if a.boards_out:
        with open(a.boards_out, "w", encoding="utf-8") as f:
            f.write(json.dumps(boards, indent=2) + "\n")
    for n in notes:
        print(f"note: {n}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())

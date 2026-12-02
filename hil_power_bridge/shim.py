"""A uhubctl-compatible CLI that routes power requests to the power map.

Brent's harness only ever runs ``uhubctl -l HUB -p PORT -a on|off|cycle
[-d SECONDS]`` (hil_board_utils.uhubctl_args), and ``uhubctl -l HUB -p PORT``
for a status read (tests_hil_board_utils/test_power.py). Put this shim first
on PATH (install_shim) and every power change his code makes lands on our
backends, whatever Python refactor his side does, as long as he keeps calling
the uhubctl CLI.

Unmapped locations go to the real uhubctl in the map's
"uhubctl_passthrough" (an absolute path, never the shim), else exit 1.

    python -m hil_power_bridge.shim --map power-map.json -- -l 1-1.2.1 -p 1 -a cycle -d 2
"""

from __future__ import annotations

import argparse
import os
import stat
import sys
from pathlib import Path

from .backends import SHIM_MARKER
from .core import PowerBridge, PowerError, PowerMap, UnknownTarget, usb_device_path

ACTION_ALIASES = {"on": "on", "1": "on", "off": "off", "0": "off", "cycle": "cycle",
                  "2": "cycle", "toggle": "toggle", "3": "toggle"}


def _ports(spec: str) -> list[int]:
    out: list[int] = []
    for part in spec.split(","):
        if "-" in part:
            a, b = part.split("-", 1)
            out.extend(range(int(a), int(b) + 1))
        elif part:
            out.append(int(part))
    return out


def parse(argv: list[str]) -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="uhubctl (hil_power_bridge shim)", add_help=True)
    p.add_argument("-l", "--location")
    p.add_argument("-p", "--ports")
    p.add_argument("-a", "--action")
    p.add_argument("-d", "--delay", type=float, default=2.0)
    # accepted and ignored, so callers passing them don't break
    for flag in ("-f", "-e", "-N", "-R", "-j"):
        p.add_argument(flag, action="store_true")
    for opt in ("-r", "-w", "-s", "-n", "-b", "-y"):
        p.add_argument(opt)
    return p.parse_args(argv)


def _passthrough(power_map: PowerMap, argv: list[str]) -> int:
    real = power_map.uhubctl_passthrough
    if not real:
        return -1
    try:
        head = Path(real).read_bytes()[:4096]
    except OSError:
        print(f"uhubctl shim: passthrough {real} not found", file=sys.stderr)
        return 1
    if SHIM_MARKER.encode() in head:
        print("uhubctl shim: passthrough points at the shim itself", file=sys.stderr)
        return 1
    import subprocess

    cmd = [real, *argv]
    if power_map.defaults.get("passthrough_sudo", True) and hasattr(os, "geteuid") and os.geteuid() != 0:
        cmd = ["sudo", "-n", *cmd]
    return subprocess.call(cmd)


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    map_path = os.environ.get("HIL_POWER_MAP")
    if argv[:1] == ["--map"]:
        map_path, argv = argv[1], argv[2:]
    if argv[:1] == ["--"]:
        argv = argv[1:]
    if not map_path:
        print("uhubctl shim: no power map (--map or $HIL_POWER_MAP)", file=sys.stderr)
        return 2
    try:
        power_map = PowerMap.load(map_path)
    except (OSError, ValueError, PowerError) as e:
        print(f"uhubctl shim: cannot load {map_path}: {e}", file=sys.stderr)
        return 2
    args = parse(argv)
    if not args.location or not args.ports:
        rc = _passthrough(power_map, argv)
        if rc >= 0:
            return rc
        print("uhubctl shim: -l HUB and -p PORT are required (no passthrough configured)",
              file=sys.stderr)
        return 2
    bridge = PowerBridge(power_map)
    keys = [usb_device_path(args.location, port) for port in _ports(args.ports)]
    unmapped = [k for k in keys if power_map.find(k) is None]
    if unmapped:
        rc = _passthrough(power_map, argv)
        if rc >= 0:
            return rc
        print(f"uhubctl shim: no power target for {', '.join(unmapped)} in {map_path}",
              file=sys.stderr)
        return 1
    try:
        if args.action is None:
            print(f"Current status for hub {args.location} [hil_power_bridge]")
            for port, key in zip(_ports(args.ports), keys):
                t = power_map.resolve(key)
                state = bridge.status(key)
                words = "0000 off" if state == "off" else "0103 power enable connect"
                print(f"  Port {port}: {words} [{t.id} via {t.backend}]")
            return 0
        action = ACTION_ALIASES.get(args.action.lower())
        if action is None:
            print(f"uhubctl shim: unsupported action {args.action!r}", file=sys.stderr)
            return 2
        for key in keys:
            if action == "on":
                t = bridge.on(key)
            elif action == "off":
                t = bridge.off(key)
            elif action == "cycle":
                t = bridge.cycle(key, args.delay)
            else:  # toggle
                t = (bridge.on(key) if bridge.status(key) == "off" else bridge.off(key))
            print(f"hil_power_bridge: {action} {t.id} ({key}) via {t.backend}")
        return 0
    except UnknownTarget as e:
        print(f"uhubctl shim: {e}", file=sys.stderr)
        return 1
    except PowerError as e:
        print(f"uhubctl shim: {e}", file=sys.stderr)
        return 1


def install_shim(directory: str | os.PathLike, map_path: str | os.PathLike,
                 python: str | None = None) -> Path:
    """Write an executable ``uhubctl`` (``uhubctl.bat`` on Windows) into
    directory that runs this shim with map_path baked in, so it still works
    under ``sudo -n`` (which drops the environment). Returns its path."""
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    python = python or sys.executable
    pkg_parent = str(Path(__file__).resolve().parent.parent)
    map_path = str(Path(map_path).resolve())
    if sys.platform == "win32":
        path = directory / "uhubctl.bat"
        path.write_text(
            f"@echo off\r\nrem {SHIM_MARKER}\r\n"
            f'set "PYTHONPATH={pkg_parent};%PYTHONPATH%"\r\n'
            f'"{python}" -m hil_power_bridge.shim --map "{map_path}" -- %*\r\n',
            encoding="utf-8")
    else:
        path = directory / "uhubctl"
        path.write_text(
            f"#!/bin/sh\n# {SHIM_MARKER}\n"
            f'PYTHONPATH="{pkg_parent}${{PYTHONPATH:+:$PYTHONPATH}}" '
            f'exec "{python}" -m hil_power_bridge.shim --map "{map_path}" -- "$@"\n',
            encoding="utf-8")
        path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


if __name__ == "__main__":
    sys.exit(main())

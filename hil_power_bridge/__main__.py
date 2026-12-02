"""python -m hil_power_bridge --map power-map.json {on,off,cycle,status} TARGET [--off-s N]
python -m hil_power_bridge --map power-map.json install-shim DIR"""

from __future__ import annotations

import argparse
import os
import sys

from .core import PowerBridge, PowerError, PowerMap
from .shim import install_shim


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="hil_power_bridge")
    p.add_argument("--map", default=os.environ.get("HIL_POWER_MAP"), required=False)
    p.add_argument("action", choices=("on", "off", "cycle", "status", "list", "install-shim"))
    p.add_argument("target", nargs="?")
    p.add_argument("--off-s", type=float)
    a = p.parse_args(argv)
    if not a.map:
        p.error("--map or $HIL_POWER_MAP is required")
    if a.action == "install-shim":
        print(install_shim(a.target or ".", a.map))
        return 0
    pm = PowerMap.load(a.map)
    if a.action == "list":
        for t in pm.targets:
            print(f"{t.id:45} {t.usb_path or '-':16} {t.backend}")
        return 0
    if not a.target:
        p.error("target required")
    bridge = PowerBridge(pm)
    try:
        if a.action == "status":
            print(bridge.status(a.target))
        elif a.action == "cycle":
            bridge.cycle(a.target, a.off_s)
        else:
            getattr(bridge, a.action)(a.target)
    except PowerError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

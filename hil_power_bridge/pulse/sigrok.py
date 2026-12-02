"""Backend ``sigrok``: any logic analyser sigrok-cli drives, e.g. the common
24 MHz 8-channel fx2lafw (Saleae-clone) USB analysers, through
``sigrok-cli ... -O vcd`` (transitions only, so long windows stay small).

Config: {"type": "sigrok", "pin_map": {"D21": "D0"}}; optional "driver"
("fx2lafw"; append ":conn=<bus>.<addr>" to pick one of several),
"samplerate_hz" (4 MHz: 24 MHz streams poorly on a Pi's shared USB),
"sigrok_cli" (path), "extra_config" (list of "key=value").

A channel is the device's channel name ("D0"-"D7" on fx2lafw).
"""

from __future__ import annotations

import logging
import re
import shutil
import subprocess

from .base import Capture, fail

log = logging.getLogger("hil_power_bridge.pulse.sigrok")

_UNITS_US = {"s": 1e6, "ms": 1e3, "us": 1.0, "ns": 1e-3, "ps": 1e-6, "fs": 1e-9}


def parse_vcd(text, channel):
    """A Capture of ``channel`` from VCD text."""
    scale_us, ident, initial, edges = None, None, None, []
    now, in_header = 0.0, True
    tokens = iter(text.split())
    for tok in tokens:
        if in_header:
            if tok == "$timescale":
                spec = []
                for t in tokens:
                    if t == "$end":
                        break
                    spec.append(t)
                m = re.fullmatch(r"(\d+)\s*([a-z]+)", "".join(spec))
                if not m or m.group(2) not in _UNITS_US:
                    fail(f"sigrok VCD: unknown timescale {spec}")
                scale_us = int(m.group(1)) * _UNITS_US[m.group(2)]
            elif tok == "$var":
                var = []
                for t in tokens:
                    if t == "$end":
                        break
                    var.append(t)
                # wire 1 <id> <name>
                if len(var) >= 4 and var[3] == channel:
                    ident = var[2]
            elif tok == "$enddefinitions":
                next(tokens, None)
                in_header = False
            continue
        if tok.startswith("#"):
            now = int(tok[1:]) * (scale_us or 1.0)
        elif tok[0] in "01" and tok[1:] == ident:
            v = tok[0] == "1"
            if initial is None:
                initial = level = v
            elif v != level:   # VCD may repeat a value; only changes are edges
                edges.append(now)
                level = v
    if ident is None:
        fail(f"sigrok VCD has no channel {channel!r}")
    if initial is None:
        fail(f"sigrok VCD has no samples for {channel!r}")
    return Capture(initial, edges)


class SigrokBackend:
    def __init__(self, config, run=subprocess.run):
        self.driver = config.get("driver", "fx2lafw")
        self.rate = int(config.get("samplerate_hz", 4_000_000))
        self.cli = config.get("sigrok_cli") or shutil.which("sigrok-cli") or "sigrok-cli"
        self.extra = list(config.get("extra_config", []))
        self._run = run

    def channel(self, name):
        return str(name)

    def capabilities(self):
        from .base import Capabilities
        return Capabilities(kinds=frozenset({"digital"}), channels=8,
                            max_sample_hz=float(self.rate),
                            resolution_s=1 / self.rate, decode=True)

    def _capture_vcd(self, ch, window_s):
        ms = max(1, int(round(window_s * 1000)))
        cmd = [self.cli, "--driver", self.driver, "--channels", ch,
               "--config", f"samplerate={self.rate}", *sum(
                   (["--config", c] for c in self.extra), []),
               "--time", f"{ms}ms", "--output-format", "vcd"]
        try:
            res = self._run(cmd, capture_output=True, text=True,
                            timeout=window_s + 15)
        except FileNotFoundError:
            fail(f"sigrok-cli not found ({self.cli}); install sigrok-cli")
        except subprocess.TimeoutExpired:
            fail(f"sigrok-cli capture of {ch} timed out")
        if res.returncode != 0:
            fail(f"sigrok-cli failed ({res.returncode}): "
                 f"{(res.stderr or '').strip()[-300:]}")
        return res.stdout

    def capture(self, ch, window_s, max_edges):
        cap = parse_vcd(self._capture_vcd(ch, window_s), ch)
        cap.edges_us = cap.edges_us[:max_edges]
        return cap

    def level(self, ch):
        cap = parse_vcd(self._capture_vcd(ch, 0.001), ch)
        return cap.level_after(len(cap.edges_us) - 1) if cap.edges_us \
            else cap.initial_level

    def close(self):
        pass

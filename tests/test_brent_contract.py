"""Contract test against Brent's REAL hil_board_utils.py: his power functions,
driven through our uhubctl shim on PATH, must reach our backend with the
right USB path and order. Run after every sync of his branch:

    HIL_BRENT_DIR=<worktree>/hil pytest tests/test_brent_contract.py

Skipped when HIL_BRENT_DIR isn't set.
"""

import importlib
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from conftest import read_calls
from hil_power_bridge.shim import install_shim

BRENT = os.environ.get("HIL_BRENT_DIR")
pytestmark = pytest.mark.skipif(
    not BRENT or not (Path(BRENT) / "hil_board_utils.py").is_file(),
    reason="set HIL_BRENT_DIR to Brent's hil/ directory")


@pytest.fixture
def hbu(monkeypatch, fake_map, tmp_path):
    path, log = fake_map
    exe = install_shim(tmp_path / "bin", path)
    monkeypatch.setenv("PATH", str(exe.parent) + os.pathsep + os.environ["PATH"])
    monkeypatch.syspath_prepend(BRENT)
    sys.modules.pop("hil_board_utils", None)
    mod = importlib.import_module("hil_board_utils")

    # A serial port at dut-a's USB path that disappears while the fake
    # backend says it is off (what wait_for_port_gone() polls for).
    def ports():
        calls = [c for c in read_calls(log) if c["id"] == "dut-a"]
        if calls and calls[-1]["action"] == "off":
            return []
        return [SimpleNamespace(device=str(tmp_path / "ttyACM9"), location="1-1.2.1.1:1.0")]
    monkeypatch.setattr(mod, "list_serial_ports", ports)
    (tmp_path / "ttyACM9").write_text("")
    yield mod, log
    sys.modules.pop("hil_board_utils", None)


ENTRY = {"board": "qtpy", "location": {"hub": "1-1.2.1", "port": 1}}


def test_find_uhubctl_prefers_shim(hbu):
    mod, _ = hbu
    assert "hil-power" in Path(mod.find_uhubctl()).read_text() or "hil_power_bridge" in Path(mod.find_uhubctl()).read_text()


def test_power_cycle_board_confirm_off(hbu):
    mod, log = hbu
    hooks = []
    mod.add_pre_power_hook(lambda: hooks.append("hook"))
    try:
        mod.power_cycle_board(ENTRY, delay=0, sudo=False, confirm_off=True, off_timeout=5)
    finally:
        mod._pre_power_hooks.clear()
    assert [(c["action"], c["usb_path"]) for c in read_calls(log)] == [
        ("off", "1-1.2.1.1"), ("on", "1-1.2.1.1")]
    assert hooks == ["hook"]  # his pre-power hooks still run before the off


def test_power_cycle_board_plain_cycle(hbu):
    mod, log = hbu
    mod.power_cycle_board(ENTRY, delay=1, sudo=False)
    rec = read_calls(log)[-1]
    assert (rec["action"], rec["usb_path"], rec["off_s"]) == ("cycle", "1-1.2.1.1", 1.0)


def test_private_power_on_off_used_by_tests(hbu):
    """analog/digital/checkin tests call hil_board_utils._power_on/_off directly."""
    mod, log = hbu
    mod._power_off("1-1.2.1", 1, sudo=False)
    mod._power_on("1-1.2.1", 1, sudo=False)
    assert [c["action"] for c in read_calls(log)] == ["off", "on"]


def test_unmapped_location_raises_uhubctl_error(hbu):
    mod, _ = hbu
    with pytest.raises(mod.UhubctlError):
        mod._power_on("1-1", 2, sudo=False)

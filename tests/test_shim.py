import os
import re
import shutil
import subprocess
import sys

from conftest import read_calls
from hil_power_bridge import shim


def test_shim_main_actions(fake_map, capsys):
    path, log = fake_map
    assert shim.main(["--map", str(path), "--", "-l", "1-1.2.1", "-p", "1", "-a", "off"]) == 0
    assert shim.main(["--map", str(path), "--", "-l", "1-1.2.1", "-p", "1", "-a", "on"]) == 0
    assert shim.main(["--map", str(path), "--", "-l", "3-1.3", "-p", "1", "-a", "cycle", "-d", "3"]) == 0
    calls = read_calls(log)
    assert [(c["action"], c["id"]) for c in calls] == [("off", "dut-a"), ("on", "dut-a"), ("cycle", "dut-b")]
    assert calls[2]["off_s"] == 3.0


def test_shim_status_matches_brent_parser(fake_map, capsys):
    """tests_hil_board_utils/test_power.py::port_status parses this output."""
    path, _ = fake_map
    shim.main(["--map", str(path), "--", "-l", "1-1.2.1", "-p", "1", "-a", "off"])
    capsys.readouterr()
    assert shim.main(["--map", str(path), "--", "-l", "1-1.2.1", "-p", "1"]) == 0
    out = capsys.readouterr().out
    section = re.search(r"^Current status for hub 1-1\.2\.1 .*?(?=^Current|\Z)", out, re.M | re.S)
    m = re.search(r"^\s*Port 1: [0-9a-f]{4} (.*)$", section.group(0), re.M)
    assert m.group(1).split(" [", 1)[0].split() == ["off"]


def test_shim_unmapped_fails_without_passthrough(fake_map, capsys):
    path, log = fake_map
    assert shim.main(["--map", str(path), "--", "-l", "1-1", "-p", "2", "-a", "off"]) == 1
    assert "no power target for 1-1.2" in capsys.readouterr().err
    assert read_calls(log) == []


def test_shim_backend_error_exit_code(tmp_path, capsys):
    p = tmp_path / "m.json"
    p.write_text('{"backends":{"f":{"type":"fake","fail":"off"}},"targets":[{"id":"x","usb_path":"1-2","backend":"f"}]}')
    assert shim.main(["--map", str(p), "--", "-l", "1", "-p", "2", "-a", "off"]) == 1
    assert "fake failure" in capsys.readouterr().err


def test_installed_shim_runs_as_uhubctl_on_path(fake_map, tmp_path):
    path, log = fake_map
    exe = shim.install_shim(tmp_path / "bin", path)
    env = dict(os.environ, PATH=str(exe.parent) + os.pathsep + os.environ["PATH"])
    env.pop("HIL_POWER_MAP", None)  # baked in: must work without env (sudo -n drops it)
    found = shutil.which("uhubctl", path=env["PATH"])
    assert found and os.path.dirname(found).lower() == str(exe.parent).lower()
    r = subprocess.run([found, "-l", "1-1.2.1", "-p", "1", "-a", "cycle", "-d", "2"],
                       capture_output=True, text=True, env=env)
    assert r.returncode == 0, r.stderr
    assert read_calls(log)[-1]["action"] == "cycle"

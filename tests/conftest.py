import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


@pytest.fixture
def fake_map(tmp_path):
    """A map with two fake-backed targets whose calls land in calls.jsonl."""
    log = tmp_path / "calls.jsonl"
    data = {
        "backends": {"fake": {"type": "fake", "log": str(log)}},
        "targets": [
            {"id": "dut-a", "usb_path": "1-1.2.1.1", "backend": "fake", "channel": 0},
            {"id": "dut-b", "usb_path": "3-1.3.1", "backend": "fake", "channel": 5},
        ],
        "defaults": {"off_s": 0.0},
    }
    path = tmp_path / "power-map.json"
    path.write_text(json.dumps(data))
    return path, log


def read_calls(log):
    if not Path(log).exists():
        return []
    return [json.loads(line) for line in Path(log).read_text().splitlines()]

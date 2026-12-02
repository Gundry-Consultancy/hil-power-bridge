# hil-power-bridge

Hardware-agnostic DUT power control (`on` / `off` / `cycle(target)`), plus the
hooks that make Brent's WipperSnapper HIL harness (`hil/` on
`brentru/Adafruit_Wippersnapper_Arduino:add-hil-ci-cd`) use it, without editing
any of his files. The design and findings are in [REVIEW.md](REVIEW.md).

```
Brent's pytest (hil/firmware) ──► hil_board_utils.run_uhubctl ──► "uhubctl" on PATH
                                                                     │  (our shim)
                                       power-map.json ◄──────────────┘
                                             │
             ┌───────────────┬───────────────┼────────────────┬─────────────┐
          solenoid       esp_bridge      uhubctl (real)    command      controller
     (MCP23017 + hub   (S31 USB/IP     (ppps hubs)      (relay/plug)   (proposed
      soft buttons)     hub-port API)                                  /v1 route)
```

## Layout

| Path | What |
|---|---|
| `hil_power_bridge/core.py` | `PowerMap` (targets → backends), `PowerBridge.on/off/cycle/status` |
| `hil_power_bridge/backends.py` | `uhubctl`, `solenoid`, `esp_bridge`, `controller`, `command`, `esptool`, `fake` |
| `hil_power_bridge/shim.py` | uhubctl-compatible CLI + `install_shim()` |
| `hil_power_bridge/pytest_plugin.py` | `-p hil_power_bridge.pytest_plugin`: shim on PATH, `release_dac` guard, `serial_port` override, reserved-I2C warning, optional controller lease, UART emulator |
| `hil_power_bridge/from_topology.py` | controller topology export → power map (+ Brent board-entry skeletons) |
| `hil_power_bridge/uart_emulator.py` | PMS5003 frame generator/streamer for `uart/` tests, with optional mux route select |
| `hil_power_bridge/pulse/` | general `pwm_input` probe for the pwm tests (Brent's `PulseInProbe` API, plus declared capabilities) over pluggable capture devices: `pi_gpio` (Brent's own case), `serial_pulsein`, `sump`, `sigrok`, `esp_usbip_bridge`, `p4hil`, `siglent_scpi`; installed by the plugin without a power map |
| `firmware/pulse_counter/` | reference `serial_pulsein` firmware: Arduino sketch (ESP32/RP2/SAMD) and CircuitPython `code.py`/`boot.py` |
| `examples/` | rpi-hil006 power map + QT Py S3 board entry (examples only; regenerate them from the live controller) |
| `tests/` | hardware-free tests, plus a contract test against Brent's real `hil_board_utils.py` |

## Tests (no hardware)

```bash
cd C:\dev\misc\hil-power-bridge
py -3 -m pytest -q -p no:cacheprovider -W ignore::DeprecationWarning
# plus the contract test against Brent's real code (run it after every sync):
HIL_BRENT_DIR=<worktree>/hil py -3 -m pytest -q tests/test_brent_contract.py
```

You need Python 3.9 or later and pytest; PyYAML is only needed for `.yaml` maps. The
`-W` flag only silences an unrelated pytest-asyncio warning on Python 3.14.

## PWM probes (`pwm_input`)

The pwm tests need one thing from a probe: **digital logic-level monitoring of the
DUT pin, at a couple of times the signal's rate**. A 5 kHz PWM is 10k edges/s,
which a plain GPIO can follow, while a scope or logic analyser has far more
headroom. So every `pwm_input` type gives Brent's `PulseInProbe` API through one
general probe (`hil_power_bridge.pulse`). Each backend implements one primitive,
"level at the start plus edge times over a window", and declares its
**capabilities**. Brent's own `pi_gpio` is one backend among them.
`--hil-native-pi-gpio` sends `pi_gpio` back to his original class.

| type | device | kinds | throughput (default) | host-clock recording | port / config |
|---|---|---|---|---|---|
| `pi_gpio` | host GPIO, kernel edge timestamps (Brent's) | digital | 20k edges/s (`max_edge_hz`) | yes | `pin_map` {DUT: "D16"} |
| `serial_pulsein` | MCU running `firmware/pulse_counter` (Arduino ISR or CircuitPython PulseIn) | digital | 20k edges/s (`max_edge_hz`) | no | `port` |
| `sump` | any SUMP/OLS LA: Bus Pirate 5/6/7 (SUMP binmode, 2nd CDC), RP2 SUMP firmwares, ESP32 sniffers | digital (+decode) | device's max rate (metadata) | no | `port`, `profile` |
| `sigrok` | any sigrok-cli device, e.g. 24 MHz 8-ch fx2lafw | digital (+decode) | `samplerate_hz` (4 MHz) | no | `driver` |
| `esp_usbip_bridge` | bridge's virtual "ESP Perfetto Logic Analyzer" (CAFE:4001, usbip-attached) | digital (+decode) | 80 MHz | no | `url`: reads `features.logic_analyzer` (vid_pid, busid, rate) from `/api/capabilities`; else found by VID:PID; `gpio_map` |
| `p4hil` | the same analyser on a P4HIL, plus esp-harness `GPIO:READ?` for level | digital (+decode) | 80 MHz | no | `scpi_port`, `scpi_pins` |
| `siglent_scpi` | Siglent SDS824X HD over SCPI :5025 | digital + analog (+decode) | 2 GSa/s, 200 MHz bw | no | `host` |
| `wch_metro` | reserved: WCH Metro (USB / Ethernet / logic capture / DUT manipulation) | | | | |
| `ppk2` | reserved: Nordic PPK2 (supply + current, kind `power`), once the power bus is muxed | | | | |

- A **requirement** is a signal frequency × oversample (default 2), plus an
  edge-resolution floor when a duty tolerance matters:
  `pulse.require(probe, 5000, oversample=2, duty_tolerance=0.006)` skips the
  test with the reason. `test_pwm_platforms.py` checks this on every test.
  Brent's class declares nothing and is assumed capable.
- The scope is the only `analog` probe: voltages, ringing/spikes, rise/fall, and
  protocol decode on the instrument. It measures voltage, not power. Current and
  power are the PPK2's job.
- **Bridge logic capture today** (checked 2026-12-02 across esp-usbip-bridge
  branches): `CONFIG_USBIP_VIRTUAL_LOGIC_ANALYZER` is on for the default and
  `p4hil` (ESP32-P4) builds and **off on the S31 coreboard** ("the
  esp-perfetto-logic components are only pulled in on esp32p4"). The bridge's
  HTTP "capture" is serial (UART/CDC) only, and esp-harness has no measurement
  commands beyond `GPIO:READ?`. So an S31 bridge needs the analyser ported first.
  That is the API extension.
- esp-perfetto-logic is not plain OLS: its divider base is its max rate (80 MHz),
  it sends samples oldest-first, packed LSB-first at a power-of-two width covering
  the highest used channel (4 bits for its default D0-D3), and it takes an exact
  count through `0x85`. The `sump` backend auto-detects it (`profile:
  esp_perfetto`) from its metadata.

### The scope (`siglent_scpi`)

Example: `examples/hil-boards.feather-v2-scope.json`:

```jsonc
"pwm_input": {"type": "siglent_scpi", "host": "192.168.1.131", "pin_map": {"D21": "C1"}}
```

- Load the plugin (`-p hil_power_bridge.pytest_plugin`); the probe types work with or
  without `--power-map`.
- It measures with the scope's DUTY/PER/FREQ/MEAN/MAX/MIN only. Its WID read wrong
  (412us on a 200us period) and is not used.
- It sets the timebase and trigger through `:TIMebase:`/`:TRIGger:` and reads the
  timebase back. The legacy `TRSE` followed by `TRLV`/`TDIV` was silently dropped
  by the SDS824X HD. `close()` puts the bench's timebase and trigger back.
- `test_pwm.py::test_duty_update_timing` skips with it: a scope has no host-clock
  edge timestamps.
- Our cross-platform PWM tests live on `hil/brent-harness-on-v2` as
  `hil/firmware/pwm/test_pwm_platforms.py`. They cover ESP32/ESP8266/RP2/SAMD
  expectations, but only ESP32-family boards run today: Brent's harness flashes
  esptool merged images only, so the others skip with that reason.

## Power map

```jsonc
{
  "backends": {"solenoid:rpi-hil006": {"type": "solenoid"},
               "bridge:usbip-s31-d19bee": {"type": "esp_bridge", "url": "http://usbip-s31-d19bee.local",
                                            "token_env": "HIL_BRIDGE_TOKEN_S31"}},
  "targets": [{"id": "mcu-qtpy-esp32s3-n4r2-hil006", "usb_path": "1-1.2.1.1",
               "backend": "solenoid:rpi-hil006", "channel": 0}],
  "defaults": {"off_s": 2.0, "verify_hub_exists": true, "reserved_i2c": ["0x20"]},
  "uhubctl_passthrough": "/usr/sbin/uhubctl"      // optional: unmapped locations go to the real uhubctl
}
```

- `usb_path` is the physical USB path. It is the same string as Brent's
  `usb_device_path(location.hub, location.port)` and the controller's `hub_port_path`.
  The shim looks targets up by it.
- `verify_hub_exists` refuses to switch anything when the DUT's parent hub isn't in
  this host's `/sys/bus/usb/devices`, so a map built for another host can't press
  somebody else's solenoid.
- Generate the map from the **live** controller. Don't use an old topology.yaml:
  ```bash
  curl -s -H "Authorization: Bearer $HIL_API_TOKEN" "$HIL_API_BASE/v1/topology/export" > topo.yaml
  python3 -m hil_power_bridge.from_topology topo.yaml --host rpi-hil006 \
      --out power-map.json --boards-out hil-boards.generated.json
  ```

CLI: `python3 -m hil_power_bridge --map power-map.json {list|status|on|off|cycle} <id|usb_path>`.

## Running Brent's suite on rpi-hil006 through the bridge

This hasn't been run yet. These are the exact steps once the prerequisites are in place.
Before touching the DUT, take the controller lease, or stop the controller from scheduling it.

### 0. One-off host prerequisites on rpi-hil006

These are all missing today (checked read-only on 2026-11-26):
- `node` 18+, plus a ProtoMQ checkout at **adafruit/protomq `hil-work`** in `~/ProtoMQ`
  (`npm install && npm run import-protos && npm run build-web`). `main` lacks `/publish` and `/status`.
- `mklittlefs` on PATH.
- `~/Wippersnapper_Boards`, `~/Wippersnapper_Components` (main) and `~/Wippersnapper_Protobuf` (api-v2).
- A Python venv for Brent's requirements: `cd hil && python3 -m venv --system-site-packages venv && venv/bin/pip install -r requirements.txt`.
- uhubctl does **not** need to be on pi's PATH: the shim stands in for it.

### 1. Get the code onto the Pi

Push nothing. Copy it with rsync/scp from Windows, or `git bundle` the local branch:

```bash
# on Windows (Git Bash), from the worktree holding hil/brent-harness-on-v2
git bundle create /tmp/brent-v2.bundle origin/migrate-api-v2..hil/brent-harness-on-v2
scp -i ~/Downloads/rpi-hil-fleet /tmp/brent-v2.bundle pi@192.168.1.204:~/
scp -r -i ~/Downloads/rpi-hil-fleet /c/dev/misc/hil-power-bridge pi@192.168.1.204:~/hil-power-bridge
# on the Pi: clone adafruit migrate-api-v2, then fetch the bundle on top
git clone -b migrate-api-v2 https://github.com/adafruit/Adafruit_Wippersnapper_Arduino.git ~/ws-hil
cd ~/ws-hil && git fetch ~/brent-v2.bundle hil/brent-harness-on-v2:hil/brent-harness-on-v2 && git checkout hil/brent-harness-on-v2
```

### 2. Power map and board entry

```bash
cd ~/ws-hil/hil
python3 -m venv --system-site-packages venv && venv/bin/pip install -r requirements.txt
venv/bin/pip install -e ~/hil-power-bridge          # or: export PYTHONPATH=~/hil-power-bridge
# live map (see above), then sanity-check the target without switching anything:
venv/bin/python -m hil_power_bridge --map ~/power-map.json list
venv/bin/python -m hil_power_bridge --map ~/power-map.json status mcu-qtpy-esp32s3-n4r2-hil006
cp ~/hil-power-bridge/examples/hil-boards.qtpy-hil006.json ~/hil-boards.qtpy.json   # check location/pins
```

### 3. Firmware

Use a `WS_HIL_BUILD` build of the branch for the board (`*.combined.bin` + `*.partitions.bin`)
in `/home/pi/firmware/qtpy_esp32s3_n4r2`. Brent's `build-hil.yml` only builds the boards in his
`hil-boards.json` (the Feather V2). For the QT Py, build locally with `echo '#define WS_HIL_BUILD' > src/ws_hil_config.h`
(the file is gitignored), then the usual PIO env. CI is the usual path.

### 4. Run

Leave out his `--sudo` and `--uhubctl` options. `HIL_*` credentials come from `~/.config/hil/creds.env`,
as in his `run_firmware_suite.sh`.

```bash
cd ~/ws-hil/hil && set -a && . ~/.config/hil/creds.env && set +a
venv/bin/pytest firmware \
  -p hil_power_bridge.pytest_plugin --power-map ~/power-map.json \
  --boards ~/hil-boards.qtpy.json --board qtpy_esp32s3_n4r2 \
  --suite api -k "checkin" \
  --serial-log-dir logs --junitxml logs/junit-api.xml --log-cli-level=INFO --timeout=600
# optional: hold the controller's device lease for the session
#   HIL_API_BASE=http://<tachyon>:<port> HIL_API_TOKEN=... add: --power-lease --power-lease-device mcu-qtpy-esp32s3-n4r2-hil006
```

Start with `-k checkin`, then the system suite (`--suite system -k provisioning`), then widen.
Tests whose probe isn't in the board entry skip themselves.

### rpi-hil006 cautions

- **Never** add a `uhubctl` backend or `uhubctl_passthrough` there. The only ppps hub is the
  VIA `2109:3431` at `1-1`, and its port 2 feeds every DUT. The USB/IP vhci hubs 3 and 4 also claim ppps.
- The QT Py S3 is the strand board and policy keeps it always on.
  - Every api test power-cycles it (it has no `auto_reset`).
  - A power cycle resets the strand's TCA9548A latch.
  - WS-to-WS esptool flashing works, because WS honours the USB reset. CircuitPython-to-WS does not.
  - Agree with tyeth before using it. The alternative is a USB-UART-bridge DUT with `"auto_reset": true`,
    as with Brent's Feather V2. `1-1.2.4` (ttyUSB0) is a candidate; identify which board it is first.
- Brent's analog/digital_in/checkin_component_adds modules power the DUT **off after every test**,
  and fail if its tty name changes. Give the target a by-path `serial_port` in the map, so the
  plugin reports the stable by-path name rather than `ttyACMn`.

### Other hosts and hubs

- **macOS or another Linux with a uhubctl-capable hub:** a target with `"backend": "uhubctl:local"`.
  Real uhubctl is called with the map's path. The shim refuses to call itself.
- **Relay board or smart plug:** a `command` backend, for example
  `{"type":"command","on":"curl -fsS http://plug-{plug}/cm?cmnd=Power%20On","off":"…Off"}`,
  with `"plug": "3"` on the target.
- **S31 USB/IP bridge:** an `esp_bridge` backend (Bearer token from `token_env`; 409 means the hub is
  ganged). The DUT's tty comes back through USB/IP, so give the target a `serial_port`. The plugin then
  lets Brent's `find_port` find it. Re-attaching after power-on is still a controller job (see REVIEW.md).
- **New backend:** a class with `on(t)`, `off(t)`, optional `cycle(t, off_s)`, `status(t)` and a
  `remote` flag. Register it in `backends.TYPES`.

## Feather ESP32 V2 on the S31 bridge (first DUT, 2026-11-26)

Controller device `mcu-feather-esp32-v2-usbip-s31`: Feather ESP32 V2 (CH9102 `1a86:55d4`, serial
`5A6C041464`) on S31 bridge d07a04 (`usbip-bridge-s31`, 192.168.1.147) port `1-1.2`, received on
rpi-hil006 over USB/IP. It is in the live controller DB and in tachyon's `run/topology.yaml`.
A boot-log-only job attached it as `/dev/ttyACM5` on rpi-hil006.

Files: `examples/power-map.feather-v2-bridge.json` (bridge port power, by-id serial path) and
`examples/hil-boards.feather-v2-bridge.json` (basic suites only: `checkin/` plus the system
suite; no probes, so wiring-dependent tests skip).

ProtoMQ must use the protos the firmware was built from:

```bash
git clone -b hil-work https://github.com/adafruit/protomq.git ~/ProtoMQ
git clone -b api-v2 https://github.com/adafruit/Wippersnapper_Protobuf.git ~/Wippersnapper_Protobuf
echo '{ "protobufSource": "../Wippersnapper_Protobuf/proto" }' > ~/ProtoMQ/.env.json
cd ~/ProtoMQ && npm ci     # then its proto copy step, see the ProtoMQ README
export HIL_WS_PROTOBUF_DIR=~/Wippersnapper_Protobuf
```

Check the bundle versions match before a run: `src/protos/VERSION` on the firmware branch and
`~/Wippersnapper_Protobuf/VERSION` (both `2.0.0-alpha.1` on 2026-11-26, api-v2 at `32e2f30`).
ProtoMQ's `GET /api/status` reports the proto path and commit it loaded.

Still open for this board: the USB/IP re-attach after each bridge power cycle (phase 2), and
Node/npm, ProtoMQ `hil-work`, mklittlefs and the checkouts above on rpi-hil006.

### First controller run (2026-11-27): PASS

`examples/job.feather-v2-checkin.json` submitted to the tachyon controller as a `pytest-suite` job
(job `6d24cd23-64ab-4256-9491-ebbf2f4184fc`, secrets added at submit time). Clones
`tyeth/adafruit-Adafruit_Wippersnapper_Arduino@hil/brent-harness-on-v2` on rpi-hil006, reuses
`/home/pi/hil-venv`, runs `pytest hil/firmware --suite api -k checkin` with this plugin and the
Feather V2 map. Result: `test_checkin_response_ok` PASSED, 12 skipped (no probes / slow), in 128 s.
Firmware: `build-hil` artifact from draft PR tyeth/adafruit-Adafruit_Wippersnapper_Arduino#9.

Needed for bridge DUTs: `usbip_reattach` in the map. `on()` waits for the bridge to list the busid
and attaches it; `off()` detaches this host's import so the tty disappears (without that, every
power-off left the by-id path in place and the harness's wait_for_port_gone failed).

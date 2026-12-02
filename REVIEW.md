# Brent's HIL harness on migrate-api-v2: seams, power bridge and UART plan

Date: 2026-11-26. Builds on `C:\dev\misc\lost-work-scan\brent-hil-review.md`.

I made no pushes, PRs or GitHub comments. I only inspected rpi-hil006 and tachyon over SSH, read-only:
I ran nothing that switches power, ran no jobs and restarted no services.

## 1. Local branch

- **Branch:** `hil/brent-harness-on-v2`.
  - It is local only, with no upstream configured, so `git push` can't send it anywhere by accident.
  - It is checked out in worktree `C:\dev\arduino\Adafruit_Wippersnapper_Arduino\.claude\worktrees\agent-ad94084af72ed4823`. That worktree is ephemeral, but the branch ref lives in the shared repo.
- **Base:** adafruit `migrate-api-v2` @ `6ec9bbacc` (#1084).
- **On top:** Brent's 84 non-merge commits from `brentru/add-hil-ci-cd`. His 7 merges of migrate-api-v2 were dropped. Authorship is preserved: 83 by brentru and 1 by Mikey Sklar.
- **The rebase was not clean.** Three commits conflicted:
  - `.gitignore` conflicted in `6843c098a`, `473c1200a` and `9ff1cc21a`.
  - The 5 Wi-Fi platform headers conflicted in `9ff1cc21a` ("hide nearby WiFi scan results"). His `#ifndef WS_HIL_BUILD` guards conflicted with the hidden-SSID scan rework on migrate-api-v2.
  - Resolution: I took migrate-api-v2's code and reapplied only his guards.
- **Verification:**
  - The tip tree is byte-identical to `git merge-tree --write-tree origin/migrate-api-v2 brentru/add-hil-ci-cd` (tree `3df99962`).
  - The non-`hil/` diff against migrate-api-v2 is exactly his 510 lines: `build-hil.yml`, `hil_junit_summary.py`, `.gitignore` +3, and 17 lines in `src/` (the `WS_HIL_BUILD` include and guards, plus the `Device UID:` print).
- **Sync script:** `C:\dev\misc\hil-local\sync-brent-harness.sh`, with a `.ps1` wrapper. Steps:
  1. Fetches both branches.
  2. Computes the clean-merge tree, and stops if that merge itself conflicts.
  3. Rebases onto a scratch branch, auto-resolving by path: `hil/**`, `build-hil.yml` and `hil_*` scripts go to Brent; everything else goes to migrate-api-v2; `.gitignore` takes the merge's copy.
  4. Verifies the tip tree. If it differs, it adds one "reconcile" commit, so the tip always equals the clean merge.
  5. Backs up the old branch to `refs/hil-sync-backup/...` and moves the branch.

  Options: `--dry-run` builds and compares without moving anything; `--no-auto` stops at the first conflict. I tested it with `--dry-run`: it gives the same tree as the hand-resolved branch, with the guards landing in a reconcile commit rather than in his commit.

  The script refuses to run, before it changes anything, when the branch is checked out in a different worktree. It's checked out in the agent worktree today, so run it with `--worktree <that path>`, or first check the branch out wherever you want to keep it. If that agent worktree gets cleaned up, the branch ref survives in the shared repo.

## 2. Seams in Brent's harness

Paths are relative to `hil/`.

| Seam | Where | How it's called | Hook options | Chosen |
|---|---|---|---|---|
| **Power: uhubctl** | `hil_board_utils.py`: `find_uhubctl()` (PATH first, then `/usr/sbin/uhubctl`); `run_uhubctl(args, uhubctl=None, sudo=True)` → `subprocess.run([sudo -n] uhubctl …)`; `uhubctl_args(hub, port, action, delay)` = `-l HUB -p PORT -a on\|off\|cycle [-d N]`; `_power_on/_power_off/_power_cycle(hub, port, uhubctl, sudo)`; `power_cycle_board(entry, delay=2, uhubctl, sudo, confirm_off, off_timeout)`; `SerialMonitor.port_reset(entry, delay, timeout, uhubctl, sudo, confirm_off)` | `checkin` fixture and checkin/mqtt/network/provisioning tests call `serial.port_reset(board.entry, timeout=15, confirm_off=True, **power)`. **analog, digital_in and checkin_component_adds call the private `hil_board_utils._power_on/_power_off(loc["hub"], loc["port"], **power)` directly.** `power` fixture = `{"uhubctl": --uhubctl, "sudo": --sudo}`. `tests_hil_board_utils/*` also parse `uhubctl -l H -p P` status output. | (a) fake `uhubctl` on PATH; (b) monkeypatch `run_uhubctl`; (c) monkeypatch `_power_*` and `power_cycle_board`; (d) a PR to his repo adding a power backend | **(a) shim on PATH**, installed by the plugin. The uhubctl CLI is the one contract every call path shares, including his standalone `hil_power_cycle_monitor.py`. It survives Python refactors, and his pre-power hooks still run because they are called before the subprocess. Status output matches his `port_status()` regex. |
| **Module-scoped power fixtures** | `analog/test_analog_in.py`, `digital/test_digital_in.py` and `checkin/test_checkin_component_adds.py` have autouse `powered_between_tests` (`_power_on` + `wait_for_port` before each test; `_power_off` + `wait_for_port_gone` after) and `powered_after_module` (`_power_on`). **They fail if the tty name differs from `board.port`.** | autouse in those modules | the same shim | Covered by the shim, which the contract test exercises. On busy hosts `ttyACMn` renumbers, so give the target a by-path `serial_port`: the plugin's synthetic port keeps the stable by-path name as `device`. |
| **Pre-power hooks** | `add_pre_power_hook` / `_run_pre_power_hooks` (before off, cycle and esptool) | `probe` and `dac_probe` register `probe.release` | none needed | Kept intact, because the shim sits below them |
| **Host-I2C after-test DAC release** | `firmware/conftest.py` autouse `release_dac` → `hil_probe.release_dac()` writes 0x60 on `busio.I2C(board.SCL, board.SDA)` after **every** test; `OSError` → `pytest.fail` | autouse | A conftest fixture can't be overridden from a plugin; patch the module attribute instead | **Plugin wraps `hil_probe.release_dac`**: by default it only runs when the board entry has an `analog_input` probe. Without this, every test on a host with no MCP4728 at 0x60 fails at teardown, and it would write blindly to whatever does answer at 0x60. |
| **Host-I2C address clash** | `hil_probe.Probe` (`digital_gpio`, MCP23017, address from entry, Brent uses `0x20`) | probe fixtures | entry validation | **Plugin warns** when a probe uses a `reserved_i2c` address. rpi-hil006's solenoid driver is an MCP23017 at 0x20 on the same Pi bus, so `digital_gpio @0x20` would fire hub solenoids. |
| **Serial port discovery** | `find_port(entry)` / `wait_for_port` / `wait_for_port_gone` → `match_serial_ports(list_serial_ports(), usb_device_path(hub, port))`. These compare pyserial `location` (Linux sysfs form `1-1.2:1.0`). `validate_board_entry` requires `location.hub` to match `^\d+(-\d+(\.\d+)*)?$` and `port` to be an int ≥ 1. | `board` fixture, `_current_port`, `port_reset` | patch `list_serial_ports`, or add `serial_port` support in his code | Native hub ports: **nothing to do**, `location` = the controller `hub_port_path` split in two. USB/IP or by-id ports: the **plugin adds a synthetic port** (`device = realpath(serial_port)`, `location = usb_path:1.0`) through `list_serial_ports`, which covers all three functions. Upstream ask: `serial_port` in the board entry. |
| **ProtoMQ** | `hil_protomq.ProtoMQServer(directory=$HIL_PROTOMQ_DIR or ~/ProtoMQ, mqtt_port=$HIL_PROTOMQ_PORT or 1884, http_port=$HIL_PROTOMQ_HTTP_PORT or free)` runs `node main.js` per test. It needs the `/publish` and `/status` routes from **adafruit/protomq `hil-work`**. `broker_creds` host = `$HIL_PROTOMQ_HOST` or `lan_ip()`. `encoded_sizes()` also shells out to `node`. | `protomq` fixture, function scope | env vars (already supported) | **Env vars.** Set `HIL_PROTOMQ_HOST` on multi-homed hosts (tachyon, or rpi-hil006 with wlan + eth). An "attach to an existing broker" mode would need an upstream change or a fixture override in a conftest we own (deferred). |
| **Flashing** | `esp_erase_flash` / `esp_flash` / `esp_flash_fs` → `esp_find_esptool()` (PATH `esptool`/`esptool.py`) → `esp_run_esptool` (runs the pre-power hooks). LittleFS from `mklittlefs` sized from `partitions.bin`. Firmware dir: `--firmware-dir` or entry `firmware_dir` (`*.combined.bin` + `*.partitions.bin`). | `flashed_board` fixture | PATH | **None needed.** The tools must be on PATH. ESP-only; RP2040/SAMD/nRF are out of scope. |
| **Board config** | `--boards` (default `hil/hil-boards.json`), `--board`, entry keys `chip, flash_baud, read_baud, auto_reset, location, firmware_dir, api_tests, system_tests, skip_tests, probes{}`. Board definition from `$HIL_WS_BOARDS_DIR` (`~/Wippersnapper_Boards`). | `board`, `board_definition` | CLI options | **Our own boards file**, passed with `--boards`. `from_topology --boards-out` writes skeletons from the controller DB. |
| **Camera** | `hil_camera.capture()` → `rpicam-still -n -t … --camera N [--roi]`, then the OpenAI vision model (`OPENAI_API_KEY`, `$HIL_VISION_MODEL`, `$HIL_CAMERA_ROI`, `$HIL_CAMERA_SCENE`). Used only by `pixels/`. | `hil_camera` fixture (fails without `OPENAI_API_KEY`) | fake `rpicam-still` on PATH that fetches from the camera-server; or patch `hil_camera.take_photo` | **Deferred.** rpicam-still can't open the CSI camera while `hil-camera-server` owns it. The next step is a `take_photo` patch that saves `GET <camera-server>/?full=1&exposure=…`. |
| **UART** | see §4 | | | |
| **Pi-only probes** | `PulseInProbe` (gpiod/lgpio), `Probe`/`DacProbe` (Blinka `board.SCL/SDA`), DS18B20 and NeoPixel strand wired to the DUT | probe fixtures, which skip when the entry has no probe | — | Leave out of the entry until wired |
| **macOS-isms** | None in the code. The code is actually **Linux-only**: pyserial `location` in sysfs form, `prctl` (already guarded), `rpicam-still`, gpiod/lgpio, `sudo -n`, and udev rules in INSTALL.md. On macOS the uhubctl location and pyserial location formats differ (not verified here). | — | — | The shim works anywhere. Port discovery on macOS would need the `serial_port` override. |
| **CI** | `build-hil.yml`: `hil-test` runs on `[self-hosted, wshil]`, gated to `brentru/…`. hil-prep re-clones Boards/Components/Protobuf into `~`. Credentials come from `~/.config/hil/creds.env`. | — | — | Not used locally |

**Why the shim beats the alternatives:**
- A monkeypatch of `run_uhubctl` or `_power_*` breaks the moment he renames a private function. The tests call `_power_on`/`_power_off` directly, so he may well rename them.
- A shim only depends on him running `uhubctl` with `-l/-p/-a`.
- The plugin keeps the Python-level patches limited to two public-looking module attributes, `hil_probe.release_dac` and `hil_board_utils.list_serial_ports`. `tests/test_brent_contract.py` re-checks the whole path against his real `hil_board_utils.py` after each sync. It passes today: 5/5, on Windows, through the `.bat` shim.

**Shim gotchas, which the code handles:**
- The shim is first on PATH, so it beats `/usr/sbin/uhubctl`. Don't pass `--uhubctl`.
- The map path is baked into the generated script, so it still works under `sudo -n`, which drops the environment. Running without `--sudo` is still preferred.
- There is a recursion guard. The real-uhubctl backend refuses a path whose file carries the shim marker.
- `confirm_off=True`, which most tests use, sends separate `off` and `on` calls. The esptool backend deliberately **fails on `off`**, so a test can't pass without a real power cut.
- Unmapped locations exit 1, or go to `uhubctl_passthrough` if one is set.

## 3. Power backend inventory (tyeth's bench)

Source: the canonical repo `Gundry-Consultancy/sbc-mcu-dut-controller`.
- Newest code is worktree `C:\dev\python\cpython\sbc-mcu-dut-controller\.claude\worktrees\esp-usbip-prs-s31-flash-bdedc9` (`976e9bd`).
- Tachyon runs `~/dev-projects/python/usbip-hil-controller` on branch `codex/usbip-uat-live` @ `be77355`.
- `C:\dev\misc\usbip-hil-controller` is an empty clone, and `C:\dev\python\cpython\usbip-hil-controller` is a July copy, but it holds `run/topology.yaml`.

| # | Power type | Controller code | Mechanism | Bridge backend |
|---|---|---|---|---|
| 1 | **Solenoid-pressed hub buttons** (Adafruit 8-ch solenoid driver, MCP23017 @0x20 on the host Pi; Genesys GL850G `05e3:0610` sub-hubs with soft-latch per-port buttons) | `adapters/solenoid_hub.py` `SolenoidHubAdapter`; `scripts/solenoid_hub_cli.py` deployed at `/opt/hil/` (present on rpi-hil006) | `python3 /opt/hil/solenoid_hub_cli.py port_on <ch>` / `port_off <ch> --off-duration 1.0` ×2, 120 ms apart; ch 0-7 power, 8-15 BOOTSEL; DB `solenoid_channel` | `solenoid` (local, or `ssh: pi@host`) |
| 2 | **esp-usbip-bridge hub-port power** (ESP32-S31 bridges `usbip-s31-d19bee`/`-d19c04`) | `adapters/esp_usbip_bridge.py` `EspUsbipBridgeClient.port_on/off/cycle` | `POST http://<bridge>/api/ports/{hub_port_path}/on\|off {"force":bool}`, `Bearer $<token_env>` (e.g. `HIL_BRIDGE_TOKEN_S31`); 202 = pending, 409 = ganged or hub-port; state from `GET /api/usb/hubs` `ports[].power == "on"\|"off"`; DB `power_control: bridge-port[:force]` | `esp_bridge` |
| 3 | **uhubctl per-port power** (ppps hubs). **Do not use it on rpi-hil006**: the VIA port 2 feeds every DUT, and vhci hubs 3 and 4 claim ppps too. rpi-hil006 shows a **VIA `2109:3431`** hub at `1-1` with ppps; the Genesys sub-hubs are ganged. Brent's RSHTECH RSH-ST10C (`0bda:0423`) is mentioned in the controller notes, but **no 0bda hub enumerates on rpi-hil006 today**. | controller: inventory only (`adapters/usbip_inventory.py` runs `sudo -n uhubctl`); there is no switching backend (it's in a design note) | `uhubctl -l HUB -p PORT -a …` | `uhubctl` (real) |
| 4 | **esptool reset** (no power cut: watchdog, then DTR/RTS hard reset) | `adapters/flashers/esptool.py` | `esptool --after watchdog_reset flash_id` | `esptool` (cycle only; off raises) |
| — | Bridge USB reset (`POST /api/usb/devices/{busid}/reset`): a rescue, not power | `adapters/bridge_rescue.py` | — | not wrapped |
| — | Relays and smart plugs | **none in the controller** | — | `command` (generic, templated) |
| — | Controller as the single owner | **no `/v1` power route.** The `/ui/devices/{id}/power/{on,off}` and `/reset` routes use a cookie, return HTML and only work for solenoids. firmware-bench `power_cycle` **powers the DUT off at teardown** | — | `controller` (stub for a proposed `POST /v1/devices/{id}/power`) |

"3 hub types" as found: VIA 2109 (ppps), Genesys GL850G/GL3523 (ganged, with solenoid buttons), and the bridge's own hub, whose model isn't recorded (per-port per its `power_switching` field). Brent's Realtek hub is a fourth candidate. Confirm with tyeth.

## 4. The prototype: `C:\dev\misc\hil-power-bridge\`

- `PowerMap` / `PowerBridge.on/off/cycle/status(key)`: a key is a target id, a USB path, or `hub:port`.
- Backends: `uhubctl`, `solenoid`, `esp_bridge`, `controller` (proposed route), `command`, `esptool`, and `fake`.
- `verify_hub_exists`: before a local switch, the DUT's **parent hub** must exist in `/sys/bus/usb/devices`. This guards against using another host's map.
- `shim.py`: a uhubctl-compatible CLI (on/off/cycle/toggle, numeric aliases, port lists, status output) and `install_shim()` (`sh` wrapper on Linux/macOS, `.bat` on Windows).
- `pytest_plugin.py`: loaded with `-p hil_power_bridge.pytest_plugin --power-map …`.
  - Installs the shim on PATH.
  - Adds the `release_dac` guard, the `serial_port` override and the reserved-I2C warning.
  - `--power-lease` takes a controller `exclusive_device` lease (POST `/v1/leases`, DELETE `/v1/leases/{id}`).
  - Adds an autouse UART emulator for `uart/` tests.
  - The UART emulator registers its `pause()` as one of Brent's **pre-power hooks**: no frames, TX held low via a serial break, until the DUT's port has been back for 2 s. This follows his rule that nothing may drive DUT pins through a power change or flash.
  - Exposes a `hil_power` fixture for new tests.
  - The lease is sent with `expires_at` (now + 4 h), because the controller has no default TTL and a killed pytest would otherwise block the DUT. A 409 becomes a clear `UsageError`.
  - I smoke-tested it against Brent's real conftest (`--collect-only --suite api`): it collects 123 tests and the 0x20 warning fires for his `hil-boards.json`.
- `from_topology.py`: turns the controller export into a power map plus board-entry skeletons, using the same rules as the controller's `_stage_power_cycle`.
- Tests: 38 pass on Windows with no hardware, including 5 contract tests against his `hil_board_utils.py` (`HIL_BRENT_DIR=…`). The README has the exact steps for rpi-hil006.

## 5. UART plan

**What his `uart/test_uart_pms5003.py` assumes:**
- **Device:** a real PLANTOWER PMS5003, with its TX → DUT RX and its RX → DUT TX. It's read with the PM25 driver (`cfgDevice.pm25aqi.isPm1006=false`).
- **Pins:** from the board entry `probes.uart_sensor = {"type":"pms5003","pin_rx":"D7","pin_tx":"D8"}`. That is the Feather ESP32 V2 RX/TX. `pin_*` must match `D<n>`, because the Remove log line parses the number from `pinRx`. `type` must stay `pms5003`, because `_check_type` validates it.
- **Serial:** `baudRate` and `inverted` come from Wippersnapper_Components `components/uart/pms5003/definition.json` (9600, not inverted); `PF_8N1`; timeout 1000 ms.
- **Timing:** period 10 s; the first event within 20 s; data within 180 s; modify intervals of 10 s, −0.5/+2 s; `drvUartPm25::begin()` waits 3 s.
- **Asserts:** one `uart.event` per period with every subcomponent type in definition order, each `floatValue >= 0`; nothing after Remove; `error.component "Port not found for removal"` for a Remove without an Add. **No exact values are checked**, so emulated frames pass as long as they are valid.
- It doesn't use the host serial port at all. The host is passive.

**Phase 1, directly on one board (QT Py ESP32-S3 N4R2 on rpi-hil006):**
- Board entry: `"uart_sensor": {"type":"pms5003","pin_rx":"D16","pin_tx":"D5"}`. That's QT Py S3 RX=D16, TX=D5, from Wippersnapper_Boards `uartRx`/`uartTx` (example in `examples/hil-boards.qtpy-hil006.json`).
- Emulator source: a **3.3 V USB-UART adapter** (CP2102N/FTDI) on the Pi, addressed by `/dev/serial/by-id/...`. Wiring:
  - adapter TX → QT Py RX (D16)
  - adapter RX ← QT Py TX (D5), optional
  - GND shared

  It works on any host, including a Mac.
- Alternatives:
  - The Pi's own UART. `/dev/serial0` → `ttyS0` currently carries **`console=ttyS0,115200` and an active `serial-getty@ttyS0`**, so it must be freed first.
  - The PL011 overlays on a Pi 4 (my recollection, check the overlays README): `uart3` is GPIO4/5, which clashes with the enabled `w1-gpio` (GPIO4 default); `uart4` is GPIO8/9, which clashes with SPI (on); `uart5` is GPIO12/13 and looks free (to verify).
  - The bench's Raspberry Pi Debug Probe exposes a UART (`…CMSIS-DAP…-if01`), if it isn't otherwise in use.
- Power map knob: `"uart_emulator": {"type":"pms5003","port":"/dev/serial/by-id/…","baud":9600,"period_s":1.0,"values":{…}}`. The plugin's autouse fixture streams valid 32-byte frames (`0x42 0x4D`, length 28, 13 words, sum checksum) during tests under `uart/`.
- **Hardware:** a CP2102-class TX idles high even when the port is closed, so a switched-off DUT gets back-powered through its RX pin. Two mitigations:
  - The emulator holds a break (TX low) while paused.
  - Also fit a **series resistor of about 1 kΩ** on emulator TX → DUT RX.
  In phase 2 the mux's `/api/isolate` disconnects it outright.
- Later: an upstream test using `values` and `corrupt=True` frames to assert exact PM values and bad-frame resilience.

**Phase 2, routed through a mux (like the I2C strands):**
- The mux API (`sbc-dut-analog-mux-api-circuitpy`) switches two analog lines per route (ADG729 dual 4:1 / ADG728 pair), and TX/RX are two lines, so the hardware fits. The emulator's TX/RX go to the switch common pins, and each channel goes to one DUT's RX/TX.
- **Blocker:** `Router.select` and `select_channel` **isolate every group first**, so one mux instance can only route one bus at a time. Either:
  - (a) run a **second mux instance** for UART (its own ESP32-S3 + ADG729, group `uartA`), or
  - (b) change the mux API to isolate per bus (e.g. a `bus: "i2c"|"uart"` field on groups, with `select` only isolating groups on the same bus).
- Recommendation: (a) now, (b) later.
- Knob: `"uart_emulator": {…, "mux": {"url":"http://uart-mux.local:8080","token_env":"HIL_UART_MUX_TOKEN","group":"uartA","channel":<n>}}`. The fixture calls `POST /api/groups/uartA/select/<n>` before streaming.
- The controller side would want a `uart_strand` peripheral, like `i2c_strand`, so `target.requires` can pick it.
- Other knobs needed:
  - per-DUT `pin_rx`/`pin_tx` in the board entry, from Wippersnapper_Boards `uartRx`/`uartTx`;
  - adapter port and baud;
  - mux URL, group, channel and token env;
  - which UART component to emulate (`pms5003` now; GPS NMEA later, for which `adafruit-circuitpython-gps` is already in his requirements).

## 6. Open questions and blockers

0. **First DUT choice.** `mcu-qtpy-esp32s3-n4r2-hil006` is the strand board and is kept always on.
   - Brent's api tests power-cycle it every test, and each cycle resets the TCA9548A latch.
   - WS→WS flashing via esptool works, because WS honours the USB reset. CircuitPython→WS needed the controller's no-settle recovery.
   - Confirm with tyeth, or use a USB-UART-bridge DUT with `auto_reset` (Brent's own pattern; `1-1.2.4`/ttyUSB0 is a candidate, but identify it first).

1. **adafruit/protomq `hil-work`** (`/publish`, `/status`) is still unmerged. rpi-hil006 also lacks `node`, `mklittlefs` and the Wippersnapper_* checkouts.
2. **The power map must come from the live DB.** The Jul-1 `run/topology.yaml` disagrees with today's by-path listing on rpi-hil006:
   - 1.2.3 is a ttyACM, not the CP2104;
   - 1.2.4 is a USB-UART bridge;
   - the Huzzah CP2104 serial isn't in by-id.

   Re-derive the solenoid channel per path with the sysfs-diff method before the first switch. Also check whether QT Py ch0 (`1-1.2.1.1`, on sub-hub `1-1.2.1`) takes any sibling down with it.
3. **Controller:** add `POST /v1/devices/{id}/power {action, off_s}`, which respects leases and covers solenoid, bridge and esptool. It would make the `controller` backend real and remove the direct-hardware bypass. Until then, use `--power-lease`.
4. **S31 / USB-IP DUTs (phase 2):** after a bridge port is powered back on, the tty only comes back once the controller re-attaches it. vhci locations aren't stable. The `serial_port` override covers discovery, but re-attaching needs a controller hook.
5. **`release_dac` and host I2C:** what is at 0x60 on rpi-hil006's I2C-1 is unknown, because `i2cdetect` isn't installed. The guard keeps `release_dac` off unless the entry declares an `analog_input` probe.
6. **Hub inventory:** confirm the "3 hub types" with tyeth. Brent's Realtek ppps hub isn't attached to rpi-hil006 today.
7. **Camera:** a `take_photo` patch to camera-server, and whether to keep the OpenAI verdict.
8. **Upstream asks for Brent** (optional, since the shim makes them unnecessary for power): `serial_port` in board entries; a ProtoMQ attach mode; and making `release_dac` conditional on an `analog_input` probe.

# Desolder Station

Web-controlled 3-axis machine (repurposed Geeetech A10 frame) that desolders and resolders wires on headphone
mainboards. Python 3.11+, FastAPI + WebSockets, GRBL 1.1 / FluidNC over USB serial, SQLite history, plain
HTML/CSS/JS front-end (no npm, no build step). **The Geeetech A10 / GT2560 board runs Marlin** (`connection.driver: marlin`, see [docs/MARLIN_GT2560.md](docs/MARLIN_GT2560.md));
`driver: grbl` is for GRBL/FluidNC boards only. The app never uses the heaters.

> **Safety first.** A hot iron and moving axes. Do the first runs with the iron **removed or cold**, using
> *Demo mode*, then *Dry run*. Pad coordinates in the two Sony files are **placeholders**: measure and calibrate before any hot run.

## Assumptions made when building
The prompt left three placeholders open. Defaults used: controller **GRBL 1.1 on Arduino Uno + CNC shield + TMC2209**
(FluidNC works with the same `driver: grbl`), host **Raspberry Pi 3/4** reached at `http://<host>:8000`. All of this is configuration only.

## Quick start (make-style commands)
```bash
# install
python3 -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]"            # camera support: pip install -e ".[dev,camera]"

# run, real hardware (edit config/machine.yaml: connection.port first)
desolder-station                    # same as: python -m desolder_station.main

# run, simulator (no hardware; the whole stack incl. UI works)
desolder-station --simulate         # optional: --sim-speed 20 for faster demos

# test (simulator only)
pytest
```
Open `http://localhost:8000` (or `http://<pi-hostname>.local:8000`). Interactive API docs: `/docs`.
Options: `--host`, `--port`, `--root` (dir with `config/` and `data/`), `--config-dir`, `--data-dir`; env `DESOLDER_ROOT`, `DESOLDER_TOKEN`.

### First-run checklist
1. `pip install -e ".[dev]"`, then `pytest` (all green).
2. `desolder-station --simulate`, open the UI, Machine page -> Unlock, Home.
3. Run page -> pick a model, mode **Dry run**, tick the checklist, Start. Watch the position readout.
4. Mode **Simulate** runs a full contact cycle on a private simulator (no checklist needed).
5. Only then connect the real machine (iron cold), run **Dry run**, **Test touch** (Calibrate), and finally a real run.

## Repository layout
```
config/machine.yaml            machine description (axes, feeds, parking, outputs, tension, safety, server)
config/models/<id>.yaml        one file per headphone model (hot-reloaded); _example_template.yaml documents every field
data/                          runtime: SQLite db, rotating log, calibration.json
src/desolder_station/          app: motion/, engine/, config/, storage/, camera/, api/, web/, services.py (Station container)
systemd/desolder-station.service
tests/                         pytest suite (simulator only)
```

## Architecture notes
* **Serial IO**: a dedicated reader *thread* per connection hands lines to the asyncio loop with `call_soon_threadsafe`; writes are tiny and happen
  directly from the loop. Chosen over `pyserial-asyncio` because it behaves identically on Linux/Windows, never blocks the loop, and real-time
  bytes (`?`, `!`, `~`, `0x18`, `0x85`) bypass every queue (E-stop software latency is a few ms; tested < 100 ms).
* **Streaming**: *send one line, wait for `ok`*, then wait for `Idle` (fresh status). No character counting: completion is exact, errors map to
  one command and the stall watchdog is unambiguous. Circle touch patterns stream segments with `wait=False` so GRBL's planner keeps moving.
  Per-command timeout plus stall watchdog (`safety.stall_timeout_s`: no status, or no position change while moving).
* **Settings**: on connect the driver reads `$$`, warns about `$22` (homing), `$20` (soft limits), `$13` (inches) and never changes anything.
  Editing `$` values needs an explicit unlock in the UI.
* **Coordinates**: all moves use `G53` (machine coordinates). Pad position = template origin + pad xy + calibration offset; contact Z = origin Z
  (or taught model contact Z) + `z_contact_offset` + pad dz. Camera convention: `tip = camera + offset`; centring the camera on tip-target T moves
  the head to `T + offset`; a position saved in camera view converts back with `head - offset`.
* **`M9` gotcha**: GRBL's `M9` turns off both `M7` and `M8`. The driver re-asserts the other output after an `M9`. G-code is locked out in an
  alarm, so wire the iron relay fail-safe (iron off when the control signal is off).
* **Pause**: takes effect at the next step boundary; during a contact dwell it lifts the iron to safe Z and *Resume* restarts the current pad phase.
* **Abort**: feed hold -> soft reset (if held) -> lift to safe Z (only if the controller allows) -> outputs off -> park. After an alarm or disconnect
  no motion is attempted; outputs are switched off if the link still exists.
* **Per-pad errors** prompt Retry / Skip / Abort; alarms, disconnects and E-stop end the job (state `error` / `aborted`) with the reason logged.
* `outputs`, `tension.mode`: `passive` (no actuator), `spindle_pwm` (`M3 S<n>`), `axis` (aux axis letter, needs FluidNC or a 4-axis GRBL fork).
* YAML note: `on:` / `off:` are plain strings here (the loader disables YAML 1.1 booleans).

## Safety rules implemented
XY travel only at/above `safe_z` (except within `pad_approach_radius_mm` of a pad or the tip cleaner); never below contact Z minus
`max_z_press_below_contact_mm`; dwell clamped to `max_contact_dwell_s`; jog clamped to the selected step and machine limits (XY jog below safe Z
limited to `low_z_jog_max_mm`); jobs refused unless connected, homed (if required), no alarm, model valid, checklist done; one job at a time and
**no motion commands while a job runs** except pause/abort/E-stop; E-stop locks motion until *Unlock*; iron-idle warning and automatic off
(`iron_idle_warn_s`, `iron_idle_off_s`); shutdown lifts Z and switches outputs off.

## Drill (filament pusher motor)
The spare extruder ("filament pusher") motor can be used as a drill. Press **Enable drill** on the Axes or Machine page (saved in `data/local.json`; or set `drill.enabled: true` in `machine.yaml`) and pick how it is driven:
* `mode: spindle_pwm` (default): the motor driver / ESC is fed by the spindle output; the app sends `M3 S<n>` (speed 1..100 % maps to `min_s..max_s`) and `M5`.
* `mode: axis`: the motor sits on a spare axis (`axis.letter`, needs FluidNC or a 4-axis GRBL build). Spinning is a long relative jog at `max_feed x speed %`, cancelled instantly with the jog-cancel byte.

On the **Axes** page (jog + drill; the drill is also on the Machine page): **Spin** (speed + time, auto-stops, never longer than `drill.max_run_s`), **STOP drill** (works any time, also during a job),
and **Drill here** (plunge `depth_mm` below the current Z, retract, stop; limited by `drill.max_depth_mm`, `plunge_feed`, `retract_feed`).
Touch the surface first (Calibrate) because depth is relative to the current Z. API: `POST /api/drill/start|stop|cycle`.
E-stop, alarms, job aborts and shutdown all stop the drill. Spin and drill-here are refused while a job runs; the drill is not part of planned jobs.
Never spin the drill with the iron hot and in the way, and clamp the board.

## Hardware wiring overview
```
Pi/PC --USB--> Arduino Uno (GRBL 1.1) + CNC shield V3 (TMC2209 in STEP/DIR mode)
  X, Y steppers (belts)    -> shield X, Y   endstops X min, Y min
  Z stepper (lead screw)   -> shield Z      endstop Z (A10 is at min; homing up away from the work is safer: set $23)
  M8 (coolant) -> relay/SSR -> iron / T12 station power      (outputs.iron_power, fail-safe wiring)
  M7 (coolant) -> relay     -> fume fan                      (outputs.fume_fan)
  SpnEn (optional)          -> tension actuator              (tension.mode: spindle_pwm)
  USB camera -> host (optional, OpenCV)
```
Keep mains wiring professionally isolated and add a hardware cut for the iron if possible.

## Recommended GRBL `$` settings (starting points, verify!)
| Setting | Value | Why |
|---|---|---|
| `$13` | 0 | Report in mm (software expects mm) |
| `$20` | 1 | Soft limits on (needs homing) |
| `$21` | 0/1 | Hard limits only with reliable, noise-free endstops |
| `$22` | 1 | Homing enabled |
| `$23` | per machine | Homing direction mask |
| `$24`/`$25` | 50 / 400 | Homing feed (slow, precise) / seek, mm/min |
| `$26`/`$27` | 250 / 2 | Debounce ms / pull-off mm |
| `$100`,`$101` | 80 | X/Y steps/mm (see below) |
| `$102` | 400 | Z steps/mm (see below) |
| `$110`,`$111` | 3000 | X/Y max rate mm/min (travel_feed 1500 is well below) |
| `$112` | 600 | Z max rate (z_rapid_feed 600) |
| `$120`,`$121` | 200 | X/Y acceleration mm/s^2 (gentle: tiny pads, wires) |
| `$122` | 50 | Z acceleration |
| `$130`,`$131`,`$132` | 220 / 220 / 100 | Max travel, **must match `axes` in machine.yaml** |

**Finding steps/mm**: `steps/mm = (motor steps/rev x microsteps) / mm per rev`. A10 X/Y: 200 x 16 / (GT2 2 mm pitch x 20 teeth = 40 mm) = **80**.
A10 Z (T8 lead screw, 8 mm lead): 200 x 16 / 8 = **400** (check your screw lead). TMC2209 in STEP/DIR mode: choose microstepping with MS1/MS2
(see your board's table), set Vref for ~0.8 x motor rated current (A10 motors ~1 A), StealthChop for silence. Verify with `G91 G1 X10 F300`
and a caliper/dial indicator; scale `$100` by `commanded / measured`; repeat for Y and Z. Lower `$120/$121` until no steps are lost over 100 repeats.

## Adding a new headphone model
1. Make a magnetic template plate that holds the mainboard in a fixed position; give it an id (e.g. `T-720`).
2. `cp config/models/_example_template.yaml config/models/brand_model.yaml` (or use *Models -> New / Import YAML*).
3. Enter id, name, template, iron info and pads (x, y relative to the datum, from CAD or measurement).
4. Models page: validation errors/warnings appear live; the pad map shows the layout.
5. Calibrate: jog the tip to the template datum -> **Set origin**. For each pad **Test touch** and **Save pad XY here** (offset or overwrite). Teach contact Z in 0.01 mm steps.
6. **Dry run** (iron cold/removed) and check alignment by eye/camera. 7. Real run on a scrap board, then the real board.

Calibration lives in `data/calibration.json` (history + undo), never in the model YAML.

## Run as a systemd service on a Raspberry Pi
```bash
sudo hostnamectl set-hostname desolder          # static hostname -> http://desolder.local:8000 (avahi)
sudo usermod -aG dialout pi                     # serial permission (log out/in)
cd /home/pi/desolder_station && python3 -m venv .venv && .venv/bin/pip install -e ".[camera]"
sudo cp systemd/desolder-station.service /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now desolder-station
journalctl -u desolder-station -f
```
**Auth token**: set `server.auth_token` in machine.yaml or `Environment=DESOLDER_TOKEN=...` in the unit. The UI asks for it; REST needs
`Authorization: Bearer <token>`; WebSocket and camera URLs use `?token=`. Trusted LAN only: traffic is not encrypted.

## Troubleshooting
**Port will not connect (e.g. Windows `COM4`)** - work through this in order:
1. Hover the version badge in the top bar: it shows which copy of the code, config folder and data folder are *really* running. If the path is not the folder you just unzipped,
   you are running an old install (`pip install .` makes a frozen copy). Fix: `pip uninstall desolder-station`, then `pip install -e ".[dev]"` inside the new folder.
2. Run `python -m desolder_station.diagnose COM4` (or `desolder-station --list-ports`). It lists ports, opens the port and prints what the board answers.
3. `connection.port` defaults to `auto` (detects the single USB serial port; a Linux name like `/dev/ttyUSB0` on Windows is ignored and auto-detected). To choose a port, use the Machine page: pick it in the list or type `COM4` -> **Use port**; **Auto-detect** clears the override. This is saved in `data/local.json`, so unzipping a new release over the old folder can no longer reset it to `/dev/ttyUSB0`.
4. `Access is denied` / "busy": only one program can open a COM port. Close the Arduino IDE / serial monitor and any other copy of this app (Task Manager -> python.exe), re-plug the USB cable, press Connect.
5. "No answer from the board": check the baud rate (115200), that GRBL is flashed, the USB cable and the CH340/FTDI driver. Real boards reset on open and take ~2 s; the app waits up to 12 s.
6. The Machine page shows the last connection error in plain words with a suggested fix.

| Symptom | Cause / fix |
|---|---|
| `Permission denied: /dev/ttyUSB0` | Add the user to `dialout`, log in again |
| "No GRBL banner received" | Wrong port/baud (115200), firmware not flashed, bad cable |
| ALARM:1 hard limit | Move off the switch, Unlock, Home; check endstop wiring/noise, `$21` |
| ALARM:2 exceeds travel | Pad/calibration outside `axes`; check origin and `$130-132` |
| ALARM:3 reset in motion | Position lost (e.g. after E-stop): Unlock and **re-home** |
| ALARM:9 homing fail | Endstop wiring, `$23` direction mask, `$27` pull-off |
| `error:9` G-code locked out | Controller in alarm: Unlock |
| "Machine is not homed" | Press Home (or `homing.require_before_run: false`, not recommended) |
| Camera "not available" | Install `opencv-python-headless`, check `camera.device` / `ls /dev/video*`; the app works without it |
| Pads drift between runs | Loose template, belt tension, lost steps (lower acceleration), skipped homing; re-home and re-calibrate |
| Iron turns off with the fan | Shared `M9`; handled by the driver, or use separate relay lines |
| UI banner "Reconnecting" | Service stopped or network lost; the UI recovers by itself via `/api/state` |

## Known limitations and future work
* Vision-based pad detection (OpenCV fiducials / template matching) to correct template placement automatically.
* Solder/flux feeder for non-pre-tinned work.
* Automatic iron temperature control via a T12 controller with a serial interface (temperature is set by hand and shown in the checklist).
* The drill is manual (Spin / Drill here); it is not part of the planned job steps.
* Raw-YAML and form tabs on the Models page cannot be edited at the same time (save first); machine.yaml is edited as raw YAML.
* The G-code console bypasses the safety guard (disabled while a job runs).
* No TLS; designed for a trusted LAN.

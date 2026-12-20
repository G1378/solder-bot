# Running the station on the Geeetech GT2560 (A10 board) with Marlin

This uses the original A10 board with Marlin firmware instead of an Arduino Uno + GRBL. In
`config/machine.yaml` set `connection.driver: marlin`. Nothing else in the app changes.

## What is different from GRBL
* Marlin has no `$` settings, no feed hold and no live status. The driver works around this (see
  `src/desolder_station/motion/marlin.py`). While a move runs, the position shown is an estimate; the real
  position is read when the move ends.
* **E-stop sends `M112`.** The board halts and the motors switch off. Press **Unlock** (this resets the
  board) and **Home** again. Hold/abort uses `M410` (quick stop). Both need `EMERGENCY_PARSER`, which is
  switched on in the supplied firmware. The app shows a warning if it is off.
* Steps/mm, speeds and limits are changed in the firmware (`Configuration.h`) and reflashed, not in the app.
* Contact dwell is timed by the app, so an abort ends it at once.

## Firmware (already prepared)
Based on Geeetech's own A10 Marlin 1.1.8 (`BOARD_GT2560_V3_0`, which is the pin map Geeetech uses for the A10
board). Changes from stock:

| Setting | Stock | Now | Why |
|---|---|---|---|
| `BAUDRATE` | 250000 | 115200 | matches machine.yaml |
| `TEMP_SENSOR_0`, `TEMP_SENSOR_BED` | 1 | 998 | no thermistors: a fixed fake 25 C, so no MINTEMP halt |
| `PREVENT_COLD_EXTRUSION` | on | off | lets the spare E axis (wire puller) move |
| `Z_MAX_POS` | 260 | 100 | matches `axes.z.max` |
| `EMERGENCY_PARSER` | off | on | E-stop works during a move |
| `DEFAULT_STEPPER_DEACTIVE_TIME` | 120 | 0 | motors stay energised, position is held |

Steps/mm (80.3, 80.8, 400), directions and endstop polarity are the stock A10 values.
The heaters are never switched on by the app. Do not send `M104`/`M140`.

## Output pins (check with a multimeter before connecting anything)
| Output | Command | Pin |
|---|---|---|
| iron relay | `M42 P3 S255` / `M42 P3 S0` | HEATER_1 connector (pin 3) |
| fume fan | `M106 S255` / `M107` | FAN connector (pin 9) |

Marlin blocks `M42` on the hotend and bed heater pins, which is why the relay uses the second heater connector.
Both outputs are `enabled: false` in machine.yaml until you have tested them.

## Bring-up order
1. Flash the firmware (see the chat instructions or build it yourself from `marlin-solderbot/Marlin`).
2. Serial monitor at 115200: send `M115`. You should see `FIRMWARE_NAME:Marlin 1.1.8` and `Cap:EMERGENCY_PARSER:1`.
3. Send `M119`: every endstop should read `open`. Press each switch by hand and send `M119` again: it must read
   `TRIGGERED`. If it is reversed, change `X/Y/Z_MIN_ENDSTOP_INVERTING` and reflash.
4. Motors off the frame or belts slack: `G91` then `G1 X10 F600`, check direction and distance. Then `G90`.
5. Start the app (`driver: marlin`), connect, jog a few mm each way, then Home with a hand on the PSU switch.
6. Test each output with a multimeter, then set `enabled: true`.

## Back to GRBL
Set `driver: grbl`, `homing.command: $H`, the GRBL output codes (`M8`/`M7`/`M9`) and `tension.mode: passive`
in machine.yaml.

## Axes page: known position, 3D cube, travel limits
* **Known position.** The Axes page shows whether the head position is known. It is known only when the
  controller is connected, idle and homed. Home puts the head on the min endstops, which defines zero.
* **3D cube.** Drag the blue point (X/Y on the floor, or switch to Z/height), then press Go. The head lifts to safe Z,
  travels, then lowers. By default the cube never commands the tip below safe Z; "Allow low Z" asks for confirmation.
  The cube is also on the Calibrate page. It is greyed out until the machine is homed.
* **Travel limits.** There are no max endstops, so the far end of each axis is a software limit that you record:
  home, move to the farthest safe point, press Record. The guard then refuses any move or jog past it. Values are
  stored in `data/calibration.json`, shown in the calibration history and can be undone. They can only narrow
  `axes` in machine.yaml, never widen it. Marlin's own limits (`X_BED_SIZE`, `Y_BED_SIZE`, `Z_MAX_POS`) stay as built.
* **Steps/mm check.** Command a known distance, measure the real move, and the page works out the corrected value.

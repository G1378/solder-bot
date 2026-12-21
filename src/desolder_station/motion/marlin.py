"""Marlin 1.1.x / 2.x driver (Geeetech GT2560 / A10 board running Marlin).

Marlin is not GRBL, so this driver differs in the ways that matter for safety:

* ``ok`` means "command accepted into the queue", not "move finished". Completion is detected by
  sending ``M400`` (wait for moves) and then ``M114`` (read the position).
* There are no real-time status reports. While a move runs the position shown in the UI is an
  estimate (feed-rate interpolation); it is replaced by the real ``M114`` value when the move ends.
* There is no feed hold. "Hold" is ``M410`` (quick stop) and E-stop is ``M112`` (halt). Both are
  handled by Marlin's EMERGENCY_PARSER, which MUST be enabled in the firmware so they act even
  while a move is running. The driver warns if the firmware says it is off.
* After ``M112`` the board is dead until reset. ``unlock()`` reopens the serial port, which resets
  an Arduino Mega through DTR, and the machine must be homed again.
* Contact dwell is timed in Python, not with ``G4``, so an abort ends it immediately.
* Marlin has no ``$`` settings; ``read_settings`` returns nothing.

It reuses the serial plumbing (reader thread, reconnect, write lock) from the GRBL driver.
"""
from __future__ import annotations

import asyncio
import logging
import math
import re
import threading
import time
from typing import Optional

from ..config.schema import MachineConfig
from . import gcode
from .base import AlarmError, ControllerDisconnected, MotionAborted, MotionError
from .grbl import GrblController, resolve_port

log = logging.getLogger(__name__)

_POS_RE = re.compile(r"^X:\s*(-?\d+(?:\.\d+)?)\s+Y:\s*(-?\d+(?:\.\d+)?)\s+Z:\s*(-?\d+(?:\.\d+)?)")
FATAL_MARKERS = ("printer halted", "kill() called", "printer stopped", "thermal runaway",
                 "mintemp", "maxtemp", "heating failed")


class MarlinError(MotionError):
    """``Error:`` reply (or unknown command) from Marlin."""

    def __init__(self, text: str, command: str = "") -> None:
        msg = f"Marlin error: {text}" + (f" (command: {command})" if command else "")
        super().__init__(msg, "Check the command and the machine state")


def parse_position(line: str) -> Optional[dict[str, float]]:
    """Parse an M114 reply such as ``X:10.00 Y:20.00 Z:5.00 E:0.00 Count X:800 Y:1600 Z:2000``."""
    m = _POS_RE.match(line.strip())
    if not m:
        return None
    return {"x": float(m.group(1)), "y": float(m.group(2)), "z": float(m.group(3))}


def is_fatal(error_text: str) -> bool:
    """True for ``Error:`` lines after which Marlin stops responding until it is reset."""
    low = error_text.lower()
    return any(k in low for k in FATAL_MARKERS)


class MarlinController(GrblController):
    """Marlin over a serial port, same interface as every other driver."""

    BOOT_DELAY = 2.5  # seconds an Arduino Mega needs after the port opens (DTR reset + bootloader)
    MOVE_TIMEOUT = 120.0

    def __init__(self, machine: MachineConfig) -> None:
        super().__init__(machine)
        self._busy = False                       # a motion command was sent and not yet synchronised
        self._est: Optional[tuple] = None        # (t0, from, to, duration) for the live estimate
        self._hold_seq = 0                       # incremented by hold / e-stop to abort a waiting move
        self._halted = False                     # Marlin killed itself or was e-stopped: needs a reset
        self._initialising = False
        self._fw_warnings: list[str] = []
        self.firmware = ""

    # ------------------------------------------------------------ connection
    async def _open_and_init(self) -> None:
        import serial  # imported lazily so tests run without hardware

        c = self.machine.connection
        loop = asyncio.get_running_loop()
        port = await loop.run_in_executor(None, resolve_port, c.port)
        self.port_in_use = port
        ser = await loop.run_in_executor(None, lambda: serial.Serial(port, c.baud, timeout=0.1, write_timeout=2))
        self._ser = ser
        self._stop_evt = threading.Event()
        self._banner = asyncio.Event()
        self._thread = threading.Thread(target=self._reader, args=(ser, self._stop_evt, loop),
                                        name="marlin-reader", daemon=True)
        self._thread.start()
        self._halted = False
        self._busy = False
        self._est = None
        self._initialising = True
        try:
            # Opening the port resets an Arduino Mega: give the bootloader and Marlin time to start.
            await asyncio.sleep(self.BOOT_DELAY)
            self._apply(connected=True, state="idle", last_error=None)
            info: Optional[list[str]] = None
            for _ in range(5):
                try:
                    info = await self._send("M115", timeout=3.0)
                    break
                except MotionError:
                    await asyncio.sleep(0.5)
            if not info:
                raise MotionError("No answer from Marlin",
                                  "Check the port, the baud rate (BAUDRATE in Configuration.h must match "
                                  "machine.yaml), the 12V supply and that Marlin is flashed")
            text = "\n".join(info)
            m = re.search(r"FIRMWARE_NAME:([^\n]*?)(?:\s+SOURCE_CODE_URL|$)", text, re.M)
            self.firmware = m.group(1).strip() if m else ""
            self._fw_warnings = []
            if "marlin" not in text.lower():
                self._fw_warnings.append("The controller did not identify itself as Marlin. "
                                         "Check which firmware is flashed.")
            if re.search(r"EMERGENCY_PARSER:\s*0", text):
                self._fw_warnings.append(
                    "Marlin was built without EMERGENCY_PARSER, so E-stop and hold only act after the current "
                    "move finishes. Enable EMERGENCY_PARSER in Configuration_adv.h and reflash.")
            for line in gcode.marlin_init_modal():
                await self._send(line, timeout=5)
            await self._refresh_position()
        finally:
            self._initialising = False
        self._apply(settings_warnings=list(self._fw_warnings))
        if self._poll_task is None or self._poll_task.done():
            self._poll_task = asyncio.create_task(self._poll(), name="marlin-poll")
        self._emit("connection", {"connected": True})
        log.info("Connected to %s (%s)", port, self.firmware or "unknown firmware")

    async def _reset_controller(self) -> None:
        """Reset the board by reopening the port (DTR), e.g. after M112. Homing is lost."""
        if self._poll_task and not self._poll_task.done():
            self._poll_task.cancel()
        self._fail_pending(MotionAborted("Controller is being reset"))
        self._cleanup_port()
        self._apply(state="disconnected", connected=False, homed=False)
        await asyncio.sleep(0.5)
        await self.connect()  # same lock as the reconnect loop: only one opener of the port

    # ------------------------------------------------------------ line handling
    def _on_line(self, line: str) -> None:
        self._last_status = time.monotonic()
        low = line.lower()
        if line == "start":
            self._reset_seq += 1
            self._fail_pending(MotionAborted("Controller was reset"))
            if self._state.connected and not self._initialising:
                self._busy, self._est = False, None
                self._apply(homed=False, state="idle", last_error="Controller restarted: home again")
                self._emit("message", {"text": "Marlin restarted (power dip or reset). Home the machine again."})
            return
        if line.startswith("ok"):  # "ok", "ok T:..", "ok N12 ..."
            p = self._pending
            if p is not None and not p.done():
                p.set_result(True)
            return
        if low.startswith("error:"):
            text = line[6:].strip()
            if is_fatal(text):
                self._halt(text)
                return
            if self._pending is not None:
                self._collect.append(line)  # raised by _send() once the following "ok" arrives
            else:
                self._emit("error", {"message": text, "code": None})
            return
        if low.startswith("echo:busy") or low == "wait":
            return  # keep-alive
        if low.startswith("echo:") and "unknown command" not in low:
            self._emit("message", {"text": line})
            return
        if self._pending is not None:
            self._collect.append(line)

    def _halt(self, text: str) -> None:
        """Marlin stopped itself (kill / thermal). Only a reset recovers it."""
        self._halted = True
        self._busy, self._est = False, None
        msg = f"Marlin halted: {text}"
        hint = "Press Unlock (this resets the controller), check the machine, then home."
        self._apply(state="alarm", homed=False, last_error=msg)
        self._emit("alarm", {"code": None, "message": msg, "hint": hint})
        self._fail_pending(AlarmError(msg, hint))

    async def _send(self, line: str, timeout: float = 10.0) -> list[str]:
        lines = await super()._send(line, timeout)
        for out in lines:
            low = out.lower()
            if low.startswith("error:"):
                raise MarlinError(out[6:].strip(), line)
            if "unknown command" in low:
                raise MarlinError("Marlin does not know this command. It may be disabled in the firmware.", line)
        return lines

    # ------------------------------------------------------------ position and completion
    async def _refresh_position(self, timeout: float = 5.0) -> None:
        lines = await self._send("M114", timeout=timeout)
        for out in lines:
            pos = parse_position(out)
            if pos is not None:
                self._apply(mpos=pos, wpos=dict(pos))
                return
        raise MotionError("Marlin did not report a position", "Check the connection and firmware")

    async def _sync(self, timeout: Optional[float] = None) -> None:
        """Wait until every queued move has finished, then read the real position."""
        seq = self._hold_seq
        await self._send("M400", timeout=timeout or self.MOVE_TIMEOUT)
        if seq != self._hold_seq:
            raise MotionAborted("Motion was stopped")
        await self._refresh_position()
        self._busy, self._est = False, None
        if not self._halted and self._state.state not in ("alarm", "disconnected"):
            self._apply(state="idle", feed=0.0)

    def _begin_motion(self, target: dict[str, Optional[float]], feed: float) -> None:
        cur = dict(self._state.mpos)
        to = {k: (cur[k] if target.get(k) is None else float(target[k])) for k in "xyz"}
        dist = math.sqrt(sum((to[k] - cur[k]) ** 2 for k in "xyz"))
        dur = dist / (feed / 60.0) if feed > 0 else 0.0
        self._est = (time.monotonic(), cur, to, dur)
        self._busy = True
        self._apply(state="run", feed=float(feed))

    def _update_estimate(self, now: float) -> None:
        if self._est is None:
            return
        t0, a, b, dur = self._est
        f = 1.0 if dur <= 0 else min(1.0, (now - t0) / dur)
        pos = {k: a[k] + (b[k] - a[k]) * f for k in "xyz"}
        self._apply(mpos=pos, wpos=dict(pos))

    async def _poll(self) -> None:
        tick = max(0.1, self.machine.safety.status_poll_ms / 1000.0)
        last_idle_poll = 0.0
        while self._state.connected and self._ser is not None:
            await asyncio.sleep(tick)
            try:
                if self._halted:
                    continue
                now = time.monotonic()
                self._update_estimate(now)
                if self._cmd_lock.locked():
                    continue
                if self._busy:  # moves sent with wait=False: finish them so state returns to idle
                    await self._sync()
                elif now - last_idle_poll >= 1.0:
                    last_idle_poll = now
                    await self._refresh_position(timeout=3.0)
            except asyncio.CancelledError:
                raise
            except (MotionAborted, AlarmError):
                continue
            except MotionError as exc:
                self._handle_disconnect(f"Controller stopped answering: {exc.message}")
                return

    # ------------------------------------------------------------ interface
    async def _exec_line(self, line: str, wait: bool = True) -> None:
        await self._send(line, timeout=30)
        if wait:
            await self._sync()

    async def read_settings(self) -> dict[int, str]:
        self._apply(settings_warnings=list(self._fw_warnings))
        return {}

    async def write_setting(self, number: int, value: str) -> None:
        raise MotionError("Marlin has no $ settings",
                          "Change steps/mm, speeds and limits in the firmware (Configuration.h) and reflash")

    async def home(self) -> None:
        if not self.machine.homing.enabled:
            raise MotionError("Homing is disabled in machine.yaml", "Set homing.enabled: true")
        if self._halted:
            raise AlarmError("Controller is halted", "Press Unlock to reset it, then home")
        self._apply(state="home")
        try:
            await self._send(gcode.marlin_home(self.machine.homing.command), timeout=180)
            await self._sync(timeout=60)
        except MotionError:
            if not self._halted:
                self._apply(state="idle", homed=False)
            raise
        # Marlin 1.1.x does not report a failed homing move, so check the result ourselves.
        pos, ax = self._state.mpos, self.machine.axes
        bad = [k.upper() for k in "xyz" if abs(pos[k] - getattr(ax, k).min) > 0.5]
        if bad:
            self._apply(homed=False, state="idle")
            raise MotionError(f"Homing ended away from the limit on {', '.join(bad)} (position {pos})",
                              "Check endstop wiring and polarity (X/Y/Z_MIN_ENDSTOP_INVERTING in Configuration.h)")
        self._apply(homed=True, state="idle")
        for line in gcode.marlin_init_modal():
            await self._send(line, timeout=5)

    async def unlock(self) -> None:
        if self._halted or self._state.state in ("alarm", "disconnected"):
            await self._reset_controller()  # clears a halt; homing is lost
        else:
            for line in gcode.marlin_init_modal():
                await self._send(line, timeout=5)
        self._apply(last_error=None)

    async def jog(self, axis: str, distance: float, feed: float) -> None:
        lines = gcode.marlin_jog(axis, distance, feed)
        k = axis.lower()
        self._begin_motion({k: self._state.mpos[k] + distance}, feed)
        try:
            await self._send(lines[0], timeout=5)
            await self._send(lines[1], timeout=10)
        finally:
            try:
                await self._send(lines[2], timeout=5)  # always return to absolute mode
            except MotionError:
                pass

    async def move_abs(self, x: Optional[float] = None, y: Optional[float] = None, z: Optional[float] = None,
                       feed: float = 1000.0, wait: bool = True) -> None:
        line = gcode.marlin_move_abs(x, y, z, feed)
        self._begin_motion({"x": x, "y": y, "z": z}, feed)
        await self._send(line, timeout=30)  # ok = accepted into the planner
        if wait:
            await self._sync()

    async def dwell(self, seconds: float) -> None:
        await self._sync()  # let motion finish, then time the dwell here so an abort ends it at once
        await asyncio.sleep(max(0.0, seconds) / max(self.speed, 1e-6))

    async def feed_hold(self) -> None:
        """Quick-stop (M410). Marlin cannot resume a stopped move."""
        self._hold_seq += 1
        self._write(b"M410\n")
        self._apply(state="hold")

    async def resume(self) -> None:
        if self._state.state == "hold":
            self._apply(state="idle")

    async def jog_cancel(self) -> None:
        self._hold_seq += 1
        self._write(b"M410\n")

    async def soft_reset(self) -> None:
        """Stop motion and re-read the position. Does NOT reset the board (that would lose homing)."""
        self._reset_seq += 1
        if self._halted:
            await self._reset_controller()
            return
        self._hold_seq += 1
        self._write(b"M410\n")
        self._fail_pending(MotionAborted("Controller was stopped"))
        await asyncio.sleep(0.15)
        try:
            await self._sync(timeout=10)
        except MotionAborted:
            pass
        except MotionError as exc:
            self._apply(state="alarm", homed=False, last_error=f"Could not recover after stop: {exc.message}")
            return
        self._apply(state="idle", feed=0.0)

    async def estop(self) -> None:
        """M112: Marlin halts and disables the motors. Only unlock() (a reset) brings it back."""
        self._hold_seq += 1
        self._halted = True
        self._busy, self._est = False, None
        try:
            self._write(b"M112\n")
        except ControllerDisconnected:
            pass
        self._fail_pending(MotionAborted("E-stop"))
        self._apply(state="alarm", homed=False, last_error="E-STOP: controller halted (M112)")

    async def send_raw(self, line: str) -> list[str]:
        line = line.strip()
        if not line:
            return []
        if line == "?":
            await self._refresh_position()
            m = self._state.mpos
            return [f"X:{m['x']:.2f} Y:{m['y']:.2f} Z:{m['z']:.2f}"]
        if line == "!":
            await self.feed_hold()
            return ["(quick stop sent)"]
        if line == "~":
            await self.resume()
            return ["(resumed)"]
        if line == "\\x18":
            await self.soft_reset()
            return ["(stopped)"]
        lines = await self._send(line, timeout=30)
        return lines + ["ok"]

    # ------------------------------------------------------------ drill (not available on Marlin yet)
    def drill_lines(self, speed_pct: float, duration_s: float) -> list[str]:
        raise MotionError("The drill is not supported with the Marlin driver yet",
                          "The drill commands are GRBL/FluidNC only (M3/M5 and $J)")

    async def drill_stop(self) -> None:
        # Nothing can have been started. Never send M410 here: it would stop a running job.
        self.drill_force_off()

    # ------------------------------------------------------------ tension helper
    def tension_lines(self, engage: bool) -> list[str]:
        t = self.machine.tension
        if t.mode == "spindle_pwm":
            raise MotionError("tension.mode spindle_pwm is not available with Marlin",
                              "Use passive, or axis with letter E (the spare E0 driver)")
        if t.mode == "axis":
            return [gcode.marlin_axis_move(t.axis.letter, t.axis.pull_mm if engage else t.axis.release_mm,
                                           t.axis.feed)]
        return []

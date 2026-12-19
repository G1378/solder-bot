"""Simulated GRBL-like controller for development, tests and Demo mode."""
from __future__ import annotations

import asyncio
import math
import re
from typing import Optional

from ..config.schema import MachineConfig
from . import gcode
from .base import (AlarmError, ControllerDisconnected, MotionAborted, MotionController, MotionError)
from .grbl import GrblError, alarm_text, ALARM_HINTS

DT = 0.02


class SimulatorController(MotionController):
    """Behaves like a GRBL device: feed-rate based timing, soft limits, alarms, outputs."""

    def __init__(self, machine: MachineConfig, speed: float = 1.0, soft_limits: bool = True) -> None:
        super().__init__(machine)
        self.speed = max(0.01, float(speed))
        self.soft_limits = soft_limits
        self._pos = {"x": 0.0, "y": 0.0, "z": 0.0}
        self._running = asyncio.Event()
        self._running.set()
        self._motion_lock = asyncio.Lock()
        self._gen = 0
        self._reconnect_task: Optional[asyncio.Task] = None
        self.log: list[str] = []  # every command line "sent", for assertions
        self.settings = {13: "0", 20: "1", 22: "1" if machine.homing.enabled else "0", 100: "80.000", 101: "80.000", 102: "400.000"}

    # ------------------------------------------------------------ helpers
    def _push(self, state: Optional[str] = None, feed: Optional[float] = None) -> None:
        kw: dict = {"mpos": dict(self._pos), "wpos": dict(self._pos)}
        if state:
            kw["state"] = state
        if feed is not None:
            kw["feed"] = feed
        self._apply(**kw)

    def _need_connected(self) -> None:
        if not self._state.connected:
            raise ControllerDisconnected("Simulator is disconnected", "Connect first")

    def _raise_alarm(self, code: int, lose_home: bool = False) -> None:
        msg = alarm_text(code)
        self._apply(state="alarm", last_error=f"ALARM:{code} {msg}", **({"homed": False} if lose_home else {}))
        self._emit("alarm", {"code": code, "message": msg, "hint": ALARM_HINTS.get(code, "Press Unlock")})
        raise AlarmError(f"ALARM:{code} {msg}", ALARM_HINTS.get(code, ""), code)

    def inject_alarm(self, code: int = 1) -> None:
        """Test hook: raise an alarm now (aborts any motion in progress)."""
        self._gen += 1
        self._running.set()
        msg = alarm_text(code)
        self._apply(state="alarm", homed=False, last_error=f"ALARM:{code} {msg}")
        self._emit("alarm", {"code": code, "message": msg, "hint": ALARM_HINTS.get(code, "Press Unlock")})

    def simulate_disconnect(self) -> None:
        """Test hook: drop the connection (auto-reconnects if connection.reconnect)."""
        self._gen += 1
        self._running.set()
        self._apply(state="disconnected", connected=False, homed=False, last_error="Simulated disconnect")
        self._emit("connection", {"connected": False, "reason": "Simulated disconnect"})
        if self.machine.connection.reconnect:
            self._reconnect_task = asyncio.create_task(self._reconnect())

    async def _reconnect(self) -> None:
        await asyncio.sleep(1.0)
        if not self._state.connected:
            await self.connect()

    # ------------------------------------------------------------ interface
    async def connect(self) -> None:
        if self._state.connected:
            return
        self._apply(connected=True, state="alarm" if self.machine.homing.enabled else "idle", last_error=None,
                    settings_warnings=[])
        self._push()
        self._emit("connection", {"connected": True})

    async def disconnect(self) -> None:
        self._gen += 1
        self._running.set()
        self._apply(state="disconnected", connected=False, homed=False)
        self._emit("connection", {"connected": False, "reason": "disconnected by user"})

    async def _travel(self, tx: float, ty: float, tz: float, feed: float, state: str = "run") -> None:
        gen = self._gen
        async with self._motion_lock:
            if gen != self._gen:
                raise MotionAborted("Motion cancelled by reset")
            self._need_connected()
            if self._state.state == "alarm":
                raise GrblError(9)
            self._apply(state=state, feed=feed)
            try:
                while True:
                    if gen != self._gen:
                        raise MotionAborted("Motion cancelled by reset")
                    if not self._running.is_set():
                        self._push("hold")
                        await self._running.wait()
                        if gen != self._gen:
                            raise MotionAborted("Motion cancelled by reset")
                        self._push(state)
                    dx, dy, dz = tx - self._pos["x"], ty - self._pos["y"], tz - self._pos["z"]
                    dist = math.sqrt(dx * dx + dy * dy + dz * dz)
                    if dist < 1e-9:
                        break
                    step = max(feed, 1.0) / 60.0 * DT * self.speed
                    if step >= dist:
                        self._pos.update(x=tx, y=ty, z=tz)
                        self._push()
                        await asyncio.sleep(DT)
                        break
                    f = step / dist
                    self._pos["x"] += dx * f
                    self._pos["y"] += dy * f
                    self._pos["z"] += dz * f
                    self._push()
                    await asyncio.sleep(DT)
            finally:
                # Like real GRBL, a feed hold persists (state stays 'hold') until resume or soft reset.
                if self._state.state in ("run", "jog", "hold", "home") and self._running.is_set():
                    self._push("idle", 0.0)

    def _limits_ok(self, x: float, y: float, z: float) -> bool:
        a = self.machine.axes
        return (a.x.min - 1e-6 <= x <= a.x.max + 1e-6 and a.y.min - 1e-6 <= y <= a.y.max + 1e-6
                and a.z.min - 1e-6 <= z <= a.z.max + 1e-6)

    async def move_abs(self, x: Optional[float] = None, y: Optional[float] = None, z: Optional[float] = None,
                       feed: float = 1000.0, wait: bool = True) -> None:
        self._need_connected()
        self.log.append(gcode.move_abs(x, y, z, feed))
        tx = self._pos["x"] if x is None else x
        ty = self._pos["y"] if y is None else y
        tz = self._pos["z"] if z is None else z
        if self._state.state == "alarm":
            raise GrblError(9)
        if self.soft_limits and not self._limits_ok(tx, ty, tz):
            self._raise_alarm(2)
        await self._travel(tx, ty, tz, feed)

    async def jog(self, axis: str, distance: float, feed: float) -> None:
        self._need_connected()
        self.log.append(gcode.jog(axis, distance, feed))
        if self._state.state == "alarm":
            raise GrblError(9)
        t = dict(self._pos)
        t[axis.lower()] += distance
        if not self._limits_ok(t["x"], t["y"], t["z"]):
            raise GrblError(15)
        await self._travel(t["x"], t["y"], t["z"], feed, state="jog")

    async def jog_cancel(self) -> None:
        self._gen += 1
        self._running.set()

    async def dwell(self, seconds: float) -> None:
        self._need_connected()
        self.log.append(gcode.dwell(seconds))
        gen = self._gen
        end = asyncio.get_running_loop().time() + seconds / self.speed
        while asyncio.get_running_loop().time() < end:
            if gen != self._gen:
                raise MotionAborted("Dwell cancelled by reset")
            await asyncio.sleep(min(DT, max(0.0, end - asyncio.get_running_loop().time())))

    async def home(self) -> None:
        self._need_connected()
        if not self.machine.homing.enabled:
            raise MotionError("Homing is disabled in machine.yaml", "Set homing.enabled: true")
        self.log.append(gcode.home(self.machine.homing.command))
        gen = self._gen
        self._apply(state="home")
        await asyncio.sleep(0.4 / self.speed)
        if gen != self._gen:
            raise MotionAborted("Homing cancelled")
        a = self.machine.axes
        self._pos.update(x=a.x.min, y=a.y.min, z=a.z.max)
        self._apply(homed=True, last_error=None)
        self._push("idle", 0.0)

    async def unlock(self) -> None:
        self._need_connected()
        self.log.append(gcode.unlock())
        if self._state.state == "alarm":
            self._apply(state="idle", last_error=None)

    async def feed_hold(self) -> None:
        if self._state.state in ("run", "jog"):
            self._running.clear()
            self._apply(state="hold")

    async def resume(self) -> None:
        self._running.set()
        if self._state.state == "hold":
            self._apply(state="run")

    async def soft_reset(self) -> None:
        was = self._state.state
        self._gen += 1
        self._running.set()
        if not self._state.connected:
            return
        if was in ("run", "jog", "home"):
            self._apply(state="alarm", homed=False, last_error=f"ALARM:3 {alarm_text(3)}")
            self._emit("alarm", {"code": 3, "message": alarm_text(3), "hint": ALARM_HINTS[3]})
        elif was != "alarm":
            self._push("idle", 0.0)
            return
        self._push()

    async def _exec_line(self, line: str, wait: bool = True) -> None:
        self._need_connected()
        self.log.append(line)
        if self._state.state == "alarm":
            raise GrblError(9)
        await asyncio.sleep(0)

    async def read_settings(self) -> dict[int, str]:
        return dict(self.settings)

    async def write_setting(self, number: int, value: str) -> None:
        self.settings[int(number)] = value

    async def send_raw(self, line: str) -> list[str]:
        """Interpret a small subset of G-code like a real controller would."""
        self._need_connected()
        s = line.strip()
        u = s.upper()
        if not s:
            return []
        if u == "?":
            p = self._pos
            return [f"<{self._state.state.capitalize()}|MPos:{p['x']:.3f},{p['y']:.3f},{p['z']:.3f}|FS:{self._state.feed:.0f},0>"]
        if u == "$$":
            return [f"${k}={v}" for k, v in sorted(self.settings.items())] + ["ok"]
        if u == "$H":
            await self.home()
        elif u == "$X":
            await self.unlock()
        elif u.startswith("$J="):
            m = re.search(r"([XYZ])(-?\d+\.?\d*)", u)
            f = re.search(r"F(\d+\.?\d*)", u)
            if not m:
                raise GrblError(2)
            await self.jog(m.group(1), float(m.group(2)), float(f.group(1)) if f else 500.0)
        elif u.startswith("G4"):
            m = re.search(r"P(\d+\.?\d*)", u)
            await self.dwell(float(m.group(1)) if m else 0.0)
        elif u.startswith(("G53 G1", "G53 G0", "G1", "G0")):
            vals = {a.lower(): float(v) for a, v in re.findall(r"([XYZ])(-?\d+\.?\d*)", u)}
            f = re.search(r"F(\d+\.?\d*)", u)
            await self.move_abs(vals.get("x"), vals.get("y"), vals.get("z"), float(f.group(1)) if f else 3000.0)
        elif u in ("M8", "M7", "M9", "M5") or u.startswith("M3"):
            await self._exec_line(s)
        else:
            self.log.append(s)
        return ["ok"]

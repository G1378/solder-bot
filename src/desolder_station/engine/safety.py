"""Motion safety rules, interlocks and the iron idle watchdog."""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Callable, Optional

from ..config.schema import AxesConfig, MachineConfig
from ..motion.base import MachineState

EPS = 1e-6


class SafetyError(Exception):
    """A move or action violates a safety rule."""

    def __init__(self, message: str, hint: str = "") -> None:
        super().__init__(message)
        self.message = message
        self.hint = hint


@dataclass
class MoveContext:
    """Extra information that relaxes / tightens the rules for one move."""
    contact_z: Optional[float] = None                       # floor = contact_z - max press
    exempt_xy: Optional[tuple[float, float, float]] = None  # (x, y, radius): XY moves allowed below safe_z


class SafetyGuard:
    """Validates every target before it reaches the controller."""

    def __init__(self, machine: MachineConfig, axes_fn: Optional[Callable[[], AxesConfig]] = None) -> None:
        self.machine = machine
        self._axes_fn = axes_fn

    @property
    def axes(self) -> AxesConfig:
        """Axis limits in force: machine.yaml, narrowed by any calibrated travel limits."""
        return self._axes_fn() if self._axes_fn else self.machine.axes

    def update(self, machine: MachineConfig) -> None:
        self.machine = machine

    def check_move(self, start: tuple[float, float, float], target: dict, ctx: Optional[MoveContext] = None) -> None:
        """Raise SafetyError unless moving from `start` to `target` ({x,y,z} optional keys) is allowed."""
        ctx = ctx or MoveContext()
        ax, m, s = self.axes, self.machine.motion, self.machine.safety
        tx = start[0] if target.get("x") is None else target["x"]
        ty = start[1] if target.get("y") is None else target["y"]
        tz = start[2] if target.get("z") is None else target["z"]
        for name, v, lim in (("X", tx, ax.x), ("Y", ty, ax.y), ("Z", tz, ax.z)):
            if not (lim.min - EPS <= v <= lim.max + EPS):
                raise SafetyError(f"{name}={v:.3f} is outside the axis limits [{lim.min}, {lim.max}]",
                                  "Check pad coordinates and calibration origin")
        if ctx.contact_z is not None and tz < ctx.contact_z - s.max_z_press_below_contact_mm - EPS:
            raise SafetyError(
                f"Z={tz:.3f} is below contact Z {ctx.contact_z:.3f} minus the max press {s.max_z_press_below_contact_mm} mm",
                "Re-teach the contact height or reduce contact_press_mm")
        if math.hypot(tx - start[0], ty - start[1]) > EPS:
            ok = start[2] >= m.safe_z - EPS and tz >= m.safe_z - EPS
            if not ok and ctx.exempt_xy is not None:
                ex, ey, r = ctx.exempt_xy
                ok = math.hypot(start[0] - ex, start[1] - ey) <= r + EPS and math.hypot(tx - ex, ty - ey) <= r + EPS
            if not ok:
                raise SafetyError(
                    f"XY travel below safe Z ({m.safe_z}) is not allowed (z {start[2]:.2f} -> {tz:.2f})",
                    "Raise Z to safe height first")

    def clamp_dwell(self, seconds: float) -> float:
        return max(0.0, min(seconds, self.machine.safety.max_contact_dwell_s))

    def check_jog(self, axis: str, distance: float, step: float, start: tuple[float, float, float]) -> float:
        """Clamp a jog to the selected step and machine limits; returns the signed distance to jog."""
        axis = axis.lower()
        if axis not in ("x", "y", "z"):
            raise SafetyError(f"Unknown axis '{axis}'")
        steps = self.machine.motion.jog_steps_mm
        if not any(abs(step - s) < 1e-9 for s in steps):
            raise SafetyError(f"Jog step {step} is not one of {steps}")
        d = math.copysign(min(abs(distance), step), distance)
        lim = getattr(self.axes, axis)
        cur = start["xyz".index(axis)]
        if not (lim.min - EPS <= cur + d <= lim.max + EPS):
            raise SafetyError(f"Jog would leave the {axis.upper()} axis range [{lim.min}, {lim.max}]")
        if axis in "xy" and start[2] < self.machine.motion.safe_z - EPS and abs(d) > self.machine.safety.low_z_jog_max_mm + EPS:
            raise SafetyError(
                f"XY jog larger than {self.machine.safety.low_z_jog_max_mm} mm is not allowed below safe Z",
                "Use a smaller step or raise Z")
        return d

    def preflight_problems(self, state: MachineState, jog_locked: bool) -> list[str]:
        """Interlock conditions that forbid starting a job on the real controller."""
        p: list[str] = []
        if not state.connected:
            p.append("Controller is not connected")
            return p
        if jog_locked:
            p.append("E-stop is active: press Unlock first")
        if state.state == "alarm":
            p.append(f"Controller is in ALARM: {state.last_error or 'press Unlock'}")
        elif state.state != "idle":
            p.append(f"Machine is not idle (state: {state.state})")
        if self.machine.homing.enabled and self.machine.homing.require_before_run and not state.homed:
            p.append("Machine is not homed")
        return p


class IronIdleWatchdog:
    """Tracks how long the iron output has been on while the machine did nothing."""

    def __init__(self, machine: MachineConfig) -> None:
        self.machine = machine
        self.last_activity = 0.0
        self.warned = False

    def activity(self, now: float) -> None:
        self.last_activity = now
        self.warned = False

    def tick(self, now: float, iron_on: bool) -> Optional[str]:
        """Return 'off' (switch iron off), 'warn' (first time past the warn limit), 'warning' (still warned), or None."""
        if not iron_on:
            self.last_activity = now
            self.warned = False
            return None
        idle = now - self.last_activity
        if idle >= self.machine.safety.iron_idle_off_s:
            return "off"
        if idle >= self.machine.safety.iron_idle_warn_s:
            if not self.warned:
                self.warned = True
                return "warn"
            return "warning"
        return None

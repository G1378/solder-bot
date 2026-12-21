"""Abstract motion controller interface, state model and exceptions."""
from __future__ import annotations

import abc
import asyncio
import copy
from dataclasses import asdict, dataclass, field
from typing import Any, AsyncIterator, Optional

from ..config.schema import MachineConfig
from . import gcode

STATES = ("idle", "run", "hold", "jog", "alarm", "door", "check", "home", "sleep", "disconnected")


class MotionError(Exception):
    """Controller or motion failure. `hint` is a suggested fix shown in the UI."""

    def __init__(self, message: str, hint: str = "", code: Optional[int] = None) -> None:
        super().__init__(message)
        self.message = message
        self.hint = hint
        self.code = code


class AlarmError(MotionError):
    """The controller entered an ALARM state."""


class MotionAborted(MotionError):
    """The motion was cancelled by a reset / hold flush."""


class StallError(MotionError):
    """No controller response or no position change within the stall timeout."""


class MotionTimeout(MotionError):
    """A command did not complete in time."""


class ControllerDisconnected(MotionError):
    """The serial link was lost."""


@dataclass
class MachineState:
    """Snapshot of the controller."""

    state: str = "disconnected"
    connected: bool = False
    mpos: dict[str, float] = field(default_factory=lambda: {"x": 0.0, "y": 0.0, "z": 0.0})
    wpos: dict[str, float] = field(default_factory=lambda: {"x": 0.0, "y": 0.0, "z": 0.0})
    feed: float = 0.0
    spindle: float = 0.0
    buffer: dict[str, Optional[int]] = field(default_factory=lambda: {"planner": None, "rx": None})
    last_error: Optional[str] = None
    homed: bool = False
    outputs: dict[str, bool] = field(default_factory=dict)
    tension_engaged: bool = False
    drill_on: bool = False
    drill_speed: float = 0.0
    settings_warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class MotionController(abc.ABC):
    """Interface every driver implements. All coordinates are machine mm."""

    def __init__(self, machine: MachineConfig) -> None:
        self.machine = machine
        self._state = MachineState()
        self._subs: set[asyncio.Queue] = set()
        self.speed = 1.0  # software timers (dwell) are divided by this; 1.0 on real hardware

    # ------------------------------------------------------------ config & events
    def update_config(self, machine: MachineConfig) -> None:
        """Apply a new machine config (outputs, tension, limits) without reconnecting."""
        self.machine = machine

    def status(self) -> MachineState:
        """A copy of the current state."""
        return copy.deepcopy(self._state)

    async def events(self) -> AsyncIterator[dict]:
        """Async stream of {type, data} events: state, position, alarm, message, error, connection."""
        q: asyncio.Queue = asyncio.Queue(maxsize=2000)
        self._subs.add(q)
        try:
            while True:
                yield await q.get()
        finally:
            self._subs.discard(q)

    def _emit(self, type_: str, data: Optional[dict] = None) -> None:
        ev = {"type": type_, "data": data or {}}
        for q in list(self._subs):
            try:
                q.put_nowait(ev)
            except asyncio.QueueFull:  # slow consumer: drop
                pass

    def _apply(self, **kw: Any) -> None:
        """Update state fields and emit state / position events when something changed."""
        s = self._state
        before = (s.state, s.connected, s.homed, dict(s.outputs), s.last_error, tuple(s.settings_warnings), s.tension_engaged, s.drill_on)
        pos_before = (dict(s.mpos), s.feed)
        for k, v in kw.items():
            setattr(s, k, v)
        after = (s.state, s.connected, s.homed, dict(s.outputs), s.last_error, tuple(s.settings_warnings), s.tension_engaged, s.drill_on)
        if before != after:
            self._emit("state", s.to_dict())
        elif (dict(s.mpos), s.feed) != pos_before:
            self._emit("position", {"mpos": s.mpos, "wpos": s.wpos, "feed": s.feed})
        if before != after and (dict(s.mpos), s.feed) != pos_before:
            self._emit("position", {"mpos": s.mpos, "wpos": s.wpos, "feed": s.feed})

    # ------------------------------------------------------------ abstract API
    @abc.abstractmethod
    async def connect(self) -> None: ...

    @abc.abstractmethod
    async def disconnect(self) -> None: ...

    @abc.abstractmethod
    async def home(self) -> None: ...

    @abc.abstractmethod
    async def jog(self, axis: str, distance: float, feed: float) -> None: ...

    @abc.abstractmethod
    async def move_abs(self, x: Optional[float] = None, y: Optional[float] = None, z: Optional[float] = None,
                       feed: float = 1000.0, wait: bool = True) -> None: ...

    @abc.abstractmethod
    async def dwell(self, seconds: float) -> None: ...

    @abc.abstractmethod
    async def feed_hold(self) -> None: ...

    @abc.abstractmethod
    async def resume(self) -> None: ...

    @abc.abstractmethod
    async def soft_reset(self) -> None: ...

    @abc.abstractmethod
    async def unlock(self) -> None: ...

    @abc.abstractmethod
    async def jog_cancel(self) -> None: ...

    @abc.abstractmethod
    async def send_raw(self, line: str) -> list[str]: ...

    @abc.abstractmethod
    async def _exec_line(self, line: str, wait: bool = True) -> None:
        """Send one command line (used by outputs and tension helpers)."""

    async def read_settings(self) -> dict[int, str]:
        return {}

    async def write_setting(self, number: int, value: str) -> None:
        raise MotionError("This driver has no settings")

    async def estop(self) -> None:
        """Feed hold immediately followed by soft reset (real-time, no queueing)."""
        await self.feed_hold()
        await self.soft_reset()

    # ------------------------------------------------------------ shared helpers
    def output_lines(self, name: str, on: bool) -> list[str]:
        """G-code lines to switch a named output (re-asserting siblings after a shared M9)."""
        out = self.machine.outputs.get(name)
        if out is None:
            raise MotionError(f"Unknown output '{name}'", "Check the outputs section of machine.yaml")
        if not out.enabled:
            raise MotionError(f"Output '{name}' is disabled in machine.yaml", f"Set outputs.{name}.enabled: true")
        code = out.on if on else out.off
        lines = [gcode.output(code)]
        if not on and code.strip().upper() == "M9":
            for other, o in self.machine.outputs.items():
                if other != name and o.enabled and self._state.outputs.get(other) and o.on.strip().upper() in ("M7", "M8"):
                    lines.append(gcode.output(o.on))
        return lines

    async def set_output(self, name: str, on: bool) -> None:
        """Switch a named output (e.g. iron_power, fume_fan)."""
        for line in self.output_lines(name, on):
            await self._exec_line(line, wait=False)
        outs = dict(self._state.outputs)
        outs[name] = bool(on)
        self._apply(outputs=outs)

    # ------------------------------------------------------------ drill (filament pusher motor)
    def drill_lines(self, speed_pct: float, duration_s: float) -> list[str]:
        """G-code that starts the drill at `speed_pct` (1..100) for at most `duration_s`."""
        d = self.machine.drill
        if not d.enabled:
            raise MotionError("Drill is disabled in machine.yaml", "Set drill.enabled: true and choose the drill mode")
        pct = max(1.0, min(100.0, float(speed_pct)))
        if d.mode == "spindle_pwm":
            s = round(d.spindle_pwm.min_s + (d.spindle_pwm.max_s - d.spindle_pwm.min_s) * pct / 100.0)
            return [gcode.spindle_cmd(d.spindle_pwm.on_code, s)]
        feed = d.axis.max_feed * pct / 100.0
        dist = feed / 60.0 * duration_s * (-1 if d.axis.reverse else 1)
        return [gcode.axis_jog(d.axis.letter, dist, feed)]

    async def drill_start(self, speed_pct: float, duration_s: float) -> float:
        """Start spinning. Returns the (clamped) duration. Axis mode stops by itself after that time."""
        d = self.machine.drill
        duration = max(0.1, min(float(duration_s), d.max_run_s))
        for line in self.drill_lines(speed_pct, duration):
            await self._exec_line(line, wait=False)
        self._apply(drill_on=True, drill_speed=max(1.0, min(100.0, float(speed_pct))))
        return duration

    async def drill_stop(self) -> None:
        """Stop spinning (always safe to call; never raises)."""
        d = self.machine.drill
        if not d.enabled:
            return
        try:
            if self._state.connected:
                if d.mode == "spindle_pwm":
                    await self._exec_line(d.spindle_pwm.off_code, wait=False)
                else:
                    await self.jog_cancel()
        except MotionError:
            pass  # in an alarm GRBL has already stopped the spindle
        self._apply(drill_on=False, drill_speed=0.0)

    def drill_force_off(self) -> None:
        """Mark the drill as stopped without talking to the controller (after a reset / E-stop)."""
        self._apply(drill_on=False, drill_speed=0.0)

    def tension_lines(self, engage: bool) -> list[str]:
        t = self.machine.tension
        if t.mode == "spindle_pwm":
            return [gcode.spindle(t.spindle_pwm.pull_s if engage else t.spindle_pwm.release_s)]
        if t.mode == "axis":
            return [gcode.axis_move(t.axis.letter, t.axis.pull_mm if engage else t.axis.release_mm, t.axis.feed)]
        return []

    async def tension(self, engage: bool) -> None:
        """Engage / release the wire tension actuator (no-op in passive mode)."""
        for line in self.tension_lines(engage):
            await self._exec_line(line, wait=self.machine.tension.mode == "axis")
        self._apply(tension_engaged=bool(engage))

"""Station: the service container tying config, motion, engine, storage, camera and websockets together."""
from __future__ import annotations

import asyncio
import logging
import time
import json
import os
from collections import deque
from pathlib import Path
from typing import Any, Optional

from . import __version__
from .api.ws import Hub
from .camera.stream import CameraService
from .config.loader import ConfigError, ConfigStore
from .config.schema import MachineConfig, XY
from .engine import calibration as calmod
from .engine.cycle import JobRunner
from .engine.planner import Plan, plan as build_plan
from .engine.safety import IronIdleWatchdog, MoveContext, SafetyError, SafetyGuard
from .motion.base import MotionController, MotionError
from .motion.grbl import GrblController
from .motion.marlin import MarlinController
from .motion.simulator import SimulatorController
from .settings import Settings
from .storage.db import Database

log = logging.getLogger(__name__)


class StationError(Exception):
    """An error with an HTTP status and a suggested fix, reported to the UI as a toast."""

    def __init__(self, message: str, status: int = 400, hint: str = "") -> None:
        super().__init__(message)
        self.message, self.status, self.hint = message, status, hint


class Station:
    """Owns every service object; there is no other global mutable state."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.store = ConfigStore(settings.config_dir)  # type: ignore[arg-type]
        self.local_path = settings.data_dir / "local.json"  # type: ignore[operator]
        self.local: dict = self._load_local()
        self.file_port: str = self.store.machine.connection.port
        self._override_obj: Any = None
        self.apply_local()
        self.db = Database(settings.db_path)
        self.cal = calmod.CalibrationStore(settings.calibration_path)
        self.hub = Hub()
        self.guard = SafetyGuard(self.store.machine)
        self.iron_watch = IronIdleWatchdog(self.store.machine)
        self.camera = CameraService(self.store.machine.camera)
        self.demo = settings.simulate or self.store.machine.connection.driver == "simulator"
        self.controller: MotionController = self._make_controller()
        self._stack: list[MotionController] = []
        self.runner = JobRunner(self)
        self.jog_locked = False
        self.active_model: Optional[str] = next(iter(self.store.models), None)
        self.warnings: dict[str, str] = {}
        self.recent_logs: deque[dict] = deque(maxlen=200)
        self._tasks: list[asyncio.Task] = []
        self._pump_task: Optional[asyncio.Task] = None
        self._last_pos = 0.0
        self._wizard_a: Optional[tuple[float, float]] = None
        self._stopping = False
        self._drill_timer: Optional[asyncio.Task] = None
        self._drilling = False

    # ------------------------------------------------------------------ local settings (survive re-extracting the zip)
    def _load_local(self) -> dict:
        try:
            return json.loads(self.local_path.read_text(encoding="utf-8"))
        except Exception:
            return {}

    def apply_local(self) -> None:
        """Overlay data/local.json (port, drill) on the loaded machine config."""
        m = self.store.machine
        if m is not self._override_obj:
            self.file_port = m.connection.port
            self._override_obj = m
        if self.local.get("port"):
            m.connection.port = self.local["port"]
        if "drill_enabled" in self.local:
            m.drill.enabled = bool(self.local["drill_enabled"])
        if self.local.get("drill_mode") in ("spindle_pwm", "axis"):
            m.drill.mode = self.local["drill_mode"]

    async def set_local(self, port: Optional[str] = None, drill_enabled: Optional[bool] = None,
                        drill_mode: Optional[str] = None) -> dict:
        """Persist per-machine overrides in data/local.json (never overwritten by new releases)."""
        self._require_no_job()
        old_port = self.machine.connection.port
        if port is not None:
            if port.strip():
                self.local["port"] = port.strip()
            else:  # empty = clear the override and fall back to machine.yaml (default: auto-detect)
                self.local.pop("port", None)
                self.machine.connection.port = self.file_port
        if drill_enabled is not None:
            self.local["drill_enabled"] = drill_enabled
        if drill_mode is not None:
            self.local["drill_mode"] = drill_mode
        tmp = self.local_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.local, indent=2), encoding="utf-8")
        os.replace(tmp, self.local_path)
        self.apply_local()
        self.log("info", "config", f"Local settings saved: {self.local}")
        await self.apply_machine_config(reconnect=self.machine.connection.port != old_port)
        self.emit("snapshot", self.snapshot())
        return self.local

    # ------------------------------------------------------------------ basics
    @property
    def machine(self) -> MachineConfig:
        return self.store.machine

    def emit(self, type_: str, data: Any = None) -> None:
        self.hub.broadcast(type_, data)

    def log(self, level: str, source: str, message: str, run_id: Optional[int] = None) -> None:
        """Log to python logging, SQLite and the websocket."""
        getattr(log, {"warning": "warning", "error": "error"}.get(level, "info"))("[%s] %s", source, message)
        ev = self.db.log_event(level, source, message, run_id)
        self.recent_logs.append(ev)
        self.emit("log", ev)

    def iron_activity(self) -> None:
        self.iron_watch.activity(time.monotonic())

    def _make_controller(self) -> MotionController:
        if self.demo or self.machine.connection.driver == "simulator":
            return SimulatorController(self.machine, speed=self.settings.sim_speed)
        if self.machine.connection.driver == "marlin":
            return MarlinController(self.machine)
        return GrblController(self.machine)

    # ------------------------------------------------------------------ lifecycle
    async def start(self) -> None:
        self.camera.start()
        self._attach(self.controller)
        self._tasks = [
            asyncio.create_task(self.store.watch(self._on_config_changed), name="config-watch"),
            asyncio.create_task(self._idle_watchdog(), name="iron-watchdog"),
        ]
        await self.connect(quiet=True)

    async def stop(self) -> None:
        """Graceful shutdown: abort job, lift Z, outputs off, disconnect."""
        self._stopping = True
        try:
            if self.runner.active:
                await self.runner.abort("Server shutting down")
                await asyncio.wait_for(self.runner.wait(), 15)
        except Exception as exc:
            log.warning("Shutdown abort problem: %s", exc)
        c = self.controller
        try:
            await c.drill_stop()
            if c.status().connected:
                s = c.status()
                if s.state == "idle" and s.mpos["z"] < self.machine.motion.safe_z - 0.01:
                    await c.move_abs(z=self.machine.motion.safe_z, feed=self.machine.motion.z_up_feed)
                for n, o in self.machine.outputs.items():
                    if o.enabled and s.outputs.get(n):
                        await c.set_output(n, False)
                self.log("info", "system", "Shutdown: lifted Z and switched outputs off")
        except Exception as exc:
            self.log("error", "system", f"Shutdown cleanup failed: {exc}")
        for t in self._tasks:
            t.cancel()
        if self._pump_task:
            self._pump_task.cancel()
        try:
            await c.disconnect()
        except Exception:
            pass
        self.camera.stop()
        self.db.close()

    # ------------------------------------------------------------------ controller event pump
    def _attach(self, ctrl: MotionController) -> None:
        if self._pump_task:
            self._pump_task.cancel()
        self._pump_task = asyncio.create_task(self._pump(ctrl), name="controller-events")

    async def _pump(self, ctrl: MotionController) -> None:
        async for ev in ctrl.events():
            t, d = ev["type"], ev["data"]
            if t == "position":
                now = time.monotonic()
                if now - self._last_pos >= 0.1:
                    self._last_pos = now
                    self.emit("position", d)
            elif t == "state":
                self.emit("state", d)
                self.emit("position", {"mpos": d["mpos"], "wpos": d["wpos"], "feed": d["feed"]})
            elif t == "alarm":
                self.log("error", "controller", f"Alarm: {d.get('message')}")
                self.emit("alarm", d)
                self.runner.fail(f"Alarm: {d.get('message')}")
            elif t == "connection":
                self.emit("connection", d)
                if not d.get("connected"):
                    self.log("warning", "controller", f"Disconnected: {d.get('reason')}")
                    self.runner.fail(f"Controller disconnected: {d.get('reason')}")
                else:
                    self.log("info", "controller", "Connected")
            elif t in ("error", "message"):
                self.log("warning" if t == "error" else "info", "controller", d.get("message") or d.get("text", ""))

    async def push_controller(self, ctrl: MotionController) -> None:
        """Temporarily make `ctrl` the active controller (used for the 'simulate' job mode)."""
        self._stack.append(self.controller)
        self.controller = ctrl
        self._attach(ctrl)
        self.emit("snapshot", self.snapshot())

    async def pop_controller(self) -> None:
        if self._stack:
            self.controller = self._stack.pop()
            self._attach(self.controller)
            self.emit("snapshot", self.snapshot())

    # ------------------------------------------------------------------ connection
    async def connect(self, quiet: bool = False) -> None:
        try:
            await self.controller.connect()
        except MotionError as exc:
            self.log("error", "controller", f"Connect failed: {exc.message}")
            if not quiet:
                raise StationError(f"Connect failed: {exc.message}", 502, exc.hint)

    async def disconnect(self) -> None:
        self._require_no_job()
        await self.controller.disconnect()

    async def set_demo(self, enabled: bool) -> None:
        """Switch between the real controller and the simulator (Demo mode)."""
        self._require_no_job()
        if enabled == self.demo:
            return
        try:
            await self.controller.disconnect()
        except Exception:
            pass
        self.demo = enabled
        self.controller = self._make_controller()
        self._attach(self.controller)
        self.jog_locked = False
        await self.connect(quiet=True)
        self.log("info", "system", f"Demo mode {'enabled' if enabled else 'disabled'}")
        self.emit("snapshot", self.snapshot())

    async def apply_machine_config(self, reconnect: bool = False) -> None:
        self.apply_local()
        m = self.machine
        self.guard.update(m)
        self.iron_watch.machine = m
        self.controller.update_config(m)
        self.emit("config_changed", {"kind": "machine"})
        if reconnect:
            await self.controller.disconnect()
            self.controller = self._make_controller()
            self._attach(self.controller)
            await self.connect(quiet=True)

    async def _on_config_changed(self, names: list[str]) -> None:
        await self.apply_machine_config()
        for n in names:
            self.emit("config_changed", {"kind": "machine" if n == "machine.yaml" else "model", "file": n})
        self.log("info", "config", f"Configuration reloaded ({', '.join(names)})")

    # ------------------------------------------------------------------ guards
    def _require_no_job(self) -> None:
        if self.runner.active:
            raise StationError("Refused: a job is running", 409, "Only pause, abort and E-stop are allowed during a job")

    def _require_motion_ok(self) -> None:
        self._require_no_job()
        if self.jog_locked:
            raise StationError("Motion is locked after an E-stop", 423, "Press Unlock to re-enable motion, then home if required")
        if self._drilling:
            raise StationError("Refused: a drill cycle is running", 409, "Wait for it to finish or press Stop / E-stop")
        s = self.controller.status()
        if not s.connected:
            raise StationError("Controller is not connected", 409, "Connect on the Machine page")

    def _wrap(self, exc: Exception) -> StationError:
        if isinstance(exc, SafetyError):
            return StationError(exc.message, 422, exc.hint)
        if isinstance(exc, MotionError):
            return StationError(exc.message, 409, exc.hint)
        raise exc

    # ------------------------------------------------------------------ manual motion
    async def home(self) -> None:
        self._require_motion_ok()
        try:
            await self.controller.home()
            self.iron_activity()
        except (MotionError, SafetyError) as exc:
            raise self._wrap(exc)

    async def unlock(self) -> None:
        self._require_no_job()
        try:
            if self.controller.status().connected:
                await self.controller.unlock()
        except MotionError as exc:
            raise self._wrap(exc)
        self.jog_locked = False
        self.log("info", "operator", "Unlocked")
        self.emit("snapshot", self.snapshot())

    async def soft_reset(self) -> None:
        self._require_no_job()
        await self.controller.soft_reset()
        self.log("warning", "operator", "Soft reset")

    async def estop(self) -> None:
        """E-stop: real-time hold + reset, lock motion, abort any job. Bypasses every queue."""
        t0 = time.monotonic()
        try:
            await self.controller.estop()
        except Exception as exc:
            log.error("E-stop write failed: %s", exc)
        self.jog_locked = True
        self._cancel_drill_timer()
        self.controller.drill_force_off()
        if self.runner.active:
            self.runner.fail("E-STOP pressed", kind="estop")
        self.log("error", "operator", f"E-STOP pressed (software latency {1000 * (time.monotonic() - t0):.1f} ms)")
        self.emit("alarm", {"code": None, "message": "E-STOP pressed", "hint": "Check the machine, press Unlock, then home"})
        self.emit("snapshot", self.snapshot())

    async def jog(self, axis: str, distance: float, step: float, feed: Optional[float] = None) -> None:
        self._require_motion_ok()
        s = self.controller.status()
        try:
            d = self.guard.check_jog(axis, distance, step, (s.mpos["x"], s.mpos["y"], s.mpos["z"]))
            f = feed or (min(self.machine.motion.travel_feed, 600.0) if axis.lower() in "xy" else 300.0)
            self.iron_activity()
            await self.controller.jog(axis, d, f)
        except (MotionError, SafetyError) as exc:
            raise self._wrap(exc)

    async def goto(self, x: Optional[float] = None, y: Optional[float] = None, z: Optional[float] = None,
                   model_id: Optional[str] = None, pad_id: Optional[str] = None, level: str = "safe",
                   camera_mode: bool = False) -> dict:
        """Go to a pad (above it at safe Z, or down to approach height = 'test touch') or to raw coordinates."""
        self._require_motion_ok()
        m = self.machine.motion
        c = self.controller
        try:
            self._require_homed()
            if pad_id:
                model = self.store.models.get(model_id or "")
                if model is None:
                    raise StationError(f"Unknown model '{model_id}'", 404)
                pad = next((p for p in model.pads if p.id == pad_id), None)
                if pad is None:
                    raise StationError(f"Unknown pad '{pad_id}'", 404)
                rp = calmod.resolve_pad(model, pad, self.cal.model_cal(model.id))
                tx, ty = rp.x, rp.y
                if camera_mode:
                    tx, ty = calmod.camera_head_for_tip_target(rp.x, rp.y, self.tip_offset())
                    level = "safe"
                await self._move_safe_xy(tx, ty)
                if level == "approach":
                    e = model.effective(pad)
                    az = rp.contact_z + e["approach_height_mm"]
                    ctx = MoveContext(contact_z=rp.contact_z)
                    for z_t, f in ((az + m.z_slow_zone_mm, m.z_rapid_feed), (az, m.z_down_feed)):
                        if z_t < c.status().mpos["z"] - 0.001:
                            await self._checked_move(None, None, z_t, f, ctx)
                return {"x": tx, "y": ty, "level": level}
            await self._move_safe_xy(x, y, z)
            return {"x": x, "y": y, "z": z}
        except (MotionError, SafetyError) as exc:
            raise self._wrap(exc)

    def _require_homed(self) -> None:
        mc = self.machine
        if mc.homing.enabled and mc.homing.require_before_run and not self.controller.status().homed:
            raise StationError("Machine is not homed", 409, "Press Home on the Machine page first")

    async def _checked_move(self, x, y, z, feed, ctx: Optional[MoveContext] = None) -> None:
        p = self.controller.status().mpos
        self.guard.check_move((p["x"], p["y"], p["z"]), {"x": x, "y": y, "z": z}, ctx)
        self.iron_activity()
        await self.controller.move_abs(x, y, z, feed)

    async def _move_safe_xy(self, x: Optional[float], y: Optional[float], z: Optional[float] = None) -> None:
        m = self.machine.motion
        cz = self.controller.status().mpos["z"]
        if (x is not None or y is not None) and cz < m.safe_z - 0.01:
            await self._checked_move(None, None, m.safe_z, m.z_up_feed)
        if x is not None or y is not None:
            await self._checked_move(x, y, None, m.travel_feed)
        if z is not None:
            await self._checked_move(None, None, z, m.z_down_feed)

    # ------------------------------------------------------------------ drill (filament pusher motor)
    def _cancel_drill_timer(self) -> None:
        if self._drill_timer and not self._drill_timer.done():
            self._drill_timer.cancel()
        self._drill_timer = None

    async def _drill_auto_stop(self, seconds: float) -> None:
        await asyncio.sleep(seconds)
        await self.controller.drill_stop()
        self.log("info", "drill", "Drill stopped (timer)")

    async def drill_start(self, speed_pct: Optional[float] = None, duration_s: float = 5.0) -> dict:
        """Spin the drill for `duration_s` (clamped to drill.max_run_s)."""
        self._require_motion_ok()
        d = self.machine.drill
        pct = speed_pct if speed_pct is not None else d.default_speed_pct
        try:
            duration = await self.controller.drill_start(pct, duration_s)
        except (MotionError, SafetyError) as exc:
            raise self._wrap(exc)
        self._cancel_drill_timer()
        self._drill_timer = asyncio.create_task(self._drill_auto_stop(duration / max(self.controller.speed, 1e-6)))
        self.iron_activity()
        self.log("info", "drill", f"Drill started at {pct:g}% for {duration:g}s")
        return {"speed_pct": pct, "duration_s": duration}

    async def drill_stop(self) -> None:
        """Stop the drill. Allowed at any time, also while a job runs."""
        self._cancel_drill_timer()
        await self.controller.drill_stop()
        self.log("info", "drill", "Drill stopped")

    async def drill_cycle(self, depth_mm: float, speed_pct: Optional[float] = None) -> dict:
        """'Drill here': spin up, plunge `depth_mm` below the current Z, retract, stop."""
        self._require_motion_ok()
        d, c = self.machine.drill, self.controller
        if not d.enabled:
            raise StationError("Drill is disabled in machine.yaml", 409, "Set drill.enabled: true")
        if not (0 < depth_mm <= d.max_depth_mm):
            raise StationError(f"Depth must be between 0 and {d.max_depth_mm} mm (drill.max_depth_mm)", 422)
        run_s = depth_mm / d.plunge_feed * 60 + depth_mm / d.retract_feed * 60 + 3.0
        if run_s > d.max_run_s:
            raise StationError(f"Cycle needs about {run_s:.0f}s but drill.max_run_s is {d.max_run_s:g}s", 422,
                               "Reduce the depth or raise max_run_s / plunge_feed")
        self._require_homed()
        s = c.status()
        x, y, z0 = s.mpos["x"], s.mpos["y"], s.mpos["z"]
        pct = speed_pct if speed_pct is not None else d.default_speed_pct
        self._drilling = True
        try:
            self.guard.check_move((x, y, z0), {"z": z0 - depth_mm})
            self.log("info", "drill", f"Drill cycle: {depth_mm:g} mm at {pct:g}% at X{x:.2f} Y{y:.2f}")
            duration = await c.drill_start(pct, run_s)
            self._cancel_drill_timer()
            await asyncio.sleep(0.5 / max(c.speed, 1e-6))  # spin-up
            await c.move_abs(z=z0 - depth_mm, feed=d.plunge_feed)
            await c.move_abs(z=z0, feed=d.retract_feed)
        except (MotionError, SafetyError) as exc:
            raise self._wrap(exc)
        finally:
            await c.drill_stop()
            self._drilling = False
        return {"depth_mm": depth_mm, "speed_pct": pct}

    async def set_output(self, name: str, on: bool) -> None:
        self._require_no_job()
        try:
            await self.controller.set_output(name, on)
            self.iron_activity()
        except MotionError as exc:
            raise self._wrap(exc)
        self.log("info", "operator", f"Output {name} {'ON' if on else 'OFF'}")

    async def tension(self, engage: bool) -> None:
        self._require_no_job()
        try:
            await self.controller.tension(engage)
        except MotionError as exc:
            raise self._wrap(exc)

    async def console(self, line: str) -> list[str]:
        self._require_no_job()
        if self.jog_locked:
            raise StationError("Motion is locked after an E-stop", 423, "Press Unlock first")
        try:
            return await self.controller.send_raw(line)
        except MotionError as exc:
            raise self._wrap(exc)

    # ------------------------------------------------------------------ planning / calibration
    def tip_offset(self) -> XY:
        return self.cal.tip_offset(self.machine.camera.tip_offset)

    def make_plan(self, model_id: str, mode: str, pad_ids: Optional[list[str]] = None) -> Plan:
        model = self.store.models.get(model_id)
        if model is None:
            raise StationError(f"Unknown model '{model_id}'", 404, "Reload the page or check config/models")
        return build_plan(model, self.machine, self.cal.model_cal(model_id), mode, pad_ids)

    def teach(self, model_id: str, kind: str, pad_id: Optional[str] = None, mode: str = "offset", scope: str = "model",
              camera_mode: bool = False, include_z: bool = False) -> dict:
        """Store the current head position as calibration data. Returns before/after values."""
        self._require_no_job()
        model = self.store.models.get(model_id)
        if model is None:
            raise StationError(f"Unknown model '{model_id}'", 404)
        s = self.controller.status()
        if not s.connected:
            raise StationError("Controller is not connected", 409)
        hx, hy, hz = s.mpos["x"], s.mpos["y"], s.mpos["z"]
        x, y = (calmod.tip_target_from_camera_head(hx, hy, self.tip_offset()) if camera_mode else (hx, hy))
        cal = self.cal.model_cal(model_id)
        origin = cal.origin or model.template.origin
        if kind == "origin":
            z = hz if include_z else origin.z
            before = {"x": origin.x, "y": origin.y, "z": origin.z}
            entry = self.cal.set_origin(model_id, x, y, z)
            after = {"x": x, "y": y, "z": z}
        elif kind in ("pad", "contact_z"):
            pad = next((p for p in model.pads if p.id == pad_id), None)
            if pad is None:
                raise StationError(f"Select a pad first (unknown pad '{pad_id}')", 422)
            rp = calmod.resolve_pad(model, pad, cal)
            off = cal.pad_offsets.get(pad.id, calmod.PadOffset())
            if kind == "pad":
                before = {"x": rp.x, "y": rp.y}
                if mode == "overwrite":
                    data = model.model_dump(mode="json", exclude_none=True)
                    for p in data["pads"]:
                        if p["id"] == pad.id:
                            p["x"], p["y"] = round(x - origin.x, 4), round(y - origin.y, 4)
                    try:
                        self.store.save_model(data=data, expected_id=model_id)
                    except ConfigError as exc:
                        raise StationError("Could not save pad: " + "; ".join(e["msg"] for e in exc.errors), 422)
                    entry = self.cal.set_pad_offset(model_id, pad.id, 0.0, 0.0, off.dz)
                    self.emit("config_changed", {"kind": "model", "id": model_id})
                else:
                    entry = self.cal.set_pad_offset(model_id, pad.id, x - (origin.x + pad.x), y - (origin.y + pad.y), off.dz)
                after = {"x": x, "y": y}
            else:
                before = {"z": rp.contact_z}
                if scope == "pad":
                    base = (cal.contact_z if cal.contact_z is not None else origin.z) + pad.z_contact_offset
                    entry = self.cal.set_pad_offset(model_id, pad.id, off.dx, off.dy, hz - base)
                else:
                    entry = self.cal.set_contact_z(model_id, hz)
                after = {"z": hz}
        elif kind == "tip_offset_a":
            self._wizard_a = (hx, hy)
            return {"message": f"Point A stored (tip on mark) at X{hx:.3f} Y{hy:.3f}. Now move until the camera centre is on the same mark and press step B.",
                    "before": None, "after": {"x": hx, "y": hy}, "delta": None}
        elif kind == "tip_offset_b":
            if self._wizard_a is None:
                raise StationError("Run step A first (tip on the mark)", 422)
            off2 = calmod.compute_tip_offset(self._wizard_a, (hx, hy))
            old = self.tip_offset()
            entry = self.cal.set_tip_offset(off2.x, off2.y)
            self._wizard_a = None
            before, after = {"x": old.x, "y": old.y}, {"x": off2.x, "y": off2.y}
        else:
            raise StationError(f"Unknown teach kind '{kind}'", 422)
        delta = {k: round(after[k] - before[k], 4) for k in after if before and k in before}
        self.log("info", "calibration", entry["summary"])
        self.emit("config_changed", {"kind": "calibration", "id": model_id})
        return {"entry": entry, "before": before, "after": after, "delta": delta}

    # ------------------------------------------------------------------ iron watchdog
    async def _idle_watchdog(self) -> None:
        while True:
            await asyncio.sleep(2.0)
            now = time.monotonic()
            s = self.controller.status()
            if self.runner.active or s.state in ("run", "jog", "home"):
                self.iron_watch.activity(now)
            action = self.iron_watch.tick(now, bool(s.outputs.get("iron_power")))
            if action == "warn":
                self.warnings["iron_idle"] = "Iron power is ON and the machine has been idle. It will switch off automatically."
                self.log("warning", "safety", self.warnings["iron_idle"])
                self.emit("snapshot", self.snapshot())
            elif action == "off":
                try:
                    await self.controller.set_output("iron_power", False)
                    self.log("warning", "safety", "Iron power switched OFF automatically (idle timeout)")
                except MotionError as exc:
                    self.log("error", "safety", f"Auto-off failed: {exc.message}")
                self.warnings.pop("iron_idle", None)
                self.emit("snapshot", self.snapshot())
            elif action is None and "iron_idle" in self.warnings:
                self.warnings.pop("iron_idle", None)
                self.emit("snapshot", self.snapshot())

    _ports_cache: tuple[float, list[str]] = (0.0, [])

    def _ports(self) -> list[str]:
        now = time.monotonic()
        if now - self._ports_cache[0] < 3.0:
            return self._ports_cache[1]
        self._ports_cache = (now, self._scan_ports())
        return self._ports_cache[1]

    @staticmethod
    def _scan_ports() -> list[str]:
        try:
            from serial.tools import list_ports
            return [p.device for p in list_ports.comports()]
        except Exception:
            return []

    # ------------------------------------------------------------------ snapshot
    def snapshot(self) -> dict:
        """Everything the UI needs after a (re)load; also pushed on websocket connect."""
        mc = self.machine
        return {
            "version": __version__,
            "build": {"version": __version__, "package_path": str(Path(__file__).resolve().parent),
                      "config_dir": str(self.settings.config_dir), "data_dir": str(self.settings.data_dir),
                      "features": ["drill", "axes-page", "local-settings"]},
            "connection": {"port": mc.connection.port, "baud": mc.connection.baud, "driver": mc.connection.driver,
                           "file_port": self.file_port, "resolved": getattr(self.controller, "port_in_use", None), "overridden": bool(self.local.get("port")),
                           "available_ports": self._ports()},
            "machine": self.controller.status().to_dict(),
            "driver": "simulator" if isinstance(self.controller, SimulatorController) else self.machine.connection.driver,
            "demo": self.demo,
            "jog_locked": self.jog_locked,
            "job": self.runner.current(),
            "active_model": self.active_model,
            "warnings": list(self.warnings.values()),
            "config_errors": self.store.errors,
            "camera": self.camera.to_dict(),
            "camera_tip_offset": self.tip_offset().model_dump(),
            "jog_steps_mm": mc.motion.jog_steps_mm,
            "safe_z": mc.motion.safe_z,
            "limits": {k: getattr(mc.axes, k).model_dump() for k in "xyz"},
            "outputs": {n: o.model_dump() for n, o in mc.outputs.items()},
            "tension_mode": mc.tension.mode,
            "drill": {"enabled": mc.drill.enabled, "mode": mc.drill.mode, "max_run_s": mc.drill.max_run_s,
                      "max_depth_mm": mc.drill.max_depth_mm, "default_speed_pct": mc.drill.default_speed_pct},
            "auth_required": bool(self.settings.token or mc.server.auth_token),
            "recent_logs": list(self.recent_logs)[-60:],
        }

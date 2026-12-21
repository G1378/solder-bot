"""Job runner: async state machine executing planner steps with safety checks."""
from __future__ import annotations

import asyncio
import logging
import time
import uuid
from enum import Enum
from typing import TYPE_CHECKING, Any, Optional

from ..config.schema import ModelConfig
from ..motion import gcode
from ..motion.base import (AlarmError, ControllerDisconnected, MotionAborted, MotionError, StallError)
from ..motion.simulator import SimulatorController
from .planner import Plan, PlanError, Step, StepType, plan as build_plan
from .safety import MoveContext, SafetyError

if TYPE_CHECKING:  # pragma: no cover
    from ..services import Station

log = logging.getLogger(__name__)


class JobState(str, Enum):
    IDLE = "idle"
    PREFLIGHT = "preflight"
    RUNNING = "running"
    PAUSED = "paused"
    FINISHING = "finishing"
    DONE = "done"
    ABORTED = "aborted"
    ERROR = "error"


ACTIVE = (JobState.PREFLIGHT, JobState.RUNNING, JobState.PAUSED, JobState.FINISHING)


class _PauseInterrupt(Exception):
    """Raised inside a dwell when the operator pauses while the iron is in contact."""


class _Fatal(Exception):
    """Unrecoverable controller condition (alarm / disconnect)."""


def checklist_items(model: ModelConfig, mode: str) -> list[dict]:
    """Preflight checklist items the operator must tick."""
    items = [
        {"id": "template", "text": f"Correct template mounted: {model.template.id} ({model.template.description or 'no description'})"},
        {"id": "clear", "text": "Work area is clear of hands, tools and loose wires"},
    ]
    if mode not in ("dry_run", "simulate"):
        items = [
            {"id": "iron_temp", "text": f"Iron is at set temperature ({model.iron.setpoint_c:g} C, tip {model.iron.tip or 'n/a'})"},
            items[0],
            {"id": "wires", "text": "Wires are clamped / routed so they cannot snag"},
            {"id": "fan", "text": "Fume fan is on"},
            items[1],
        ]
    return items


class JobRunner:
    """Runs one job at a time: idle -> preflight -> running -> paused -> finishing -> done|aborted|error."""

    def __init__(self, station: "Station") -> None:
        self.st = station
        self.state = JobState.IDLE
        self.plan: Optional[Plan] = None
        self.mode = "auto"
        self.model_id = ""
        self.idx = 0
        self.run_id: Optional[int] = None
        self.result_reason = ""
        self.prompt: Optional[dict] = None
        self._task: Optional[asyncio.Task] = None
        self._pause_req = False
        self._resume_evt = asyncio.Event()
        self._decision: Optional[asyncio.Future] = None
        self._cancel_kind: Optional[str] = None
        self._reason = ""
        self._t_start = 0.0
        self._t_end = 0.0
        self._done_est = 0.0
        self._done_real = 0.0
        self._sim: Optional[SimulatorController] = None

    # ------------------------------------------------------------------ status
    @property
    def active(self) -> bool:
        return self.state in ACTIVE

    def current(self) -> dict:
        """JSON-able description of the job for /api/jobs/current and websocket snapshots."""
        total = self.plan.total_est_s if self.plan else 0.0
        elapsed = (time.monotonic() - self._t_start) if self._t_start and self.active else (self._t_end - self._t_start if self._t_start else 0.0)
        ratio = (self._done_real / self._done_est) if self._done_est > 1.0 else 1.0
        eta = max(0.0, (total - self._done_est) * ratio) if self.active else 0.0
        step = self.plan.steps[self.idx] if self.plan and self.idx < len(self.plan.steps) else None
        return {
            "state": self.state.value, "mode": self.mode, "model_id": self.model_id, "run_id": self.run_id,
            "index": self.idx, "total_steps": len(self.plan.steps) if self.plan else 0,
            "step": step.to_dict() if step else None,
            "pad_id": step.pad_id if step else None,
            "pct": round(100.0 * self._done_est / total, 1) if total > 0 else (100.0 if self.state == JobState.DONE else 0.0),
            "eta_s": round(eta, 1), "elapsed_s": round(elapsed, 1), "reason": self.result_reason,
            "prompt": self.prompt, "pause_requested": self._pause_req,
            "plan": self.plan.to_dict() if self.plan else None,
        }

    def _set_state(self, s: JobState) -> None:
        self.state = s
        self.st.emit("job_progress", self.current())

    # ------------------------------------------------------------------ start
    def preflight(self, model_id: str, mode: str, checklist: list[str]) -> list[str]:
        """Return reasons why the job must not start (empty = OK)."""
        problems: list[str] = []
        st, mc = self.st, self.st.machine
        model = st.store.models.get(model_id)
        if model is None:
            return [f"Unknown or invalid model '{model_id}'"]
        if mode != "simulate":
            problems += st.guard.preflight_problems(st.controller.status(), st.jog_locked)
        if mc.safety.require_confirm_checklist and mode != "simulate":
            missing = [i["text"] for i in checklist_items(model, mode) if i["id"] not in set(checklist)]
            if missing:
                problems.append("Preflight checklist not complete: " + "; ".join(missing))
        return problems

    async def start(self, model_id: str, mode: str = "auto", pad_ids: Optional[list[str]] = None,
                    checklist: Optional[list[str]] = None) -> dict:
        """Preflight, plan and launch a job. Raises StationError on refusal."""
        from ..services import StationError

        if self.active:
            raise StationError("A job is already running", 409, "Abort or finish the current job first")
        if mode == "simulate" and not isinstance(self.st.controller, SimulatorController):
            pass  # a private simulator is used for the run
        self._set_state(JobState.PREFLIGHT)
        try:
            problems = self.preflight(model_id, mode, checklist or [])
            if problems:
                raise StationError("Cannot start job: " + " | ".join(problems), 409, "Resolve the listed problems and try again")
            try:
                p = self.st.make_plan(model_id, mode, pad_ids)
            except PlanError as exc:
                raise StationError("Plan is invalid: " + " | ".join(exc.errors), 422, "Fix pad coordinates or calibration")
        except Exception:
            self._set_state(JobState.IDLE)
            raise
        self.plan, self.mode, self.model_id = p, mode, model_id
        self.idx, self.result_reason, self.prompt = 0, "", None
        self._pause_req, self._cancel_kind, self._reason = False, None, ""
        self._done_est = self._done_real = 0.0
        self._t_start, self._t_end = time.monotonic(), 0.0
        self.run_id = self.st.db.start_run(model_id, mode, len(p.pads))
        self.st.log("info", "job", f"Job started: model={model_id} mode={mode} pads={[x['id'] for x in p.pads]}", self.run_id)
        self._task = asyncio.create_task(self._run(), name="job")
        await asyncio.sleep(0)  # let the task start so a cancel always reaches _run's handler
        return self.current()

    async def wait(self) -> None:
        """Await job completion (tests)."""
        if self._task:
            await asyncio.wait([self._task])

    # ------------------------------------------------------------------ operator controls
    def pause(self) -> None:
        from ..services import StationError
        if self.state != JobState.RUNNING:
            raise StationError("No running job to pause", 409)
        self._pause_req = True
        self.st.log("info", "operator", "Pause requested", self.run_id)
        self.st.emit("job_progress", self.current())

    def resume(self) -> None:
        from ..services import StationError
        if self.state != JobState.PAUSED:
            raise StationError("Job is not paused", 409)
        if self.prompt:
            if "confirm" in self.prompt["options"]:
                self._answer("confirm")
                return
            raise StationError("Job is waiting for a decision (retry / skip / abort)", 409)
        self._pause_req = False
        self.st.log("info", "operator", "Resume", self.run_id)
        self._resume_evt.set()

    def _answer(self, option: str) -> None:
        from ..services import StationError
        if not self.prompt or self._decision is None or self._decision.done():
            raise StationError("Nothing is waiting for an answer", 409)
        if option not in self.prompt["options"]:
            raise StationError(f"'{option}' is not available now (options: {', '.join(self.prompt['options'])})", 409)
        self.st.log("info", "operator", f"Operator answered: {option}", self.run_id)
        self._decision.set_result(option)

    def confirm(self) -> None:
        self._answer("confirm")

    def skip(self) -> None:
        self._answer("skip")

    def retry(self) -> None:
        self._answer("retry")

    async def abort(self, reason: str = "Aborted by operator") -> None:
        """Feed hold, cancel the job and run the abort sequence (lift, outputs off, park)."""
        from ..services import StationError
        if not self.active:
            raise StationError("No job is running", 409)
        if self._cancel_kind:
            return
        self._cancel_kind, self._reason = "abort", reason
        try:
            await self.st.controller.feed_hold()
        except MotionError:
            pass
        self.st.log("warning", "operator", reason, self.run_id)
        if self._decision and not self._decision.done():
            self._decision.set_result("abort")
        if self._task:
            self._task.cancel()

    def fail(self, reason: str, kind: str = "fatal") -> None:
        """Called by the station on alarm / disconnect / E-stop while a job is active."""
        if not self.active or self._cancel_kind:
            return
        self._cancel_kind, self._reason = kind, reason
        if self._task:
            self._task.cancel()

    # ------------------------------------------------------------------ main loop
    async def _run(self) -> None:
        assert self.plan is not None
        try:
            if self.mode == "simulate":
                await self._enter_simulator()
            self._set_state(JobState.RUNNING)
            await self._steps()
            self._set_state(JobState.FINISHING)
            self._finish(JobState.DONE, "Completed")
        except asyncio.CancelledError:
            await self._on_cancel()
        except _Fatal as exc:
            await self._fatal(str(exc))
        except Exception as exc:  # unexpected bug: fail safe
            log.exception("Job crashed")
            self._cancel_kind = "abort"
            await self._abort_sequence(f"Internal error: {exc}", error=True)
        finally:
            if self._sim is not None:
                await self.st.pop_controller()
                self._sim = None

    async def _enter_simulator(self) -> None:
        sim = SimulatorController(self.st.machine, speed=max(self.st.settings.sim_speed, 1.0))
        await sim.connect()
        await self.st.push_controller(sim)
        self._sim = sim
        await sim.unlock()
        await sim.home()

    def _finish(self, state: JobState, reason: str) -> None:
        self._t_end = time.monotonic()
        self.result_reason = reason
        if state == JobState.DONE:
            self._done_est = self.plan.total_est_s if self.plan else 0.0
        self.st.db.finish_run(self.run_id, state.value, reason)  # type: ignore[arg-type]
        self.st.log("info" if state == JobState.DONE else "warning", "job", f"Job {state.value}: {reason}", self.run_id)
        self._set_state(state)

    async def _steps(self) -> None:
        assert self.plan is not None
        steps = self.plan.steps
        while self.idx < len(steps):
            if self._pause_req:
                await self._do_pause()
            step = steps[self.idx]
            t0, started = time.monotonic(), _iso()
            self.st.emit("job_step", {"index": step.index, "step": step.to_dict(), "status": "start"})
            self.st.emit("job_progress", self.current())
            try:
                await self._exec(step)
            except _PauseInterrupt:
                await self._lift_safe()
                self.idx = self._group_start(self.idx)
                self.st.db.log_step(self.run_id, step.index, step.type.value, step.pad_id, step.label, started,  # type: ignore[arg-type]
                                    time.monotonic() - t0, "paused", "interrupted by pause")
                continue
            except (AlarmError, ControllerDisconnected) as exc:
                self._log_fail(step, started, t0, exc)
                raise _Fatal(exc.message)
            except asyncio.CancelledError:
                raise
            except (MotionError, SafetyError) as exc:
                self._log_fail(step, started, t0, exc)
                stall = isinstance(exc, StallError)
                opts = ["retry", "abort"] if (step.pad_id is None or stall or step.type == StepType.PAUSE) else ["retry", "skip", "abort"]
                if isinstance(exc, MotionAborted):
                    raise _Fatal(exc.message)
                if stall:
                    self.st.emit("alarm", {"code": None, "message": exc.message, "hint": exc.hint})
                choice = await self._prompt("error", f"{exc.message}" + (f" - {exc.hint}" if exc.hint else ""), opts, step)
                if choice == "abort":
                    raise asyncio.CancelledError()
                await self._lift_safe()
                if choice == "retry":
                    self.idx = self._group_start(self.idx) if step.pad_id else self.idx
                else:
                    self.idx = self._after_pad(self.idx)
                continue
            dur = time.monotonic() - t0
            self._done_est += step.est_s
            self._done_real += dur
            self.st.db.log_step(self.run_id, step.index, step.type.value, step.pad_id, step.label, started, dur, "ok")  # type: ignore[arg-type]
            self.st.emit("job_step", {"index": step.index, "step": step.to_dict(), "status": "done", "duration_s": round(dur, 2)})
            self.idx += 1
        self.st.emit("job_progress", self.current())

    def _log_fail(self, step: Step, started: str, t0: float, exc: Exception) -> None:
        msg = getattr(exc, "message", str(exc))
        self.st.db.log_step(self.run_id, step.index, step.type.value, step.pad_id, step.label, started,  # type: ignore[arg-type]
                            time.monotonic() - t0, "error", msg)
        self.st.log("error", "job", f"Step {step.index} {step.type.value} failed: {msg}", self.run_id)
        self.st.emit("job_step", {"index": step.index, "step": step.to_dict(), "status": "error", "error": msg})

    def _group_start(self, i: int) -> int:
        steps = self.plan.steps  # type: ignore[union-attr]
        key = (steps[i].pad_id, steps[i].phase)
        while i > 0 and (steps[i - 1].pad_id, steps[i - 1].phase) == key:
            i -= 1
        return i

    def _after_pad(self, i: int) -> int:
        steps = self.plan.steps  # type: ignore[union-attr]
        pad = steps[i].pad_id
        while i < len(steps) and steps[i].pad_id == pad and pad is not None:
            i += 1
        return i

    async def _do_pause(self) -> None:
        self._resume_evt.clear()
        self._set_state(JobState.PAUSED)
        await self._resume_evt.wait()
        self._pause_req = False
        self._set_state(JobState.RUNNING)

    async def _prompt(self, kind: str, message: str, options: list[str], step: Optional[Step] = None) -> str:
        loop = asyncio.get_running_loop()
        self._decision = loop.create_future()
        self.prompt = {"id": uuid.uuid4().hex[:8], "kind": kind, "message": message, "options": options,
                       "step": step.to_dict() if step else None}
        self.st.log("warning" if kind == "error" else "info", "job", f"Waiting for operator: {message}", self.run_id)
        self._set_state(JobState.PAUSED)
        self.st.emit("prompt", self.prompt)
        try:
            return await self._decision
        finally:
            self.prompt, self._decision = None, None
            self._set_state(JobState.RUNNING)

    # ------------------------------------------------------------------ step execution
    def _cur(self) -> tuple[float, float, float]:
        p = self.st.controller.status().mpos
        return p["x"], p["y"], p["z"]

    async def _goto(self, x: Optional[float] = None, y: Optional[float] = None, z: Optional[float] = None,
                    feed: float = 1000.0, ctx: Optional[MoveContext] = None, wait: bool = True) -> None:
        self.st.guard.check_move(self._cur(), {"x": x, "y": y, "z": z}, ctx)
        self.st.iron_activity()
        await self.st.controller.move_abs(x, y, z, feed, wait=wait)

    async def _lift_safe(self) -> None:
        """Raise to safe Z and release tension (best effort, used by pause / retry / skip)."""
        c, m = self.st.controller, self.st.machine
        try:
            if c.status().mpos["z"] < m.motion.safe_z - 0.01:
                await self._goto(z=m.motion.safe_z, feed=m.motion.z_up_feed)
            await c.tension(False)
        except (MotionError, SafetyError) as exc:
            self.st.log("error", "job", f"Could not lift to safe Z: {getattr(exc, 'message', exc)}", self.run_id)

    async def _exec(self, step: Step) -> None:
        c, m, p = self.st.controller, self.st.machine, step.params
        t = step.type
        if t == StepType.HOME:
            if p.get("enabled") and not c.status().homed:
                await c.home()
        elif t == StepType.OUTPUT_ON:
            for n in p["names"]:
                await c.set_output(n, True)
        elif t == StepType.OUTPUT_OFF:
            await self._outputs_off()
        elif t == StepType.MOVE_SAFE_Z:
            await self._goto(z=p["z"], feed=p["feed"])
        elif t == StepType.MOVE_XY:
            if self._cur()[2] < m.motion.safe_z - 0.01:
                await self._goto(z=m.motion.safe_z, feed=m.motion.z_up_feed)
            await self._goto(x=p["x"], y=p["y"], feed=p["feed"])
        elif t in (StepType.DESCEND, StepType.CONTACT, StepType.RETRACT):
            await self._goto(z=p["z"], feed=p["feed"], ctx=MoveContext(contact_z=p.get("contact_z")))
        elif t == StepType.DWELL:
            await self._dwell(p)
        elif t == StepType.TENSION_PULL:
            await c.tension(True)
        elif t == StepType.TENSION_RELEASE:
            await c.tension(False)
        elif t == StepType.CLEAN_TIP:
            await self._clean_tip(p)
        elif t == StepType.PARK:
            await self._goto(z=m.motion.safe_z, feed=m.motion.z_up_feed)
            await self._goto(x=p["x"], y=p["y"], feed=m.motion.travel_feed)
            await self._goto(z=p["z"], feed=m.motion.z_up_feed)
        elif t == StepType.PAUSE:
            if await self._prompt("confirm", p["message"], ["confirm", "abort"], step) == "abort":
                raise asyncio.CancelledError()
        else:  # pragma: no cover
            raise MotionError(f"Unknown step type {t}")

    async def _outputs_off(self) -> None:
        c = self.st.controller
        await c.drill_stop()
        for n, o in self.st.machine.outputs.items():
            if o.enabled:
                try:
                    await c.set_output(n, False)
                except MotionError as exc:
                    self.st.log("error", "job", f"Could not switch {n} off: {exc.message}", self.run_id)

    async def _dwell(self, p: dict) -> None:
        g, c, mach = self.st.guard, self.st.controller, self.st.machine
        total = g.clamp_dwell(float(p["seconds"]))
        scale = max(getattr(c, "speed", 1.0), 1e-6)
        loop = asyncio.get_running_loop()
        end = loop.time() + total / scale
        circle = p.get("pattern") == "circle" and p.get("z") is not None
        ctx = None
        if circle:
            ctx = MoveContext(contact_z=p.get("contact_z"),
                              exempt_xy=(p["cx"], p["cy"], mach.safety.pad_approach_radius_mm))
        while loop.time() < end:
            if self._pause_req:
                raise _PauseInterrupt()
            self.st.iron_activity()
            if circle:
                r, cx, cy, feed = p["radius"], p["cx"], p["cy"], p["feed"]
                await self._goto(x=cx + r, y=cy, feed=feed, ctx=ctx)
                pts = gcode.circle_points(cx, cy, r)
                for i, (px, py) in enumerate(pts):
                    await self._goto(x=px, y=py, feed=feed, ctx=ctx, wait=i == len(pts) - 1)
                await self._goto(x=cx, y=cy, feed=feed, ctx=ctx)
            else:
                await asyncio.sleep(min(0.1, max(0.0, end - loop.time())))

    async def _clean_tip(self, p: dict) -> None:
        m = self.st.machine.motion
        await self._goto(z=m.safe_z, feed=m.z_up_feed)
        await self._goto(x=p["x"], y=p["y"], feed=m.travel_feed)
        fast = p["z_dip"] + m.z_slow_zone_mm
        if fast < m.safe_z:
            await self._goto(z=fast, feed=m.z_rapid_feed)
        await self._goto(z=p["z_dip"], feed=m.z_down_feed)
        ctx = MoveContext(exempt_xy=(p["x"], p["y"], p["wipe_travel"] + 0.5))
        for _ in range(int(p["wipes"])):
            await self._goto(x=p["x"] + p["wipe_travel"], feed=m.approach_feed, ctx=ctx)
            await self._goto(x=p["x"], feed=m.approach_feed, ctx=ctx)
        await self._goto(z=m.safe_z, feed=m.z_up_feed)

    # ------------------------------------------------------------------ aborting
    async def _on_cancel(self) -> None:
        kind = self._cancel_kind or "abort"
        try:
            if kind == "abort":
                await self._abort_sequence(self._reason or "Aborted by operator")
            elif kind == "estop":
                await self._estop_end()
            else:
                await self._fatal(self._reason or "Controller failure")
        except asyncio.CancelledError:  # pragma: no cover
            pass

    async def _wait_state(self, names: tuple[str, ...], timeout: float) -> str:
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            s = self.st.controller.status().state
            if s in names:
                return s
            await asyncio.sleep(0.02)
        return self.st.controller.status().state

    async def _abort_sequence(self, reason: str, error: bool = False) -> None:
        """Feed hold, flush, lift Z (if allowed), outputs off, park."""
        c, m = self.st.controller, self.st.machine
        self._set_state(JobState.FINISHING)
        notes: list[str] = []
        try:
            await c.feed_hold()
            state = await self._wait_state(("hold", "idle", "alarm", "disconnected"), 1.5)
            if state == "hold":
                await c.soft_reset()
                state = await self._wait_state(("idle", "alarm", "disconnected"), 2.5)
            if state == "idle":
                try:
                    await c.tension(False)
                    if c.status().mpos["z"] < m.motion.safe_z - 0.01:
                        await self._goto(z=m.motion.safe_z, feed=m.motion.z_up_feed)
                    await self._outputs_off()
                    pk = m.parking.iron_park
                    await self._goto(x=pk.x, y=pk.y, feed=m.motion.travel_feed)
                except (MotionError, SafetyError) as exc:
                    notes.append(f"lift/park failed: {getattr(exc, 'message', exc)}")
            else:
                notes.append(f"controller state '{state}': cannot lift Z")
                if state != "disconnected":
                    await self._outputs_off_quiet()
        except Exception as exc:
            notes.append(f"abort sequence error: {exc}")
        full = reason + ("; " + "; ".join(notes) if notes else "")
        self._finish(JobState.ERROR if error else JobState.ABORTED, full)

    async def _outputs_off_quiet(self) -> None:
        try:
            await self._outputs_off()
        except Exception:
            pass

    async def _estop_end(self) -> None:
        await self._outputs_off_quiet()
        self._finish(JobState.ABORTED, "E-STOP pressed")

    async def _fatal(self, reason: str) -> None:
        """Alarm or disconnect: no motion possible; switch outputs off if the link exists."""
        self.st.emit("alarm", {"code": None, "message": reason, "hint": "Unlock and re-home, then check the machine before restarting the job"})
        if self.st.controller.status().connected:
            await self._outputs_off_quiet()
        self._finish(JobState.ERROR, reason)


def _iso() -> str:
    from ..storage.db import now_iso
    return now_iso()

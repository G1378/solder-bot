"""REST API (JSON), camera endpoints and the websocket."""
from __future__ import annotations

import hmac
from typing import Any, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request, WebSocket
from fastapi.responses import PlainTextResponse, Response, StreamingResponse
from pydantic import BaseModel, Field

from ..config.loader import ConfigError
from ..config.schema import validate_model_for_machine
from ..services import Station, StationError

TAG_STATE, TAG_MACHINE, TAG_MOTION = "state", "machine", "motion"
TAG_MODELS, TAG_CAL, TAG_JOBS, TAG_RUNS, TAG_CAM = "models", "calibration", "jobs", "runs", "camera"


# ----------------------------------------------------------------------------- request bodies
class YamlOrData(BaseModel):
    yaml: Optional[str] = Field(None, description="Raw YAML text (comments preserved)")
    data: Optional[dict] = Field(None, description="Structured data")
    model_config = {"json_schema_extra": {"examples": [{"yaml": "id: my_model\nname: My model\n..."}]}}


class AxisLimitBody(BaseModel):
    axis: Literal["x", "y", "z", "X", "Y", "Z"]
    value: Optional[float] = Field(None, description="Max in machine mm; omitted = the head's current position")


class ClearLimitBody(BaseModel):
    axis: Optional[Literal["x", "y", "z", "X", "Y", "Z"]] = None


class MeasureMoveBody(BaseModel):
    axis: Literal["x", "y", "z", "X", "Y", "Z"]
    distance: float
    feed: Optional[float] = None


class StepsCheckBody(BaseModel):
    axis: Literal["x", "y", "z", "X", "Y", "Z"]
    commanded: float = Field(gt=0, description="Distance the machine was told to move, mm")
    measured: float = Field(gt=0, description="Distance it really moved, mm")
    current_steps_per_mm: float = Field(gt=0)


class MachinePut(BaseModel):
    yaml: Optional[str] = None
    config: Optional[dict] = None


class JogBody(BaseModel):
    axis: Literal["x", "y", "z", "X", "Y", "Z"]
    distance: float = Field(description="Signed mm; clamped to `step`")
    step: float = Field(description="Selected step from motion.jog_steps_mm")
    feed: Optional[float] = None
    model_config = {"json_schema_extra": {"examples": [{"axis": "x", "distance": 0.1, "step": 0.1}]}}


class GotoBody(BaseModel):
    x: Optional[float] = None
    y: Optional[float] = None
    z: Optional[float] = None
    model_id: Optional[str] = None
    pad_id: Optional[str] = None
    level: Literal["safe", "approach"] = "safe"
    camera_mode: bool = False
    model_config = {"json_schema_extra": {"examples": [{"model_id": "sony_wh-ch720n", "pad_id": "BAT_POS", "level": "approach"}]}}


class OutputBody(BaseModel):
    on: bool


class ConsoleBody(BaseModel):
    line: str = Field(max_length=200)


class SettingBody(BaseModel):
    value: str
    confirm: bool = False


class DemoBody(BaseModel):
    enabled: bool


class ActiveModelBody(BaseModel):
    model_id: str


class NewModelBody(BaseModel):
    id: Optional[str] = None
    name: Optional[str] = None
    yaml: Optional[str] = None
    data: Optional[dict] = None


class DuplicateBody(BaseModel):
    new_id: str
    name: Optional[str] = None


class ValidateBody(BaseModel):
    yaml: Optional[str] = None
    data: Optional[dict] = None


class TeachBody(BaseModel):
    kind: Literal["origin", "pad", "contact_z", "tip_offset_a", "tip_offset_b"]
    pad_id: Optional[str] = None
    mode: Literal["offset", "overwrite"] = "offset"
    scope: Literal["model", "pad"] = "model"
    camera_mode: bool = False
    include_z: bool = False
    model_config = {"json_schema_extra": {"examples": [{"kind": "pad", "pad_id": "BAT_POS", "mode": "offset"}]}}


class JobBody(BaseModel):
    model_id: str
    mode: Literal["auto", "step", "single", "dry_run", "simulate"] = "auto"
    pad_ids: Optional[list[str]] = None
    checklist: list[str] = Field(default_factory=list)
    model_config = {"json_schema_extra": {"examples": [{"model_id": "sony_wh-ch720n", "mode": "dry_run", "checklist": ["template", "clear"]}]}}


def build_router(station: Station) -> APIRouter:
    """Create all routes bound to `station`."""
    r = APIRouter()

    def token() -> Optional[str]:
        return station.settings.token or station.machine.server.auth_token

    def check_token(supplied: Optional[str]) -> None:
        t = token()
        if t and not (supplied and hmac.compare_digest(supplied, t)):
            raise HTTPException(401, detail={"message": "Authentication required", "hint": "Enter the access token in the UI settings"})

    async def auth(request: Request) -> None:
        h = request.headers.get("authorization", "")
        check_token(h[7:] if h.lower().startswith("bearer ") else request.query_params.get("token"))

    dep = [Depends(auth)]

    # ---------------------------------------------------------------- state & machine
    @r.get("/api/state", tags=[TAG_STATE], dependencies=dep, summary="Full state snapshot (UI recovers from this after refresh)")
    async def get_state() -> dict:
        return station.snapshot()

    @r.post("/api/active-model", tags=[TAG_STATE], dependencies=dep)
    async def set_active(body: ActiveModelBody) -> dict:
        if body.model_id not in station.store.models:
            raise StationError("Unknown model", 404)
        station.active_model = body.model_id
        station.emit("snapshot", station.snapshot())
        return {"ok": True}

    @r.get("/api/machine", tags=[TAG_MACHINE], dependencies=dep)
    async def get_machine() -> dict:
        return {"config": station.machine.model_dump(mode="json"), "yaml": station.store.machine_text()}

    @r.put("/api/machine", tags=[TAG_MACHINE], dependencies=dep, summary="Validate and save machine.yaml (atomic, .bak kept)")
    async def put_machine(body: MachinePut) -> dict:
        if station.runner.active:
            raise StationError("Cannot change machine config while a job is running", 409)
        old = station.machine.connection.model_dump()
        station.store.save_machine(data=body.config, text=body.yaml)
        reconnect = old != station.machine.connection.model_dump()
        await station.apply_machine_config(reconnect=reconnect)
        station.log("info", "config", "machine.yaml saved")
        return {"ok": True, "reconnected": reconnect, "yaml": station.store.machine_text()}

    @r.post("/api/connection/{action}", tags=[TAG_MACHINE], dependencies=dep)
    async def connection(action: Literal["connect", "disconnect"]) -> dict:
        if action == "connect":
            await station.connect()
        else:
            await station.disconnect()
        return station.snapshot()["machine"]

    @r.post("/api/demo", tags=[TAG_MACHINE], dependencies=dep, summary="Toggle Demo mode (simulator)")
    async def demo(body: DemoBody) -> dict:
        await station.set_demo(body.enabled)
        return {"demo": station.demo}

    @r.get("/api/ports", tags=[TAG_MACHINE], dependencies=dep, summary="List serial ports")
    async def ports() -> list[dict]:
        try:
            from serial.tools import list_ports
            return [{"device": p.device, "description": p.description} for p in list_ports.comports()]
        except Exception:
            return []

    @r.get("/api/grbl/settings", tags=[TAG_MACHINE], dependencies=dep)
    async def grbl_settings() -> dict:
        if station.runner.active:
            raise StationError("Busy: a job is running", 409)
        try:
            s = await station.controller.read_settings()
        except Exception as exc:
            raise StationError(f"Could not read settings: {getattr(exc, 'message', exc)}", 409)
        return {"settings": {str(k): v for k, v in s.items()}, "warnings": station.controller.status().settings_warnings}

    @r.put("/api/grbl/settings/{number}", tags=[TAG_MACHINE], dependencies=dep)
    async def put_grbl_setting(number: int, body: SettingBody) -> dict:
        if not body.confirm:
            raise StationError("Editing $ settings requires explicit confirmation", 422, "Unlock editing in the UI first")
        station._require_no_job()
        try:
            await station.controller.write_setting(number, body.value)
        except Exception as exc:
            raise StationError(f"Could not write setting: {getattr(exc, 'message', exc)}", 409)
        station.log("warning", "operator", f"GRBL setting ${number} changed to {body.value}")
        return {"ok": True}

    # ---------------------------------------------------------------- motion
    @r.post("/api/motion/{action}", tags=[TAG_MOTION], dependencies=dep,
            summary="home | unlock | jog | goto | stop (E-stop) | reset")
    async def motion(action: Literal["home", "unlock", "jog", "goto", "stop", "reset"], body: dict[str, Any] | None = None) -> dict:
        body = body or {}
        if action == "stop":  # E-stop: no further processing
            await station.estop()
            return {"ok": True}
        if action == "home":
            await station.home()
        elif action == "unlock":
            await station.unlock()
        elif action == "reset":
            await station.soft_reset()
        elif action == "jog":
            b = JogBody.model_validate(body)
            await station.jog(b.axis, b.distance, b.step, b.feed)
        elif action == "goto":
            g = GotoBody.model_validate(body)
            return {"ok": True, "target": await station.goto(g.x, g.y, g.z, g.model_id, g.pad_id, g.level, g.camera_mode)}
        return {"ok": True}

    @r.post("/api/outputs/{name}", tags=[TAG_MOTION], dependencies=dep)
    async def outputs(name: str, body: OutputBody) -> dict:
        await station.set_output(name, body.on)
        return {"ok": True, "outputs": station.controller.status().outputs}

    @r.post("/api/tension/{action}", tags=[TAG_MOTION], dependencies=dep)
    async def tension(action: Literal["engage", "release"]) -> dict:
        await station.tension(action == "engage")
        return {"ok": True}

    @r.post("/api/console", tags=[TAG_MOTION], dependencies=dep, summary="Raw G-code console (disabled while a job runs)")
    async def console(body: ConsoleBody) -> dict:
        return {"lines": await station.console(body.line)}

    # ---------------------------------------------------------------- models
    def model_check(model, machine=station.machine) -> list[str]:
        cal = station.cal.model_cal(model.id)
        return validate_model_for_machine(station.store.models.get(model.id, model), station.machine, cal.origin,
                                          cal.offsets_tuple(), cal.contact_z)

    @r.get("/api/models", tags=[TAG_MODELS], dependencies=dep)
    async def list_models() -> dict:
        return {"models": [{"id": m.id, "name": m.name, "template_id": m.template.id,
                            "template_description": m.template.description, "pads": len(m.pads),
                            "enabled_pads": sum(p.enabled for p in m.pads), "notes": m.notes}
                           for m in station.store.models.values()],
                "errors": station.store.errors}

    @r.post("/api/models", tags=[TAG_MODELS], dependencies=dep, status_code=201,
            summary="Create a model: blank (id+name), from YAML text, or from data (import)")
    async def create_model(body: NewModelBody) -> dict:
        if body.yaml is not None or body.data is not None:
            m = station.store.save_model(data=body.data, text=body.yaml, create=True)
        else:
            if not body.id:
                raise StationError("id is required", 422)
            m = station.store.save_model(data=station.store.blank_model(body.id, body.name or body.id), create=True)
        station.emit("config_changed", {"kind": "model", "id": m.id})
        station.log("info", "config", f"Model {m.id} created")
        return {"id": m.id}

    @r.post("/api/models/validate", tags=[TAG_MODELS], dependencies=dep, summary="Validate YAML or data without saving")
    async def validate(body: ValidateBody) -> dict:
        try:
            if body.yaml is not None:
                m = station.store.validate_model_text(body.yaml)
            else:
                m = station.store.validate_model_data(body.data or {})
        except ConfigError as exc:
            return {"ok": False, "errors": exc.errors, "warnings": []}
        cal = station.cal.model_cal(m.id)
        warn = validate_model_for_machine(m, station.machine, cal.origin, cal.offsets_tuple(), cal.contact_z)
        return {"ok": True, "errors": [], "warnings": warn}

    @r.get("/api/models/{model_id}", tags=[TAG_MODELS], dependencies=dep)
    async def get_model(model_id: str) -> dict:
        m = station.store.models.get(model_id)
        if m is None:
            raise StationError("Unknown model", 404, "It may have a validation error; see config_errors")
        return {"model": m.model_dump(mode="json"), "yaml": station.store.model_text(model_id),
                "warnings": model_check(m), "calibration": station.cal.model_raw(model_id)}

    @r.get("/api/models/{model_id}/export.yaml", tags=[TAG_MODELS], dependencies=dep)
    async def export_model(model_id: str) -> Response:
        try:
            text = station.store.model_text(model_id)
        except KeyError:
            raise StationError("Unknown model", 404)
        return PlainTextResponse(text, headers={"Content-Disposition": f'attachment; filename="{model_id}.yaml"'},
                                 media_type="text/yaml")

    @r.put("/api/models/{model_id}", tags=[TAG_MODELS], dependencies=dep)
    async def put_model(model_id: str, body: YamlOrData) -> dict:
        if station.runner.active and station.runner.model_id == model_id:
            raise StationError("This model is used by the running job", 409)
        if model_id not in station.store.models:
            raise StationError("Unknown model", 404)
        m = station.store.save_model(data=body.data, text=body.yaml, expected_id=model_id)
        station.emit("config_changed", {"kind": "model", "id": model_id})
        station.log("info", "config", f"Model {model_id} saved")
        return {"ok": True, "warnings": model_check(m)}

    @r.delete("/api/models/{model_id}", tags=[TAG_MODELS], dependencies=dep)
    async def delete_model(model_id: str) -> dict:
        if station.runner.active and station.runner.model_id == model_id:
            raise StationError("This model is used by the running job", 409)
        try:
            station.store.delete_model(model_id)
        except KeyError:
            raise StationError("Unknown model", 404)
        station.emit("config_changed", {"kind": "model", "id": model_id})
        station.log("warning", "config", f"Model {model_id} deleted (backup kept as .deleted.bak)")
        return {"ok": True}

    @r.post("/api/models/{model_id}/duplicate", tags=[TAG_MODELS], dependencies=dep, status_code=201)
    async def duplicate(model_id: str, body: DuplicateBody) -> dict:
        try:
            m = station.store.duplicate_model(model_id, body.new_id, body.name)
        except KeyError:
            raise StationError("Unknown model", 404)
        station.emit("config_changed", {"kind": "model", "id": m.id})
        return {"id": m.id}

    # ---------------------------------------------------------------- calibration
    @r.get("/api/calibration/history", tags=[TAG_CAL], dependencies=dep)
    async def cal_history(model_id: Optional[str] = None) -> dict:
        return {"history": station.cal.history(model_id)}

    @r.post("/api/calibration/undo", tags=[TAG_CAL], dependencies=dep, summary="Undo the last calibration change")
    async def cal_undo() -> dict:
        e = station.cal.undo()
        if e is None:
            raise StationError("Nothing to undo", 409)
        station.log("info", "calibration", f"Undid: {e['summary']}")
        station.emit("config_changed", {"kind": "calibration", "id": e["model_id"]})
        return {"undone": e}

    # Machine-level calibration. These routes must stay above /api/calibration/{model_id}.
    @r.get("/api/calibration/machine/status", tags=[TAG_CAL], dependencies=dep,
           summary="Is the head in a known position? Plus configured, calibrated and effective axis limits")
    async def machine_cal_status() -> dict:
        return station.machine_cal_status()

    @r.post("/api/calibration/machine/limit", tags=[TAG_CAL], dependencies=dep,
            summary="Record the head's current position as the max travel of one axis (needs homed + idle)")
    async def machine_cal_limit(body: AxisLimitBody) -> dict:
        e = await station.set_axis_limit(body.axis, body.value)
        return {"entry": e, "status": station.machine_cal_status()}

    @r.post("/api/calibration/machine/limit/clear", tags=[TAG_CAL], dependencies=dep,
            summary="Forget the calibrated max of one axis (or all) and use machine.yaml again")
    async def machine_cal_clear(body: ClearLimitBody) -> dict:
        await station.clear_axis_limit(body.axis)
        return {"status": station.machine_cal_status()}

    @r.post("/api/calibration/machine/measure-move", tags=[TAG_CAL], dependencies=dep,
            summary="Move one axis by a distance so the real travel can be measured")
    async def machine_cal_measure(body: MeasureMoveBody) -> dict:
        return await station.measure_move(body.axis, body.distance, body.feed)

    @r.post("/api/calibration/machine/steps-check", tags=[TAG_CAL], dependencies=dep,
            summary="Steps/mm correction from commanded vs measured distance (no motion)")
    async def machine_cal_steps(body: StepsCheckBody) -> dict:
        from ..engine.calibration import suggest_steps_per_mm
        r_ = suggest_steps_per_mm(body.current_steps_per_mm, body.commanded, body.measured)
        ax = body.axis.upper()
        r_["firmware_line"] = f"DEFAULT_AXIS_STEPS_PER_UNIT: set the {ax} value to {r_['new']}"
        r_["temporary_gcode"] = f"M92 {ax}{r_['new']}"
        return r_

    @r.get("/api/calibration/{model_id}", tags=[TAG_CAL], dependencies=dep)
    async def get_cal(model_id: str) -> dict:
        return {"calibration": station.cal.model_raw(model_id), "tip_offset": station.tip_offset().model_dump(),
                "history": station.cal.history(model_id, 30)}

    @r.put("/api/calibration/{model_id}", tags=[TAG_CAL], dependencies=dep)
    async def put_cal(model_id: str, body: dict[str, Any]) -> dict:
        if model_id not in station.store.models:
            raise StationError("Unknown model", 404)
        station.cal.replace_model(model_id, body)
        station.emit("config_changed", {"kind": "calibration", "id": model_id})
        return {"ok": True}

    @r.post("/api/calibration/{model_id}/teach", tags=[TAG_CAL], dependencies=dep,
            summary="Save the current head position as origin / pad / contact Z / camera offset")
    async def teach(model_id: str, body: TeachBody) -> dict:
        return station.teach(model_id, body.kind, body.pad_id, body.mode, body.scope, body.camera_mode, body.include_z)

    # ---------------------------------------------------------------- jobs
    @r.post("/api/jobs/plan", tags=[TAG_JOBS], dependencies=dep, summary="Preview the step list without running")
    async def job_plan(body: JobBody) -> dict:
        from ..engine.cycle import checklist_items
        from ..engine.planner import PlanError
        try:
            p = station.make_plan(body.model_id, body.mode, body.pad_ids)
        except PlanError as exc:
            raise StationError("Plan is invalid: " + " | ".join(exc.errors), 422, "Fix pad coordinates or calibration")
        d = p.to_dict()
        d["checklist"] = checklist_items(station.store.models[body.model_id], body.mode)
        d["checklist_required"] = station.machine.safety.require_confirm_checklist and body.mode != "simulate"
        return d

    @r.post("/api/jobs/start", tags=[TAG_JOBS], dependencies=dep, status_code=201)
    async def job_start(body: JobBody) -> dict:
        station.active_model = body.model_id
        return await station.runner.start(body.model_id, body.mode, body.pad_ids, body.checklist)

    @r.get("/api/jobs/current", tags=[TAG_JOBS], dependencies=dep)
    async def job_current() -> dict:
        return station.runner.current()

    @r.post("/api/jobs/{action}", tags=[TAG_JOBS], dependencies=dep)
    async def job_action(action: Literal["pause", "resume", "abort", "confirm", "skip", "retry"]) -> dict:
        j = station.runner
        if action == "abort":
            await j.abort()
        else:
            getattr(j, action)()
        return {"ok": True}

    # ---------------------------------------------------------------- runs & events
    @r.get("/api/runs", tags=[TAG_RUNS], dependencies=dep)
    async def runs(model_id: Optional[str] = None, result: Optional[str] = None, limit: int = Query(200, le=1000)) -> dict:
        return {"runs": station.db.list_runs(model_id, result, limit)}

    @r.get("/api/runs/{run_id}/export.csv", tags=[TAG_RUNS], dependencies=dep)
    async def run_csv(run_id: int) -> Response:
        try:
            text = station.db.run_csv(run_id)
        except KeyError:
            raise StationError("Unknown run", 404)
        return PlainTextResponse(text, media_type="text/csv",
                                 headers={"Content-Disposition": f'attachment; filename="run_{run_id}.csv"'})

    @r.get("/api/runs/{run_id}", tags=[TAG_RUNS], dependencies=dep)
    async def run(run_id: int) -> dict:
        d = station.db.get_run(run_id)
        if d is None:
            raise StationError("Unknown run", 404)
        return d

    @r.get("/api/events", tags=[TAG_RUNS], dependencies=dep)
    async def events(level: Optional[str] = None, limit: int = Query(300, le=2000)) -> dict:
        return {"events": station.db.list_events(level, limit)}

    # ---------------------------------------------------------------- camera
    @r.get("/camera/stream", tags=[TAG_CAM], dependencies=dep, summary="MJPEG stream (503 if no camera)")
    async def cam_stream() -> StreamingResponse:
        if not station.camera.available:
            raise HTTPException(503, detail={"message": station.camera.error or "Camera not available"})
        return StreamingResponse(station.camera.mjpeg(), media_type="multipart/x-mixed-replace; boundary=frame")

    @r.get("/camera/snapshot", tags=[TAG_CAM], dependencies=dep)
    async def cam_snapshot() -> Response:
        img = station.camera.snapshot()
        if img is None:
            raise HTTPException(503, detail={"message": station.camera.error or "Camera not available"})
        return Response(img, media_type="image/jpeg")

    # ---------------------------------------------------------------- websocket
    @r.websocket("/ws")
    async def ws(websocket: WebSocket) -> None:
        t = token()
        if t and not hmac.compare_digest(websocket.query_params.get("token", ""), t):
            await websocket.close(code=4401)
            return
        await station.hub.serve(websocket, station)

    return r

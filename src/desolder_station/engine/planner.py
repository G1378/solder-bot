"""Pure planner: (model + calibration + machine config + mode) -> ordered, typed steps."""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Optional

from ..config.schema import MachineConfig, ModelConfig, Pad, validate_model_for_machine
from .calibration import ModelCalibration, ResolvedPad, resolve_pad

MODES = ("auto", "step", "single", "dry_run", "simulate")


class StepType(str, Enum):
    HOME = "Home"
    OUTPUT_ON = "OutputOn"
    MOVE_SAFE_Z = "MoveSafeZ"
    MOVE_XY = "MoveXY"
    DESCEND = "Descend"
    CONTACT = "Contact"
    DWELL = "Dwell"
    TENSION_PULL = "TensionPull"
    TENSION_RELEASE = "TensionRelease"
    RETRACT = "Retract"
    CLEAN_TIP = "CleanTip"
    PARK = "Park"
    OUTPUT_OFF = "OutputOff"
    PAUSE = "Pause"


class PlanError(Exception):
    """The plan cannot be built; `errors` lists the reasons."""

    def __init__(self, errors: list[str]) -> None:
        super().__init__("; ".join(errors))
        self.errors = errors


@dataclass
class Step:
    index: int
    type: StepType
    label: str
    pad_id: Optional[str] = None
    phase: Optional[str] = None
    params: dict[str, Any] = field(default_factory=dict)
    est_s: float = 0.0

    def to_dict(self) -> dict:
        return {"index": self.index, "type": self.type.value, "label": self.label, "pad_id": self.pad_id,
                "phase": self.phase, "params": self.params, "est_s": round(self.est_s, 2)}


@dataclass
class Plan:
    model_id: str
    mode: str
    steps: list[Step]
    pads: list[dict]
    warnings: list[str]

    @property
    def total_est_s(self) -> float:
        return sum(s.est_s for s in self.steps)

    def to_dict(self) -> dict:
        return {"model_id": self.model_id, "mode": self.mode, "steps": [s.to_dict() for s in self.steps],
                "pads": self.pads, "warnings": self.warnings, "total_est_s": round(self.total_est_s, 1)}


class _Builder:
    def __init__(self, machine: MachineConfig) -> None:
        self.m = machine
        self.steps: list[Step] = []
        p = machine.parking.iron_park
        self.pos = [p.x, p.y, p.z]

    def add(self, type_: StepType, label: str, pad: Optional[str] = None, phase: Optional[str] = None,
            est: float = 0.0, **params: Any) -> Step:
        s = Step(len(self.steps), type_, label, pad, phase, params, est)
        self.steps.append(s)
        return s

    def t(self, x: Optional[float], y: Optional[float], z: Optional[float], feed: float) -> float:
        nx = self.pos[0] if x is None else x
        ny = self.pos[1] if y is None else y
        nz = self.pos[2] if z is None else z
        d = math.dist(self.pos, (nx, ny, nz))
        self.pos = [nx, ny, nz]
        return d / feed * 60.0


def plan(model: ModelConfig, machine: MachineConfig, cal: Optional[ModelCalibration] = None, mode: str = "auto",
         pad_ids: Optional[list[str]] = None) -> Plan:
    """Build the step list. Raises PlanError when the request or geometry is invalid."""
    if mode not in MODES:
        raise PlanError([f"Unknown mode '{mode}' (expected one of {', '.join(MODES)})"])
    cal = cal or ModelCalibration()
    order = model.pad_order()
    if pad_ids is None:
        pads = [p for p in order if p.enabled]
    else:
        unknown = [i for i in pad_ids if i not in {p.id for p in model.pads}]
        if unknown:
            raise PlanError([f"Unknown pad ids: {', '.join(unknown)}"])
        pads = [p for p in order if p.id in set(pad_ids)]
    if not pads:
        raise PlanError(["No pads selected (all pads are disabled?)"])
    if mode == "single" and len(pads) != 1:
        raise PlanError(["Single pad mode needs exactly one pad"])
    errs = validate_model_for_machine(model, machine, cal.origin, cal.offsets_tuple(), cal.contact_z,
                                      {p.id for p in pads})
    if errs:
        raise PlanError(errs)

    m, s = machine.motion, machine.safety
    warnings: list[str] = []
    b = _Builder(machine)
    dry = mode == "dry_run"
    out_names = [n for n, o in machine.outputs.items() if o.enabled]
    clean_n = model.defaults.tip_clean_every_n_pads
    tc = machine.parking.tip_cleaner
    resolved: dict[str, ResolvedPad] = {p.id: resolve_pad(model, p, cal) for p in pads}

    b.add(StepType.HOME, "Home (skipped if already homed)", est=0.0, enabled=machine.homing.enabled)
    if not dry and out_names:
        b.add(StepType.OUTPUT_ON, "Switch outputs on: " + ", ".join(out_names), names=out_names)
    b.add(StepType.MOVE_SAFE_Z, "Raise to safe Z", est=b.t(None, None, m.safe_z, m.z_up_feed), z=m.safe_z, feed=m.z_up_feed)

    for n, pad in enumerate(pads, start=1):
        e = model.effective(pad)
        rp = resolved[pad.id]
        if mode == "step":
            b.add(StepType.PAUSE, f"Confirm start of pad {pad.id}", message=f"Ready to process pad {pad.id} ({pad.name})?")
        if dry:
            est = b.t(rp.x, rp.y, m.safe_z, m.travel_feed)
            b.add(StepType.MOVE_XY, f"Travel above {pad.id} (no contact)", pad.id, "dry", est, x=rp.x, y=rp.y, feed=m.travel_feed)
            b.add(StepType.DWELL, f"Hover over {pad.id} for visual check", pad.id, "dry", 1.5, seconds=1.5, pattern="static")
            continue
        phases = ["desolder", "resolder"] if pad.action == "both" else [pad.action]
        approach_z = rp.contact_z + e["approach_height_mm"]
        press = e["contact_press_mm"]
        if press > s.max_z_press_below_contact_mm:
            warnings.append(f"{pad.id}: contact_press_mm {press} clamped to {s.max_z_press_below_contact_mm}")
            press = s.max_z_press_below_contact_mm
        dwell = e["dwell_s"]
        if dwell > s.max_contact_dwell_s:
            warnings.append(f"{pad.id}: dwell {dwell}s clamped to {s.max_contact_dwell_s}s")
            dwell = s.max_contact_dwell_s
        pull_delay = min(e["pull_delay_s"], dwell)
        pattern = e["touch_pattern"]
        tension = pad.wire_pull == "tension"
        if tension and machine.tension.mode == "passive":
            warnings.append(f"{pad.id}: tension requested but tension.mode is passive (tension steps do nothing)")
        circle = {"pattern": pattern, "radius": e["circle_radius_mm"], "cx": rp.x, "cy": rp.y}
        for pi, phase in enumerate(phases):
            if pi > 0:
                b.add(StepType.PAUSE, f"Re-press / reposition wire on {pad.id}", pad.id, "handover",
                      message=f"Desoldering of {pad.id} done. Reposition and press the new wire, then confirm to resolder.")
            est = b.t(rp.x, rp.y, m.safe_z, m.travel_feed)
            b.add(StepType.MOVE_XY, f"Travel to {pad.id}", pad.id, phase, est, x=rp.x, y=rp.y, feed=m.travel_feed)
            if phase == "resolder" and tension and model.defaults.resolder_hold_wire:
                b.add(StepType.TENSION_PULL, f"Hold wire against {pad.id}", pad.id, phase, 0.3)
            fast_z = approach_z + m.z_slow_zone_mm
            if fast_z < m.safe_z - 0.01:
                b.add(StepType.DESCEND, "Descend (fast)", pad.id, phase, b.t(None, None, fast_z, m.z_rapid_feed),
                      z=fast_z, feed=m.z_rapid_feed, contact_z=rp.contact_z)
            b.add(StepType.DESCEND, "Descend to approach height", pad.id, phase, b.t(None, None, approach_z, m.z_down_feed),
                  z=approach_z, feed=m.z_down_feed, contact_z=rp.contact_z)
            cz = rp.contact_z - press
            b.add(StepType.CONTACT, f"Contact {pad.id}", pad.id, phase, b.t(None, None, cz, m.z_contact_feed),
                  z=cz, feed=m.z_contact_feed, contact_z=rp.contact_z)
            dparams = dict(circle, x=rp.x, y=rp.y, z=cz, contact_z=rp.contact_z, feed=m.approach_feed)
            if phase == "desolder" and tension:
                b.add(StepType.DWELL, "Dwell before pull", pad.id, phase, pull_delay, seconds=pull_delay, **dparams)
                b.add(StepType.TENSION_PULL, f"Pull wire from {pad.id}", pad.id, phase, 0.3)
                b.add(StepType.DWELL, "Dwell while pulling", pad.id, phase, dwell - pull_delay, seconds=dwell - pull_delay, **dparams)
            else:
                b.add(StepType.DWELL, "Dwell (reflow)", pad.id, phase, dwell, seconds=dwell, **dparams)
            b.add(StepType.RETRACT, "Retract to safe Z", pad.id, phase, b.t(None, None, m.safe_z, m.z_up_feed),
                  z=m.safe_z, feed=m.z_up_feed, contact_z=rp.contact_z)
            if phase == "desolder" and tension:
                b.add(StepType.TENSION_RELEASE, "Release tension", pad.id, phase, 0.3)
            if phase == "resolder":
                if e["retract_after_s"] > 0:
                    b.add(StepType.DWELL, "Cool joint (wire held)", pad.id, phase, e["retract_after_s"],
                          seconds=e["retract_after_s"], pattern="static", cx=rp.x, cy=rp.y, x=rp.x, y=rp.y, z=m.safe_z)
                if tension:
                    b.add(StepType.TENSION_RELEASE, "Release wire", pad.id, phase, 0.3)
        last = n == len(pads)
        if not last and tc.wipes > 0 and ((clean_n > 0 and n % clean_n == 0) or pad.clean_after):
            est = b.t(tc.x, tc.y, m.safe_z, m.travel_feed) + b.t(None, None, tc.z_dip, m.z_down_feed) \
                + tc.wipes * 2 * tc.wipe_travel_mm / m.approach_feed * 60 + b.t(None, None, m.safe_z, m.z_up_feed)
            b.add(StepType.CLEAN_TIP, "Clean tip", pad.id, "clean", est, x=tc.x, y=tc.y, z_dip=tc.z_dip, wipes=tc.wipes,
                  wipe_travel=tc.wipe_travel_mm)

    pk = machine.parking.iron_park
    est = b.t(pk.x, pk.y, pk.z, m.travel_feed)
    b.add(StepType.PARK, "Park iron", est=est, x=pk.x, y=pk.y, z=pk.z)
    if not dry and out_names:
        b.add(StepType.OUTPUT_OFF, "Switch outputs off", names=out_names)

    pads_out = [{"id": p.id, "name": p.name, "x": resolved[p.id].x, "y": resolved[p.id].y,
                 "contact_z": resolved[p.id].contact_z, "action": p.action} for p in pads]
    return Plan(model.id, mode, b.steps, pads_out, warnings)

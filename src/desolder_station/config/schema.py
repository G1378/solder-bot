"""Pydantic v2 models for config/machine.yaml and config/models/<id>.yaml."""
from __future__ import annotations

import re
from typing import Literal, Optional, Union

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.\-]*$")
EPS = 1e-9


class _Base(BaseModel):
    model_config = ConfigDict(extra="forbid")


class XY(_Base):
    """A 2D offset or position in mm."""
    x: float = 0.0
    y: float = 0.0


class XYZ(_Base):
    """A 3D position in mm."""
    x: float
    y: float
    z: float


class AxisLimit(_Base):
    """Travel limits of one axis in machine mm."""
    min: float = 0.0
    max: float

    @model_validator(mode="after")
    def _order(self) -> "AxisLimit":
        if self.max <= self.min:
            raise ValueError("max must be greater than min")
        return self


# ----------------------------------------------------------------------------- machine
class ConnectionConfig(_Base):
    driver: Literal["grbl", "marlin", "simulator"] = "grbl"
    port: str = "/dev/ttyUSB0"
    baud: int = Field(115200, gt=0)
    reconnect: bool = True


class AxesConfig(_Base):
    x: AxisLimit
    y: AxisLimit
    z: AxisLimit


class HomingConfig(_Base):
    enabled: bool = True
    command: str = "$H"
    require_before_run: bool = True


class MotionConfig(_Base):
    safe_z: float
    travel_feed: float = Field(1500, gt=0, le=20000)
    approach_feed: float = Field(200, gt=0, le=20000)
    z_down_feed: float = Field(120, gt=0, le=20000)
    z_contact_feed: float = Field(20, gt=0, le=2000)
    z_up_feed: float = Field(300, gt=0, le=20000)
    z_rapid_feed: float = Field(600, gt=0, le=20000)
    z_slow_zone_mm: float = Field(5.0, ge=0, le=50)
    jog_steps_mm: list[float] = Field(default_factory=lambda: [0.01, 0.05, 0.1, 0.5, 1, 5, 10], min_length=1)

    @field_validator("jog_steps_mm")
    @classmethod
    def _steps(cls, v: list[float]) -> list[float]:
        if any(s <= 0 for s in v):
            raise ValueError("jog steps must be positive")
        return sorted(v)


class TipCleaner(_Base):
    x: float
    y: float
    z_dip: float
    wipes: int = Field(4, ge=0, le=50)
    wipe_travel_mm: float = Field(6.0, gt=0, le=50)


class ParkingConfig(_Base):
    iron_park: XYZ
    tip_cleaner: TipCleaner


class CameraConfig(_Base):
    enabled: bool = True
    device: Union[int, str] = 0
    width: int = Field(1280, gt=0)
    height: int = Field(720, gt=0)
    fps: int = Field(15, gt=0, le=60)
    tip_offset: XY = Field(default_factory=XY)


class OutputConfig(_Base):
    on: str = Field(min_length=1)
    off: str = Field(min_length=1)
    enabled: bool = False


class SpindlePwm(_Base):
    pull_s: int = Field(600, ge=0, le=100000)
    release_s: int = Field(0, ge=0, le=100000)


class AxisTension(_Base):
    letter: str = Field("A", pattern=r"^[A-Za-z]$")
    pull_mm: float = 3.0
    release_mm: float = 0.0
    feed: float = Field(100, gt=0)


class TensionConfig(_Base):
    mode: Literal["passive", "spindle_pwm", "axis"] = "passive"
    spindle_pwm: SpindlePwm = Field(default_factory=SpindlePwm)
    axis: AxisTension = Field(default_factory=AxisTension)


class DrillSpindle(_Base):
    on_code: str = "M3"          # spin command, sent as "<on_code> S<value>"
    off_code: str = "M5"
    min_s: int = Field(0, ge=0)
    max_s: int = Field(1000, gt=0)


class DrillAxis(_Base):
    letter: str = Field("A", pattern=r"^[A-Za-z]$")   # spare axis the filament-pusher motor is wired to
    max_feed: float = Field(600.0, gt=0)              # axis units/min at 100 % speed
    reverse: bool = False


class DrillConfig(_Base):
    """Drill driven by the spare (filament pusher / extruder) motor."""
    enabled: bool = False
    mode: Literal["spindle_pwm", "axis"] = "spindle_pwm"
    spindle_pwm: DrillSpindle = Field(default_factory=DrillSpindle)
    axis: DrillAxis = Field(default_factory=DrillAxis)
    default_speed_pct: float = Field(50, ge=1, le=100)
    max_run_s: float = Field(30, gt=0, le=600)         # hard limit for any single spin
    max_depth_mm: float = Field(3.0, gt=0, le=20)      # deepest plunge allowed by "Drill here"
    plunge_feed: float = Field(10.0, gt=0, le=500)
    retract_feed: float = Field(100.0, gt=0, le=2000)


class SafetyConfig(_Base):
    require_confirm_checklist: bool = True
    max_contact_dwell_s: float = Field(30, gt=0, le=600)
    max_z_press_below_contact_mm: float = Field(0.8, ge=0, le=5)
    status_poll_ms: int = Field(150, ge=20, le=5000)
    stall_timeout_s: float = Field(8, gt=0, le=300)
    pad_approach_radius_mm: float = Field(1.0, gt=0, le=10)
    low_z_jog_max_mm: float = Field(1.0, gt=0, le=20)
    iron_idle_warn_s: float = Field(300, gt=0)
    iron_idle_off_s: float = Field(900, gt=0)

    @model_validator(mode="after")
    def _idle(self) -> "SafetyConfig":
        if self.iron_idle_off_s <= self.iron_idle_warn_s:
            raise ValueError("iron_idle_off_s must be greater than iron_idle_warn_s")
        return self


class ServerConfig(_Base):
    host: str = "0.0.0.0"
    port: int = Field(8000, gt=0, lt=65536)
    auth_token: Optional[str] = None


class MachineConfig(_Base):
    """Complete machine.yaml."""
    connection: ConnectionConfig = Field(default_factory=ConnectionConfig)
    axes: AxesConfig
    homing: HomingConfig = Field(default_factory=HomingConfig)
    motion: MotionConfig
    parking: ParkingConfig
    camera: CameraConfig = Field(default_factory=CameraConfig)
    outputs: dict[str, OutputConfig] = Field(default_factory=dict)
    tension: TensionConfig = Field(default_factory=TensionConfig)
    drill: DrillConfig = Field(default_factory=DrillConfig)
    safety: SafetyConfig = Field(default_factory=SafetyConfig)
    server: ServerConfig = Field(default_factory=ServerConfig)

    @model_validator(mode="after")
    def _cross(self) -> "MachineConfig":
        ax = self.axes
        errs: list[str] = []

        def inside(name: str, v: float, lim: AxisLimit) -> None:
            if not (lim.min - EPS <= v <= lim.max + EPS):
                errs.append(f"{name}={v} outside axis range [{lim.min}, {lim.max}]")

        inside("motion.safe_z", self.motion.safe_z, ax.z)
        p = self.parking
        inside("parking.iron_park.x", p.iron_park.x, ax.x)
        inside("parking.iron_park.y", p.iron_park.y, ax.y)
        inside("parking.iron_park.z", p.iron_park.z, ax.z)
        inside("parking.tip_cleaner.x", p.tip_cleaner.x, ax.x)
        inside("parking.tip_cleaner.y", p.tip_cleaner.y, ax.y)
        inside("parking.tip_cleaner.x+wipe", p.tip_cleaner.x + p.tip_cleaner.wipe_travel_mm, ax.x)
        inside("parking.tip_cleaner.z_dip", p.tip_cleaner.z_dip, ax.z)
        if p.tip_cleaner.z_dip >= self.motion.safe_z:
            errs.append("parking.tip_cleaner.z_dip must be below motion.safe_z")
        if p.iron_park.z < self.motion.safe_z - EPS:
            errs.append("parking.iron_park.z must be at or above motion.safe_z")
        if errs:
            raise ValueError("; ".join(errs))
        return self


# ----------------------------------------------------------------------------- models
class TemplateConfig(_Base):
    id: str = Field(min_length=1)
    description: str = ""
    origin: XYZ


class IronConfig(_Base):
    setpoint_c: float = Field(330, ge=100, le=500)
    tip: str = ""


class Defaults(_Base):
    approach_height_mm: float = Field(2.0, gt=0, le=20)
    contact_press_mm: float = Field(0.1, ge=0, le=2)
    dwell_s: float = Field(3.0, gt=0)
    retract_after_s: float = Field(0.5, ge=0)
    touch_pattern: Literal["static", "circle"] = "static"
    circle_radius_mm: float = Field(0.25, gt=0, le=5)
    tip_clean_every_n_pads: int = Field(4, ge=0)
    resolder_hold_wire: bool = True


class Pad(_Base):
    id: str
    name: str = ""
    x: float
    y: float
    z_contact_offset: float = 0.0
    action: Literal["desolder", "resolder", "both"] = "desolder"
    dwell_s: Optional[float] = Field(None, gt=0)
    wire_pull: Literal["none", "tension"] = "none"
    pull_delay_s: Optional[float] = Field(None, ge=0)
    approach_height_mm: Optional[float] = Field(None, gt=0, le=20)
    contact_press_mm: Optional[float] = Field(None, ge=0, le=2)
    retract_after_s: Optional[float] = Field(None, ge=0)
    touch_pattern: Optional[Literal["static", "circle"]] = None
    clean_after: bool = False
    group: str = ""
    enabled: bool = True
    notes: str = ""

    @field_validator("id")
    @classmethod
    def _id(cls, v: str) -> str:
        if not ID_RE.match(v):
            raise ValueError("pad id may contain letters, digits, '_', '-', '.' only")
        return v


class ModelConfig(_Base):
    """One headphone model file."""
    id: str
    name: str
    notes: str = ""
    template: TemplateConfig
    iron: IronConfig = Field(default_factory=IronConfig)
    defaults: Defaults = Field(default_factory=Defaults)
    pads: list[Pad] = Field(min_length=1)
    sequence: list[str] = Field(default_factory=list)

    @field_validator("id")
    @classmethod
    def _id(cls, v: str) -> str:
        if not ID_RE.match(v):
            raise ValueError("model id may contain letters, digits, '_', '-', '.' only")
        return v

    @model_validator(mode="after")
    def _cross(self) -> "ModelConfig":
        ids = [p.id for p in self.pads]
        dup = sorted({i for i in ids if ids.count(i) > 1})
        if dup:
            raise ValueError(f"duplicate pad ids: {', '.join(dup)}")
        unknown = [s for s in self.sequence if s not in ids]
        if unknown:
            raise ValueError(f"sequence references unknown pads: {', '.join(unknown)}")
        if len(set(self.sequence)) != len(self.sequence):
            raise ValueError("sequence contains duplicate pad ids")
        for p in self.pads:
            e = self.effective(p)
            if e["pull_delay_s"] > e["dwell_s"] + EPS:
                raise ValueError(f"pad {p.id}: pull_delay_s ({e['pull_delay_s']}) must not exceed dwell_s ({e['dwell_s']})")
        return self

    def effective(self, pad: Pad) -> dict:
        """Pad parameters with model defaults applied."""
        d = self.defaults
        dwell = pad.dwell_s if pad.dwell_s is not None else d.dwell_s
        return {
            "dwell_s": dwell,
            "pull_delay_s": pad.pull_delay_s if pad.pull_delay_s is not None else dwell / 2.0,
            "approach_height_mm": pad.approach_height_mm if pad.approach_height_mm is not None else d.approach_height_mm,
            "contact_press_mm": pad.contact_press_mm if pad.contact_press_mm is not None else d.contact_press_mm,
            "retract_after_s": pad.retract_after_s if pad.retract_after_s is not None else d.retract_after_s,
            "touch_pattern": pad.touch_pattern or d.touch_pattern,
            "circle_radius_mm": d.circle_radius_mm,
        }

    def pad_order(self) -> list[Pad]:
        """Pads in run order: `sequence` first, then the remaining pads in list order."""
        by_id = {p.id: p for p in self.pads}
        ordered = [by_id[i] for i in self.sequence]
        ordered += [p for p in self.pads if p.id not in set(self.sequence)]
        return ordered


def validate_model_for_machine(
    model: ModelConfig,
    machine: MachineConfig,
    origin: Optional[XYZ] = None,
    offsets: Optional[dict[str, tuple[float, float, float]]] = None,
    contact_z: Optional[float] = None,
    only_ids: Optional[set[str]] = None,
) -> list[str]:
    """Check that pad positions (origin + pad + offsets) lie inside the machine limits.

    Returns a list of human readable problems (empty list = OK).
    """
    errors: list[str] = []
    o = origin or model.template.origin
    base_z = contact_z if contact_z is not None else o.z
    ax, m, s = machine.axes, machine.motion, machine.safety
    offsets = offsets or {}
    for pad in model.pads:
        if only_ids is not None and pad.id not in only_ids:
            continue
        dx, dy, dz = offsets.get(pad.id, (0.0, 0.0, 0.0))
        x, y = o.x + pad.x + dx, o.y + pad.y + dy
        cz = base_z + pad.z_contact_offset + dz
        e = model.effective(pad)
        if not (ax.x.min <= x <= ax.x.max):
            errors.append(f"pad {pad.id}: X={x:.3f} outside machine range [{ax.x.min}, {ax.x.max}]")
        if not (ax.y.min <= y <= ax.y.max):
            errors.append(f"pad {pad.id}: Y={y:.3f} outside machine range [{ax.y.min}, {ax.y.max}]")
        press = min(e["contact_press_mm"], s.max_z_press_below_contact_mm)
        if cz - press < ax.z.min:
            errors.append(f"pad {pad.id}: contact Z {cz - press:.3f} is below the Z axis minimum {ax.z.min}")
        if cz + e["approach_height_mm"] >= m.safe_z:
            errors.append(f"pad {pad.id}: approach height ({cz + e['approach_height_mm']:.2f}) must be below safe_z ({m.safe_z})")
        if e["touch_pattern"] == "circle" and e["circle_radius_mm"] > s.pad_approach_radius_mm:
            errors.append(f"pad {pad.id}: circle radius {e['circle_radius_mm']} exceeds safety.pad_approach_radius_mm {s.pad_approach_radius_mm}")
    return errors

"""Calibration data (data/calibration.json), pad resolution and camera offset maths."""
from __future__ import annotations

import copy
import json
import logging
import os
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from ..config.schema import XY, XYZ, ModelConfig, Pad

log = logging.getLogger(__name__)


@dataclass
class PadOffset:
    dx: float = 0.0
    dy: float = 0.0
    dz: float = 0.0


@dataclass
class ModelCalibration:
    """Calibration overrides for one model (all optional)."""
    origin: Optional[XYZ] = None
    contact_z: Optional[float] = None
    pad_offsets: dict[str, PadOffset] = field(default_factory=dict)

    def offsets_tuple(self) -> dict[str, tuple[float, float, float]]:
        return {k: (v.dx, v.dy, v.dz) for k, v in self.pad_offsets.items()}


@dataclass(frozen=True)
class ResolvedPad:
    """Final machine position of a pad (tip coordinates)."""
    id: str
    x: float
    y: float
    contact_z: float


def resolve_pad(model: ModelConfig, pad: Pad, cal: Optional[ModelCalibration] = None) -> ResolvedPad:
    """machine position = template origin + pad xy + pad offset; Z = base contact + pad offsets."""
    cal = cal or ModelCalibration()
    o = cal.origin or model.template.origin
    base_z = cal.contact_z if cal.contact_z is not None else o.z
    off = cal.pad_offsets.get(pad.id, PadOffset())
    return ResolvedPad(pad.id, o.x + pad.x + off.dx, o.y + pad.y + off.dy, base_z + pad.z_contact_offset + off.dz)


# Camera maths. Convention: tip = camera + offset, so the camera sees what is at (head - offset).
def camera_head_for_tip_target(x: float, y: float, offset: XY) -> tuple[float, float]:
    """Head position that puts the camera centre over tip-coordinate (x, y): head = target + offset."""
    return x + offset.x, y + offset.y


def tip_target_from_camera_head(hx: float, hy: float, offset: XY) -> tuple[float, float]:
    """Convert a head position (camera centred on a feature) back to tip coordinates: head - offset."""
    return hx - offset.x, hy - offset.y


def compute_tip_offset(tip_on_mark: tuple[float, float], camera_on_mark: tuple[float, float]) -> XY:
    """Offset from two head positions: first with the tip on a mark, then with the camera centre on it."""
    return XY(x=camera_on_mark[0] - tip_on_mark[0], y=camera_on_mark[1] - tip_on_mark[1])


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class CalibrationStore:
    """JSON store with change history and undo; never touches model YAML."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.data: dict[str, Any] = {"tip_offset": None, "models": {}, "history": [], "next_id": 1}
        if self.path.exists():
            try:
                loaded = json.loads(self.path.read_text(encoding="utf-8"))
                self.data.update(loaded)
            except Exception:
                log.exception("Could not read %s; starting with empty calibration", self.path)

    # -------------------------------------------------------------- persistence
    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(self.path.parent), prefix=".cal.", suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(self.data, fh, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, self.path)

    # -------------------------------------------------------------- path helpers
    def _get(self, path: list[str]) -> Any:
        node: Any = self.data
        for k in path:
            if not isinstance(node, dict) or k not in node:
                return None
            node = node[k]
        return node

    def _set(self, path: list[str], value: Any) -> None:
        node = self.data
        for k in path[:-1]:
            node = node.setdefault(k, {})
        if value is None:
            node.pop(path[-1], None)
        else:
            node[path[-1]] = value

    def _record(self, model_id: Optional[str], kind: str, path: list[str], value: Any, summary: str) -> dict:
        before = copy.deepcopy(self._get(path))
        self._set(path, copy.deepcopy(value))
        entry = {"id": self.data["next_id"], "ts": _now(), "model_id": model_id, "kind": kind, "path": path,
                 "before": before, "after": copy.deepcopy(value), "summary": summary}
        self.data["next_id"] += 1
        self.data["history"].append(entry)
        del self.data["history"][:-500]
        self._save()
        return entry

    # -------------------------------------------------------------- reading
    def model_raw(self, model_id: str) -> dict:
        return copy.deepcopy(self.data["models"].get(model_id, {}))

    def model_cal(self, model_id: str) -> ModelCalibration:
        raw = self.data["models"].get(model_id, {})
        o = raw.get("origin")
        return ModelCalibration(
            origin=XYZ(**o) if o else None,
            contact_z=raw.get("contact_z"),
            pad_offsets={k: PadOffset(**v) for k, v in raw.get("pads", {}).items()},
        )

    def machine_limits(self) -> dict[str, float]:
        """Calibrated usable maximum per axis (machine mm), e.g. {"x": 214.5}. Minimum is always the endstop."""
        lim = (self.data.get("machine") or {}).get("limits") or {}
        return {k: float(v) for k, v in lim.items() if k in ("x", "y", "z")}

    def tip_offset(self, default: XY) -> XY:
        t = self.data.get("tip_offset")
        return XY(**t) if t else default

    def history(self, model_id: Optional[str] = None, limit: int = 100) -> list[dict]:
        h = [e for e in self.data["history"] if model_id is None or e["model_id"] in (model_id, None)]
        return list(reversed(h))[:limit]

    # -------------------------------------------------------------- writing
    def set_origin(self, model_id: str, x: float, y: float, z: float) -> dict:
        return self._record(model_id, "origin", ["models", model_id, "origin"], {"x": x, "y": y, "z": z},
                            f"Origin set to X{x:.3f} Y{y:.3f} Z{z:.3f}")

    def set_contact_z(self, model_id: str, z: float) -> dict:
        return self._record(model_id, "contact_z", ["models", model_id, "contact_z"], z, f"Model contact Z set to {z:.3f}")

    def set_pad_offset(self, model_id: str, pad_id: str, dx: float, dy: float, dz: float) -> dict:
        val = {"dx": dx, "dy": dy, "dz": dz}
        if abs(dx) < 1e-9 and abs(dy) < 1e-9 and abs(dz) < 1e-9:
            val = None  # type: ignore[assignment]
        return self._record(model_id, "pad", ["models", model_id, "pads", pad_id], val,
                            f"Pad {pad_id} offset dx={dx:.3f} dy={dy:.3f} dz={dz:.3f}")

    def set_tip_offset(self, x: float, y: float) -> dict:
        return self._record(None, "tip_offset", ["tip_offset"], {"x": x, "y": y}, f"Camera tip offset set to X{x:.3f} Y{y:.3f}")

    def set_axis_limit(self, axis: str, value: Optional[float]) -> dict:
        """Store (or with None clear) the measured maximum travel of one axis."""
        axis = axis.lower()
        summary = (f"{axis.upper()} max travel set to {value:.3f}" if value is not None
                   else f"{axis.upper()} max travel cleared (machine.yaml value is used)")
        return self._record(None, "axis_limit", ["machine", "limits", axis], value, summary)

    def replace_model(self, model_id: str, data: dict) -> dict:
        data = {k: v for k, v in data.items() if k in ("origin", "contact_z", "pads") and v is not None}
        return self._record(model_id, "replace", ["models", model_id], data or None, "Calibration replaced manually")

    def undo(self) -> Optional[dict]:
        """Revert the most recent change. Returns the undone history entry or None."""
        if not self.data["history"]:
            return None
        entry = self.data["history"].pop()
        self._set(entry["path"], copy.deepcopy(entry["before"]))
        self._save()
        return entry


def suggest_steps_per_mm(current: float, commanded: float, measured: float) -> dict:
    """Steps/mm correction from a measured move: new = current * commanded / measured."""
    if current <= 0 or commanded <= 0 or measured <= 0:
        raise ValueError("current steps/mm, commanded and measured distance must all be positive")
    new = current * commanded / measured
    return {"current": current, "new": round(new, 3), "error_mm": round(measured - commanded, 3),
            "error_pct": round(100.0 * (measured - commanded) / commanded, 3)}

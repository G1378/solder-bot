"""Load, validate, hot-reload and atomically save YAML configuration."""
from __future__ import annotations

import asyncio
import io
import logging
import os
import re
import shutil
import tempfile
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional

import yaml
from pydantic import ValidationError

from .schema import MachineConfig, ModelConfig

log = logging.getLogger(__name__)

try:  # round-trip YAML keeps comments when the UI saves structured data
    from ruamel.yaml import YAML as _RYAML
except Exception:  # pragma: no cover - ruamel is a declared dependency
    _RYAML = None


class ConfigError(Exception):
    """Validation failure with a list of {loc, msg} items suitable for the UI."""

    def __init__(self, errors: list[dict], message: str = "Configuration is invalid") -> None:
        super().__init__(message)
        self.errors = errors
        self.message = message


def format_validation_error(exc: ValidationError) -> list[dict]:
    """Convert a pydantic error into [{loc, msg}] items."""
    out = []
    for e in exc.errors():
        loc = ".".join(str(p) for p in e["loc"]) or "(root)"
        msg = e["msg"]
        if msg.startswith("Value error, "):
            msg = msg[len("Value error, "):]
        out.append({"loc": loc, "msg": msg})
    return out


class _Loader(yaml.SafeLoader):
    """SafeLoader without the YAML 1.1 on/off/yes/no booleans (machine.yaml uses `on:` / `off:` keys)."""


_Loader.yaml_implicit_resolvers = {
    k: [(tag, rx) for tag, rx in v if tag != "tag:yaml.org,2002:bool"]
    for k, v in yaml.SafeLoader.yaml_implicit_resolvers.items()
}
_Loader.add_implicit_resolver(
    "tag:yaml.org,2002:bool", re.compile(r"^(?:true|True|TRUE|false|False|FALSE)$"), list("tTfF"))


def parse_yaml_text(text: str) -> dict:
    """Parse YAML text into a dict, raising ConfigError with a readable message."""
    try:
        data = yaml.load(text, Loader=_Loader)
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        where = f" (line {mark.line + 1}, column {mark.column + 1})" if mark else ""
        raise ConfigError([{"loc": "yaml", "msg": f"YAML syntax error{where}: {getattr(exc, 'problem', exc)}"}])
    if not isinstance(data, dict):
        raise ConfigError([{"loc": "yaml", "msg": "Top level of the file must be a mapping"}])
    return data


def _merge(dst: Any, src: Any) -> Any:
    """Merge plain `src` data into a ruamel round-trip structure `dst`, keeping comments."""
    if isinstance(dst, dict) and isinstance(src, dict):
        for k in list(dst.keys()):
            if k not in src:
                del dst[k]
        for k, v in src.items():
            if k in dst and isinstance(v, (dict, list)) and isinstance(dst[k], type(v)):
                dst[k] = _merge(dst[k], v)
            else:
                dst[k] = v
        return dst
    if isinstance(dst, list) and isinstance(src, list):
        for i, item in enumerate(src):
            if i < len(dst) and isinstance(item, dict) and isinstance(dst[i], dict):
                _merge(dst[i], item)
            elif i < len(dst):
                dst[i] = item
            else:
                dst.append(item)
        del dst[len(src):]
        return dst
    return src


def dump_yaml(data: dict, existing: Optional[Path] = None) -> str:
    """Serialise `data`; when `existing` is a YAML file, preserve its comments where practical."""
    if existing is not None and existing.exists() and _RYAML is not None:
        try:
            y = _RYAML()
            y.preserve_quotes = True
            y.indent(mapping=2, sequence=4, offset=2)
            y.width = 4096
            doc = y.load(existing.read_text(encoding="utf-8"))
            if isinstance(doc, dict):
                _merge(doc, data)
                buf = io.StringIO()
                y.dump(doc, buf)
                return buf.getvalue()
        except Exception as exc:  # fall back to plain dump
            log.warning("Round-trip YAML save failed (%s); falling back to PyYAML", exc)
    return yaml.safe_dump(data, sort_keys=False, allow_unicode=True, default_flow_style=False)


def atomic_write(path: Path, text: str, backup: bool = True) -> None:
    """Write `text` to `path` via temp file + rename, keeping a `.bak` of the previous file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        if backup and path.exists():
            shutil.copy2(path, path.with_name(path.name + ".bak"))
        os.replace(tmp, path)
    except Exception:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


class ConfigStore:
    """Holds the validated machine config and all model configs; supports hot reload."""

    def __init__(self, config_dir: Path) -> None:
        self.config_dir = Path(config_dir)
        self.models_dir = self.config_dir / "models"
        self.machine_path = self.config_dir / "machine.yaml"
        self.machine: MachineConfig
        self.models: dict[str, ModelConfig] = {}
        self.model_paths: dict[str, Path] = {}
        self.errors: dict[str, list[dict]] = {}
        self._mtimes: dict[str, float] = {}
        self.load_all()

    # ---------------------------------------------------------------- loading
    def load_all(self) -> None:
        """(Re)load machine.yaml (must be valid) and every model file (errors are recorded)."""
        self.errors = {}
        text = self.machine_path.read_text(encoding="utf-8")
        try:
            self.machine = MachineConfig.model_validate(parse_yaml_text(text))
        except ValidationError as exc:
            raise ConfigError(format_validation_error(exc), f"{self.machine_path.name} is invalid")
        self.models, self.model_paths = {}, {}
        self.models_dir.mkdir(parents=True, exist_ok=True)
        for p in sorted(self.models_dir.glob("*.yaml")):
            if p.name.startswith("_"):
                continue
            try:
                m = ModelConfig.model_validate(parse_yaml_text(p.read_text(encoding="utf-8")))
                self.models[m.id] = m
                self.model_paths[m.id] = p
            except ConfigError as exc:
                self.errors[p.name] = exc.errors
            except ValidationError as exc:
                self.errors[p.name] = format_validation_error(exc)
        self._snapshot_mtimes()

    def _snapshot_mtimes(self) -> None:
        self._mtimes = {str(p): p.stat().st_mtime for p in self._files()}

    def _files(self) -> list[Path]:
        files = [self.machine_path] if self.machine_path.exists() else []
        files += sorted(self.models_dir.glob("*.yaml"))
        return files

    def reload_if_changed(self) -> list[str]:
        """Reload when any config file changed on disk. Returns descriptors of what changed."""
        now = {str(p): p.stat().st_mtime for p in self._files()}
        if now == self._mtimes:
            return []
        changed = [Path(k).name for k in set(now) | set(self._mtimes) if now.get(k) != self._mtimes.get(k)]
        old_machine = self.machine
        try:
            self.load_all()
        except ConfigError as exc:
            log.error("Hot reload kept previous machine config: %s %s", exc.message, exc.errors)
            self.machine = old_machine
            self._snapshot_mtimes()
        return changed

    async def watch(self, on_change: Callable[[list[str]], Awaitable[None]], interval: float = 1.0) -> None:
        """Poll the config directory forever and call `on_change(names)` after a reload."""
        while True:
            await asyncio.sleep(interval)
            try:
                changed = self.reload_if_changed()
                if changed:
                    await on_change(changed)
            except Exception:  # pragma: no cover
                log.exception("Config watcher error")

    # ---------------------------------------------------------------- reading
    def model_path(self, model_id: str) -> Path:
        return self.model_paths.get(model_id) or self.models_dir / f"{model_id}.yaml"

    def model_text(self, model_id: str) -> str:
        """Raw YAML text of a model file."""
        if model_id not in self.models:
            raise KeyError(model_id)
        return self.model_path(model_id).read_text(encoding="utf-8")

    def machine_text(self) -> str:
        return self.machine_path.read_text(encoding="utf-8")

    # ---------------------------------------------------------------- validation
    @staticmethod
    def validate_model_data(data: dict) -> ModelConfig:
        try:
            return ModelConfig.model_validate(data)
        except ValidationError as exc:
            raise ConfigError(format_validation_error(exc))

    def validate_model_text(self, text: str) -> ModelConfig:
        return self.validate_model_data(parse_yaml_text(text))

    # ---------------------------------------------------------------- models CRUD
    def save_model(
        self,
        data: Optional[dict] = None,
        text: Optional[str] = None,
        create: bool = False,
        expected_id: Optional[str] = None,
    ) -> ModelConfig:
        """Validate and atomically save a model (from structured `data` or raw YAML `text`)."""
        if (data is None) == (text is None):
            raise ValueError("pass exactly one of data or text")
        parsed = parse_yaml_text(text) if text is not None else data
        model = self.validate_model_data(parsed)  # type: ignore[arg-type]
        if expected_id and model.id != expected_id:
            raise ConfigError([{"loc": "id", "msg": f"id must stay '{expected_id}' (create a duplicate to rename)"}])
        path = self.model_path(model.id)
        if create and (model.id in self.models or path.exists()):
            raise ConfigError([{"loc": "id", "msg": f"model '{model.id}' already exists"}])
        if text is not None:
            out = text if text.endswith("\n") else text + "\n"
        else:
            out = dump_yaml(model.model_dump(mode="json", exclude_none=True), path if path.exists() else None)
        atomic_write(path, out)
        self.models[model.id] = model
        self.model_paths[model.id] = path
        self._snapshot_mtimes()
        return model

    def blank_model(self, model_id: str, name: str) -> dict:
        """Skeleton model data for 'create blank'."""
        return {
            "id": model_id, "name": name or model_id, "notes": "",
            "template": {"id": "T-NEW", "description": "", "origin": {"x": 100.0, "y": 80.0, "z": 12.0}},
            "iron": {"setpoint_c": 330, "tip": "T12-BC2"},
            "defaults": {},
            "pads": [{"id": "PAD_1", "name": "Pad 1", "x": 10.0, "y": 10.0, "action": "desolder"}],
            "sequence": [],
        }

    def delete_model(self, model_id: str) -> None:
        if model_id not in self.models:
            raise KeyError(model_id)
        path = self.model_path(model_id)
        if path.exists():
            shutil.copy2(path, path.with_name(path.name + ".deleted.bak"))
            path.unlink()
        self.models.pop(model_id, None)
        self.model_paths.pop(model_id, None)
        self._snapshot_mtimes()

    def duplicate_model(self, src_id: str, new_id: str, name: Optional[str] = None) -> ModelConfig:
        if src_id not in self.models:
            raise KeyError(src_id)
        data = self.models[src_id].model_dump(mode="json", exclude_none=True)
        data["id"] = new_id
        data["name"] = name or f"{data['name']} (copy)"
        return self.save_model(data=data, create=True)

    # ---------------------------------------------------------------- machine
    def save_machine(self, data: Optional[dict] = None, text: Optional[str] = None) -> MachineConfig:
        """Validate and atomically save machine.yaml."""
        if (data is None) == (text is None):
            raise ValueError("pass exactly one of data or text")
        parsed = parse_yaml_text(text) if text is not None else data
        try:
            cfg = MachineConfig.model_validate(parsed)
        except ValidationError as exc:
            raise ConfigError(format_validation_error(exc))
        if text is not None:
            out = text if text.endswith("\n") else text + "\n"
        else:
            out = dump_yaml(cfg.model_dump(mode="json"), self.machine_path)
        atomic_write(self.machine_path, out)
        self.machine = cfg
        self._snapshot_mtimes()
        return cfg

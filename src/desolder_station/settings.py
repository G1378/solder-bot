"""Runtime settings: paths, environment variables and the optional auth token."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path


def _default_root() -> Path:
    """Project root: $DESOLDER_ROOT, else the source checkout, else the CWD."""
    env = os.environ.get("DESOLDER_ROOT")
    if env:
        return Path(env).expanduser().resolve()
    src_root = Path(__file__).resolve().parents[2]
    if (src_root / "config" / "machine.yaml").exists():
        return src_root
    return Path.cwd()


@dataclass
class Settings:
    """Paths and process-level options (not machine configuration)."""

    root: Path = field(default_factory=_default_root)
    config_dir: Path | None = None
    data_dir: Path | None = None
    simulate: bool = False
    sim_speed: float = 1.0
    token: str | None = field(default_factory=lambda: os.environ.get("DESOLDER_TOKEN") or None)
    host: str | None = None
    port: int | None = None

    def __post_init__(self) -> None:
        self.root = Path(self.root)
        self.config_dir = Path(self.config_dir) if self.config_dir else self.root / "config"
        self.data_dir = Path(self.data_dir) if self.data_dir else self.root / "data"
        self.data_dir.mkdir(parents=True, exist_ok=True)

    @property
    def models_dir(self) -> Path:
        return self.config_dir / "models"  # type: ignore[operator]

    @property
    def db_path(self) -> Path:
        return self.data_dir / "desolder.sqlite3"  # type: ignore[operator]

    @property
    def log_path(self) -> Path:
        return self.data_dir / "desolder-station.log"  # type: ignore[operator]

    @property
    def calibration_path(self) -> Path:
        return self.data_dir / "calibration.json"  # type: ignore[operator]

    @property
    def web_dir(self) -> Path:
        return Path(__file__).resolve().parent / "web"

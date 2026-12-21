"""App factory, startup/shutdown and CLI entry point."""
from __future__ import annotations

import argparse
import logging
import logging.handlers
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from . import __version__
from .api.routes import build_router
from .config.loader import ConfigError
from .services import Station, StationError
from .settings import Settings


def setup_logging(log_path: Path) -> None:
    """Console + rotating file logging."""
    root = logging.getLogger()
    if any(getattr(h, "_desolder", False) for h in root.handlers):
        return
    root.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s")
    for h in (logging.StreamHandler(),
              logging.handlers.RotatingFileHandler(log_path, maxBytes=1_000_000, backupCount=5, encoding="utf-8")):
        h.setFormatter(fmt)
        h._desolder = True  # type: ignore[attr-defined]
        root.addHandler(h)


def create_app(settings: Optional[Settings] = None) -> FastAPI:
    """Build the FastAPI application with a fresh Station."""
    settings = settings or Settings()
    setup_logging(settings.log_path)
    station = Station(settings)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        await station.start()
        yield
        await station.stop()

    app = FastAPI(title="Desolder Station", version=__version__, lifespan=lifespan,
                  description="Control API of the 3-axis desolder/resolder station.")
    app.state.station = station
    app.include_router(build_router(station))

    @app.exception_handler(StationError)
    async def _station_error(_: Request, exc: StationError) -> JSONResponse:
        return JSONResponse({"detail": {"message": exc.message, "hint": exc.hint}}, status_code=exc.status)

    @app.exception_handler(ConfigError)
    async def _config_error(_: Request, exc: ConfigError) -> JSONResponse:
        return JSONResponse({"detail": {"message": exc.message, "hint": "Fix the listed fields", "errors": exc.errors}},
                            status_code=422)

    @app.exception_handler(RequestValidationError)
    async def _validation(_: Request, exc: RequestValidationError) -> JSONResponse:
        errs = [{"loc": ".".join(str(p) for p in e["loc"]), "msg": e["msg"]} for e in exc.errors()]
        return JSONResponse({"detail": {"message": "Invalid request: " + "; ".join(f"{e['loc']}: {e['msg']}" for e in errs),
                                        "hint": "", "errors": errs}}, status_code=422)

    @app.exception_handler(HTTPException)
    async def _http(_: Request, exc: HTTPException) -> JSONResponse:
        d = exc.detail if isinstance(exc.detail, dict) else {"message": str(exc.detail), "hint": ""}
        return JSONResponse({"detail": d}, status_code=exc.status_code)

    web = settings.web_dir

    nocache = {"Cache-Control": "no-store"}

    class NoCacheStatic(StaticFiles):
        """Static files that browsers must always re-fetch (so UI updates show up immediately)."""

        async def get_response(self, path, scope):  # type: ignore[override]
            resp = await super().get_response(path, scope)
            resp.headers["Cache-Control"] = "no-store"
            return resp

    @app.get("/", include_in_schema=False)
    async def index() -> FileResponse:
        return FileResponse(web / "index.html", headers=nocache)

    app.mount("/static", NoCacheStatic(directory=str(web)), name="static")
    return app


def cli() -> None:
    """Console entry point: `desolder-station [--simulate] [--host H] [--port P]`."""
    import uvicorn

    ap = argparse.ArgumentParser(description="Desolder Station")
    ap.add_argument("--simulate", action="store_true", help="use the built-in simulator instead of real hardware")
    ap.add_argument("--sim-speed", type=float, default=1.0, help="simulator speed multiplier (default 1)")
    ap.add_argument("--list-ports", action="store_true", help="list serial ports and exit")
    ap.add_argument("--host")
    ap.add_argument("--port", type=int)
    ap.add_argument("--root", help="project root containing config/ and data/")
    ap.add_argument("--config-dir")
    ap.add_argument("--data-dir")
    a = ap.parse_args()
    if a.list_ports:
        from .diagnose import list_ports
        list_ports()
        return
    kw = {k: v for k, v in dict(root=a.root, config_dir=a.config_dir, data_dir=a.data_dir).items() if v}
    settings = Settings(simulate=a.simulate, sim_speed=a.sim_speed, **kw)
    app = create_app(settings)
    st: Station = app.state.station
    host = a.host or st.machine.server.host
    port = a.port or st.machine.server.port
    uvicorn.run(app, host=host, port=port, log_level="info")


if __name__ == "__main__":  # pragma: no cover
    cli()

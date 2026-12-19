"""SQLite storage for run history, step timeline and the event log."""
from __future__ import annotations

import csv
import io
import sqlite3
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
  id INTEGER PRIMARY KEY AUTOINCREMENT, model_id TEXT NOT NULL, mode TEXT NOT NULL,
  started TEXT NOT NULL, ended TEXT, result TEXT, duration_s REAL, pads_total INTEGER, notes TEXT);
CREATE TABLE IF NOT EXISTS run_steps (
  id INTEGER PRIMARY KEY AUTOINCREMENT, run_id INTEGER NOT NULL, idx INTEGER, step_type TEXT, pad_id TEXT,
  label TEXT, started TEXT, duration_s REAL, result TEXT, detail TEXT);
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, level TEXT NOT NULL, source TEXT, message TEXT, run_id INTEGER);
CREATE INDEX IF NOT EXISTS idx_steps_run ON run_steps(run_id);
CREATE INDEX IF NOT EXISTS idx_events_ts ON events(id DESC);
"""


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


class Database:
    """Thread-safe thin wrapper around sqlite3 (operations are tiny, so called inline)."""

    def __init__(self, path: Path | str) -> None:
        self._lock = threading.Lock()
        self._db = sqlite3.connect(str(path), check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        with self._lock:
            self._db.executescript(SCHEMA)
            self._db.commit()
        self._t0: dict[int, float] = {}

    def close(self) -> None:
        with self._lock:
            self._db.close()

    def _exec(self, sql: str, args: tuple = ()) -> sqlite3.Cursor:
        with self._lock:
            cur = self._db.execute(sql, args)
            self._db.commit()
            return cur

    def _rows(self, sql: str, args: tuple = ()) -> list[dict]:
        with self._lock:
            return [dict(r) for r in self._db.execute(sql, args).fetchall()]

    # ------------------------------------------------------------------ runs
    def start_run(self, model_id: str, mode: str, pads_total: int) -> int:
        cur = self._exec("INSERT INTO runs(model_id, mode, started, pads_total, result) VALUES (?,?,?,?,?)",
                         (model_id, mode, now_iso(), pads_total, "running"))
        rid = int(cur.lastrowid)
        self._t0[rid] = time.monotonic()
        return rid

    def finish_run(self, run_id: int, result: str, notes: str = "") -> None:
        dur = time.monotonic() - self._t0.pop(run_id, time.monotonic())
        self._exec("UPDATE runs SET ended=?, result=?, duration_s=?, notes=? WHERE id=?",
                   (now_iso(), result, round(dur, 2), notes, run_id))

    def log_step(self, run_id: int, idx: int, step_type: str, pad_id: Optional[str], label: str,
                 started: str, duration_s: float, result: str, detail: str = "") -> None:
        self._exec("INSERT INTO run_steps(run_id, idx, step_type, pad_id, label, started, duration_s, result, detail) "
                   "VALUES (?,?,?,?,?,?,?,?,?)",
                   (run_id, idx, step_type, pad_id, label, started, round(duration_s, 3), result, detail))

    def log_event(self, level: str, source: str, message: str, run_id: Optional[int] = None) -> dict:
        ts = now_iso()
        self._exec("INSERT INTO events(ts, level, source, message, run_id) VALUES (?,?,?,?,?)",
                   (ts, level, source, message, run_id))
        return {"ts": ts, "level": level, "source": source, "message": message, "run_id": run_id}

    def list_runs(self, model_id: Optional[str] = None, result: Optional[str] = None, limit: int = 200) -> list[dict]:
        q, a = "SELECT * FROM runs WHERE 1=1", []
        if model_id:
            q += " AND model_id=?"; a.append(model_id)
        if result:
            q += " AND result=?"; a.append(result)
        q += " ORDER BY id DESC LIMIT ?"; a.append(limit)
        return self._rows(q, tuple(a))

    def get_run(self, run_id: int) -> Optional[dict]:
        rows = self._rows("SELECT * FROM runs WHERE id=?", (run_id,))
        if not rows:
            return None
        run = rows[0]
        run["steps"] = self._rows("SELECT * FROM run_steps WHERE run_id=? ORDER BY id", (run_id,))
        run["events"] = self._rows("SELECT * FROM events WHERE run_id=? ORDER BY id", (run_id,))
        return run

    def list_events(self, level: Optional[str] = None, limit: int = 300) -> list[dict]:
        order = {"debug": 0, "info": 1, "warning": 2, "error": 3}
        rows = self._rows("SELECT * FROM events ORDER BY id DESC LIMIT ?", (limit * 3 if level else limit,))
        if level:
            rows = [r for r in rows if order.get(r["level"], 1) >= order.get(level, 0)][:limit]
        return rows

    def run_csv(self, run_id: int) -> str:
        run = self.get_run(run_id)
        if run is None:
            raise KeyError(run_id)
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["run_id", "model_id", "mode", "run_result", "idx", "step_type", "pad_id", "label", "started", "duration_s", "result", "detail"])
        for s in run["steps"]:
            w.writerow([run["id"], run["model_id"], run["mode"], run["result"], s["idx"], s["step_type"], s["pad_id"],
                        s["label"], s["started"], s["duration_s"], s["result"], s["detail"]])
        return buf.getvalue()

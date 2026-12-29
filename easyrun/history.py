"""本机跑步记录：SQLite 持久化、历史查询与统计、当日合格查询。"""
from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

from .config import AppConfig
from .models import JobStatus, RunJob, RunPlan


class HistoryStore:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=10)
        connection.row_factory = sqlite3.Row
        return connection

    @contextmanager
    def _db(self):
        connection = self._connect()
        try:
            yield connection
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def _initialize(self) -> None:
        with self._lock, self._db() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS runs (
                id TEXT PRIMARY KEY, local_date TEXT NOT NULL, started_at TEXT, finished_at TEXT,
                status TEXT NOT NULL, qualified INTEGER, message TEXT, error_code TEXT,
                plan_id TEXT, record_id TEXT, account TEXT, task_name TEXT, gender TEXT,
                dist_km REAL, duration_s INTEGER, pace REAL, marks INTEGER, n_points INTEGER,
                route TEXT, settings_json TEXT
            )""")
            db.execute("CREATE INDEX IF NOT EXISTS idx_runs_date ON runs(local_date, qualified)")

    def record(self, job: RunJob, plan: RunPlan, config: AppConfig,
               account: str | None = None) -> None:
        if job.status not in {JobStatus.SUCCEEDED, JobStatus.UNQUALIFIED, JobStatus.FAILED}:
            return
        qualified = None if job.qualified is None else int(bool(job.qualified))
        local_date = datetime.now().strftime("%Y-%m-%d")
        settings = plan.settings
        with self._lock, self._db() as db:
            db.execute("""INSERT OR REPLACE INTO runs (
                id, local_date, started_at, finished_at, status, qualified, message, error_code,
                plan_id, record_id, account, task_name, gender, dist_km, duration_s, pace, marks,
                n_points, route, settings_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""", (
                job.id, local_date, job.started_at, job.finished_at, job.status.value,
                qualified, job.message, job.error_code, plan.id, job.record_id,
                account or config.username, plan.task.name, config.gender,
                settings.dist_km, settings.duration_s, settings.pace, settings.marks,
                settings.n_points, settings.route,
                json.dumps(settings.to_dict(), ensure_ascii=False),
            ))

    def list(self, limit: int = 100) -> list[dict[str, Any]]:
        limit = max(1, min(500, int(limit)))
        with self._lock, self._db() as db:
            rows = db.execute(
                "SELECT * FROM runs ORDER BY COALESCE(finished_at, started_at) DESC, rowid DESC LIMIT ?",
                (limit,)).fetchall()
        return [self._public(row) for row in rows]

    def get(self, run_id: str) -> dict[str, Any] | None:
        with self._lock, self._db() as db:
            row = db.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
        return self._public(row) if row is not None else None

    def stats(self) -> dict[str, Any]:
        with self._lock, self._db() as db:
            row = db.execute("""SELECT
                COUNT(*) AS total,
                SUM(CASE WHEN qualified = 1 THEN 1 ELSE 0 END) AS qualified,
                SUM(CASE WHEN status = 'unqualified' THEN 1 ELSE 0 END) AS unqualified,
                SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END) AS failed,
                COALESCE(SUM(CASE WHEN status IN ('succeeded','unqualified') THEN dist_km ELSE 0 END), 0) AS total_km,
                COALESCE(SUM(CASE WHEN qualified = 1 THEN dist_km ELSE 0 END), 0) AS qualified_km,
                AVG(CASE WHEN qualified = 1 THEN pace END) AS avg_pace
                FROM runs""").fetchone()
            today = datetime.now().strftime("%Y-%m-%d")
            today_qualified = db.execute(
                "SELECT COUNT(*) FROM runs WHERE local_date = ? AND qualified = 1", (today,)).fetchone()[0]
        total = int(row["total"] or 0)
        qualified = int(row["qualified"] or 0)
        return {
            "total": total, "qualified": qualified,
            "unqualified": int(row["unqualified"] or 0),
            "failed": int(row["failed"] or 0),
            "passRate": round(qualified / total * 100, 1) if total else 0.0,
            "totalKm": round(float(row["total_km"] or 0), 2),
            "qualifiedKm": round(float(row["qualified_km"] or 0), 2),
            "avgPace": round(float(row["avg_pace"]), 2) if row["avg_pace"] is not None else None,
            "todayQualified": int(today_qualified),
        }

    def qualified_on(self, date_text: str) -> int:
        with self._lock, self._db() as db:
            return int(db.execute(
                "SELECT COUNT(*) FROM runs WHERE local_date = ? AND qualified = 1",
                (date_text,)).fetchone()[0])

    @staticmethod
    def _public(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"], "date": row["local_date"],
            "startedAt": row["started_at"], "finishedAt": row["finished_at"],
            "status": row["status"], "qualified": None if row["qualified"] is None else bool(row["qualified"]),
            "message": row["message"], "errorCode": row["error_code"],
            "planId": row["plan_id"], "recordId": row["record_id"],
            "account": row["account"], "taskName": row["task_name"], "gender": row["gender"],
            "distanceKm": row["dist_km"], "durationS": row["duration_s"], "pace": row["pace"],
            "marks": row["marks"], "nPoints": row["n_points"], "route": row["route"],
            "settings": json.loads(row["settings_json"]) if row["settings_json"] else None,
        }

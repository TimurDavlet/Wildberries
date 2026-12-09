from __future__ import annotations

import sqlite3
import threading
from pathlib import Path
from typing import Any

from .models import ItemState, RunSummary, iso_utc

_SCHEMA = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    status TEXT NOT NULL,
    source TEXT NOT NULL,
    total INTEGER NOT NULL DEFAULT 0,
    updated INTEGER NOT NULL DEFAULT 0,
    failed INTEGER NOT NULL DEFAULT 0,
    pending INTEGER NOT NULL DEFAULT 0,
    error TEXT,
    warehouse_id INTEGER
);

CREATE TABLE IF NOT EXISTS item_states (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
    item_key TEXT NOT NULL,
    barcode TEXT NOT NULL,
    chrt_id INTEGER,
    desired_amount INTEGER,
    status TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    last_status_code INTEGER,
    last_error TEXT,
    updated_at TEXT NOT NULL,
    UNIQUE(run_id, item_key)
);

CREATE INDEX IF NOT EXISTS idx_item_states_run_id ON item_states(run_id);
CREATE INDEX IF NOT EXISTS idx_item_states_chrt_id ON item_states(chrt_id);
"""


class Repository:
    def __init__(self, path: Path, *, history_limit: int = 100) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.history_limit = history_limit
        self._lock = threading.RLock()
        self._connection = sqlite3.connect(
            self.path,
            check_same_thread=False,
            timeout=30,
        )
        self._connection.row_factory = sqlite3.Row
        with self._lock, self._connection:
            self._connection.execute("PRAGMA journal_mode = WAL")
            self._connection.execute("PRAGMA foreign_keys = ON")
            self._connection.executescript(_SCHEMA)
        self.mark_interrupted()

    def close(self) -> None:
        with self._lock:
            self._connection.close()

    def mark_interrupted(self) -> int:
        now = iso_utc()
        with self._lock, self._connection:
            running = self._connection.execute(
                "SELECT run_id FROM runs WHERE status = 'running'"
            ).fetchall()
            run_ids = [row["run_id"] for row in running]
            self._connection.execute(
                """
                UPDATE runs
                SET status = 'interrupted', finished_at = ?,
                    error = 'Процесс остановлен до завершения прохода'
                WHERE status = 'running'
                """,
                (now,),
            )
            self._connection.executemany(
                """
                UPDATE item_states
                SET status = 'failed',
                    last_error = 'Процесс остановлен до завершения операции',
                    updated_at = ?
                WHERE run_id = ? AND status = 'pending'
                """,
                [(now, run_id) for run_id in run_ids],
            )
            for run_id in run_ids:
                self._recount(run_id)
        return len(run_ids)

    def start_run(self, summary: RunSummary) -> None:
        with self._lock, self._connection:
            self._connection.execute(
                """
                INSERT INTO runs (
                    run_id, started_at, finished_at, status, source, total,
                    updated, failed, pending, error, warehouse_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    summary.run_id,
                    summary.started_at,
                    summary.finished_at,
                    summary.status,
                    summary.source,
                    summary.total,
                    summary.updated,
                    summary.failed,
                    summary.pending,
                    summary.error,
                    summary.warehouse_id,
                ),
            )

    def set_warehouse(self, run_id: str, warehouse_id: int) -> None:
        with self._lock, self._connection:
            self._connection.execute(
                "UPDATE runs SET warehouse_id = ? WHERE run_id = ?",
                (warehouse_id, run_id),
            )

    def add_items(self, run_id: str, items: list[ItemState]) -> None:
        now = iso_utc()
        with self._lock, self._connection:
            self._connection.executemany(
                """
                INSERT INTO item_states (
                    run_id, item_key, barcode, chrt_id, desired_amount, status,
                    attempts, last_status_code, last_error, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        run_id,
                        item.item_key,
                        item.barcode,
                        item.chrt_id,
                        item.desired_amount,
                        item.status,
                        item.attempts,
                        item.last_status_code,
                        item.last_error,
                        now,
                    )
                    for item in items
                ],
            )
            self._recount(run_id)

    def update_item(
        self,
        run_id: str,
        item_key: str,
        *,
        desired_amount: int | None = None,
        status: str | None = None,
        attempts: int | None = None,
        last_status_code: int | None = None,
        last_error: str | None = None,
    ) -> None:
        assignments = ["updated_at = ?"]
        values: list[Any] = [iso_utc()]
        for column, value in (
            ("desired_amount", desired_amount),
            ("status", status),
            ("attempts", attempts),
            ("last_status_code", last_status_code),
            ("last_error", last_error),
        ):
            if value is not None:
                assignments.append(f"{column} = ?")
                values.append(value)
        if last_error is None and status == "success":
            assignments.append("last_error = NULL")
        if last_status_code is None and status == "success":
            assignments.append("last_status_code = 204")
        elif last_status_code is None and last_error is not None:
            assignments.append("last_status_code = NULL")
        values.extend((run_id, item_key))
        with self._lock, self._connection:
            self._connection.execute(
                f"UPDATE item_states SET {', '.join(assignments)} "
                "WHERE run_id = ? AND item_key = ?",
                values,
            )
            self._recount(run_id)

    def finish_run(self, run_id: str, *, error: str | None = None) -> dict[str, Any]:
        with self._lock, self._connection:
            self._recount(run_id)
            row = self._connection.execute(
                "SELECT source, total, updated, failed, pending FROM runs WHERE run_id = ?",
                (run_id,),
            ).fetchone()
            if row is None:
                raise KeyError(run_id)
            if error is not None or row["source"] == "invalid":
                status = "error"
            elif row["failed"] or row["pending"]:
                status = "partial"
            else:
                status = "success"
            self._connection.execute(
                """
                UPDATE runs
                SET status = ?, finished_at = ?, error = ? WHERE run_id = ?
                """,
                (status, iso_utc(), error, run_id),
            )
            self._prune()
        result = self.get_run(run_id)
        assert result is not None
        return result

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._connection.execute(
                "SELECT * FROM runs WHERE run_id = ?", (run_id,)
            ).fetchone()
        return dict(row) if row is not None else None

    def get_last_run(self) -> dict[str, Any] | None:
        with self._lock:
            row = self._connection.execute(
                "SELECT * FROM runs ORDER BY started_at DESC, rowid DESC LIMIT 1"
            ).fetchone()
        return dict(row) if row is not None else None

    def get_items(self, run_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._connection.execute(
                """
                SELECT item_key, barcode, chrt_id, desired_amount, status, attempts,
                       last_status_code, last_error, updated_at
                FROM item_states WHERE run_id = ? ORDER BY id
                """,
                (run_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    def _recount(self, run_id: str) -> None:
        self._connection.execute(
            """
            UPDATE runs SET
                total = (SELECT COUNT(*) FROM item_states WHERE run_id = ?),
                updated = (SELECT COUNT(*) FROM item_states
                           WHERE run_id = ? AND status = 'success'),
                failed = (SELECT COUNT(*) FROM item_states
                          WHERE run_id = ? AND status = 'failed'),
                pending = (SELECT COUNT(*) FROM item_states
                           WHERE run_id = ? AND status = 'pending')
            WHERE run_id = ?
            """,
            (run_id, run_id, run_id, run_id, run_id),
        )

    def _prune(self) -> None:
        rows = self._connection.execute(
            "SELECT run_id FROM runs ORDER BY started_at DESC, rowid DESC"
        ).fetchall()
        obsolete = [row["run_id"] for row in rows[self.history_limit :]]
        self._connection.executemany(
            "DELETE FROM runs WHERE run_id = ? AND status != 'running'",
            [(run_id,) for run_id in obsolete],
        )

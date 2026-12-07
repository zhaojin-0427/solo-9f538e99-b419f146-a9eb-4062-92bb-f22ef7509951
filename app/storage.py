"""SQLite 存单存储。

四张表：
* ``jobs``             一排板的工单（规格快照、原最优最少揭板数 C*、状态）
* ``job_boards``       工单内的板件（含旧板元数据）
* ``fixed_placements`` 已受理固定的板位记录（唯一约束：一位一板、一板一位）
* ``reports``          工人每次报板的审计记录（accepted / rejected / duplicate）

并发策略：
* 每个请求使用独立连接；
* ``PRAGMA journal_mode=WAL`` + ``busy_timeout``；
* 报板入账在进程内 ``threading.Lock`` 与 SQLite ``BEGIN IMMEDIATE`` 双保险下串行化，
  并对 ``database is locked`` 做有限重试，保证两端同时报板时不会写坏记录、
  也不会出现同一板位/板号被固定两次。
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

DEFAULT_DB_PATH = os.environ.get("BOOTH_DB_PATH", "data/booth.db")

_SCHEMA = """
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS jobs (
    id                TEXT PRIMARY KEY,
    created_at        TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    updated_at        TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    n_positions       INTEGER NOT NULL,
    start_pattern     TEXT NOT NULL,
    end_pattern       TEXT NOT NULL,
    min_removals      INTEGER,
    status            TEXT NOT NULL,                 -- feasible / infeasible
    reason            TEXT,
    spec_json         TEXT NOT NULL,
    initial_plan_json TEXT
);

CREATE TABLE IF NOT EXISTS job_boards (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id               TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    board_id             TEXT NOT NULL,
    pattern_a            TEXT NOT NULL,
    pattern_b            TEXT NOT NULL,
    is_old               INTEGER NOT NULL DEFAULT 0,
    original_position    INTEGER,
    original_orientation TEXT,
    removable            INTEGER,                     -- NULL=新板；0/1=旧板能否揭下
    ord                  INTEGER NOT NULL DEFAULT 0,
    UNIQUE(job_id, board_id)
);

CREATE TABLE IF NOT EXISTS fixed_placements (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id      TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    position    INTEGER NOT NULL,
    board_id    TEXT NOT NULL,
    orientation TEXT NOT NULL,
    reporter    TEXT,
    report_id   INTEGER,
    created_at  TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    UNIQUE(job_id, position),
    UNIQUE(job_id, board_id)
);

CREATE TABLE IF NOT EXISTS reports (
    id                        INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id                    TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    position                  INTEGER NOT NULL,
    board_id                  TEXT NOT NULL,
    orientation               TEXT NOT NULL,
    reporter                  TEXT,
    status                    TEXT NOT NULL,          -- accepted / rejected / duplicate
    reason                    TEXT,
    constrained_min_removals  INTEGER,
    created_at                TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);

CREATE INDEX IF NOT EXISTS idx_job_boards_job ON job_boards(job_id);
CREATE INDEX IF NOT EXISTS idx_fixed_job ON fixed_placements(job_id);
CREATE INDEX IF NOT EXISTS idx_reports_job ON reports(job_id);
"""


def new_job_id() -> str:
    return "job-" + uuid.uuid4().hex[:12]


class Storage:
    def __init__(self, db_path: str = DEFAULT_DB_PATH):
        self.db_path = db_path
        self._write_lock = threading.Lock()
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self.init_schema()

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=20.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=20000")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    def init_schema(self) -> None:
        conn = self.connect()
        try:
            conn.executescript(_SCHEMA)
        finally:
            conn.close()

    @contextmanager
    def immediate_transaction(self, *, retries: int = 6) -> Iterator[sqlite3.Connection]:
        """串行化的立即写事务；遇到锁冲突重试。异常时回滚。"""
        with self._write_lock:
            last_exc: Exception | None = None
            for attempt in range(retries):
                conn = self.connect()
                try:
                    conn.execute("BEGIN IMMEDIATE")
                    yield conn
                    conn.execute("COMMIT")
                    return
                except sqlite3.OperationalError as exc:  # database is locked
                    last_exc = exc
                    try:
                        conn.execute("ROLLBACK")
                    except sqlite3.Error:
                        pass
                    if "locked" not in str(exc).lower() or attempt == retries - 1:
                        raise
                    time.sleep(0.03 * (attempt + 1))
                except Exception:
                    try:
                        conn.execute("ROLLBACK")
                    except sqlite3.Error:
                        pass
                    raise
                finally:
                    conn.close()
            if last_exc is not None:  # pragma: no cover
                raise last_exc

    # ---- 工单 -------------------------------------------------------------

    def create_job(
        self,
        *,
        job_id: str,
        n_positions: int,
        start_pattern: str,
        end_pattern: str,
        min_removals: int | None,
        status: str,
        reason: str | None,
        spec: dict[str, Any],
        initial_plan: list[dict[str, Any]] | None,
        boards: list[dict[str, Any]],
    ) -> None:
        with self.immediate_transaction() as conn:
            conn.execute(
                """INSERT INTO jobs
                   (id, n_positions, start_pattern, end_pattern, min_removals, status, reason,
                    spec_json, initial_plan_json)
                   VALUES (?,?,?,?,?,?,?,?,?)""",
                (
                    job_id, n_positions, start_pattern, end_pattern, min_removals,
                    status, reason, json.dumps(spec, ensure_ascii=False),
                    json.dumps(initial_plan, ensure_ascii=False) if initial_plan is not None else None,
                ),
            )
            for ord_i, b in enumerate(boards):
                conn.execute(
                    """INSERT INTO job_boards
                       (job_id, board_id, pattern_a, pattern_b, is_old,
                        original_position, original_orientation, removable, ord)
                       VALUES (?,?,?,?,?,?,?,?,?)""",
                    (
                        job_id, b["board_id"], b["pattern_a"], b["pattern_b"],
                        1 if b.get("is_old") else 0,
                        b.get("original_position"),
                        b.get("original_orientation"),
                        None if b.get("removable") is None else (1 if b["removable"] else 0),
                        ord_i,
                    ),
                )

    def get_job_row(self, conn: sqlite3.Connection, job_id: str) -> sqlite3.Row | None:
        return conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        conn = self.connect()
        try:
            row = self.get_job_row(conn, job_id)
            if row is None:
                return None
            return self._job_to_dict(conn, row)
        finally:
            conn.close()

    def _job_to_dict(self, conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
        boards = [dict(r) for r in conn.execute(
            "SELECT * FROM job_boards WHERE job_id=? ORDER BY ord, id", (row["id"],)
        )]
        fixed = [dict(r) for r in conn.execute(
            "SELECT * FROM fixed_placements WHERE job_id=? ORDER BY position, id", (row["id"],)
        )]
        reports = [dict(r) for r in conn.execute(
            "SELECT * FROM reports WHERE job_id=? ORDER BY id DESC", (row["id"],)
        )]
        return {
            "id": row["id"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "positions": row["n_positions"],
            "start_pattern": row["start_pattern"],
            "end_pattern": row["end_pattern"],
            "min_removals": row["min_removals"],
            "status": row["status"],
            "reason": row["reason"],
            "spec": json.loads(row["spec_json"]),
            "initial_plan": json.loads(row["initial_plan_json"])
            if row["initial_plan_json"] else None,
            "boards": boards,
            "fixed_placements": fixed,
            "reports": reports,
        }

    def list_jobs(self, limit: int = 100) -> list[dict[str, Any]]:
        conn = self.connect()
        try:
            rows = conn.execute(
                """SELECT j.id, j.created_at, j.n_positions, j.start_pattern, j.end_pattern,
                          j.min_removals, j.status, j.reason,
                          (SELECT COUNT(*) FROM fixed_placements f WHERE f.job_id=j.id) AS fixed_count,
                          (SELECT COUNT(*) FROM job_boards b WHERE b.job_id=j.id) AS board_count
                   FROM jobs j ORDER BY j.id DESC LIMIT ?""",
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    # ---- 报板入账（在调用方的事务内使用下列语句） --------------------------

    def list_fixed(self, conn: sqlite3.Connection, job_id: str) -> list[sqlite3.Row]:
        return list(conn.execute(
            "SELECT * FROM fixed_placements WHERE job_id=? ORDER BY position", (job_id,)
        ))

    def insert_fixed(
        self, conn: sqlite3.Connection, *, job_id: str, position: int,
        board_id: str, orientation: str, reporter: str | None, report_id: int | None,
    ) -> None:
        conn.execute(
            """INSERT INTO fixed_placements
               (job_id, position, board_id, orientation, reporter, report_id)
               VALUES (?,?,?,?,?,?)""",
            (job_id, position, board_id, orientation, reporter, report_id),
        )

    def insert_report(
        self, conn: sqlite3.Connection, *, job_id: str, position: int,
        board_id: str, orientation: str, reporter: str | None, status: str,
        reason: str | None, constrained_min_removals: int | None,
    ) -> int:
        cur = conn.execute(
            """INSERT INTO reports
               (job_id, position, board_id, orientation, reporter, status, reason,
                constrained_min_removals)
               VALUES (?,?,?,?,?,?,?,?)""",
            (job_id, position, board_id, orientation, reporter, status, reason,
             constrained_min_removals),
        )
        return int(cur.lastrowid)

    def touch_job(self, conn: sqlite3.Connection, job_id: str) -> None:
        conn.execute(
            "UPDATE jobs SET updated_at=datetime('now','localtime') WHERE id=?",
            (job_id,),
        )

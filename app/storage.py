"""SQLite 存单存储。

六张表：
* ``jobs``             一排板的工单（规格快照、原最优最少揭板数 C*、状态）
* ``job_boards``       工单内的板件（含旧板元数据）
* ``fixed_placements`` 已受理固定的板位记录（唯一约束：一位一板、一板一位）
* ``reports``          工人每次报板的审计记录（accepted / rejected / duplicate）
* ``clamp_orders``     还夹单：夹具登记快照、未干/登梯板位、目标夹具、出单目标、状态
* ``clamp_order_actions`` 还夹单逐动作回报流水（含幂等键，重报只记一次）

并发策略：
* 每个请求使用独立连接；
* ``PRAGMA journal_mode=WAL`` + ``busy_timeout``；
* 所有写操作在进程内 ``threading.Lock`` 与 SQLite ``BEGIN IMMEDIATE`` 双保险下串行化，
  并对 ``database is locked`` 做有限重试，保证并发回报不会写坏记录、
  同一工单同时只存在一张在办还夹单、同一动作的重报只入账一次。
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

CREATE TABLE IF NOT EXISTS clamp_orders (
    id                  TEXT PRIMARY KEY,
    job_id              TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    target_clamp_id     TEXT NOT NULL,
    objective           TEXT NOT NULL,                 -- total / ladder
    status              TEXT NOT NULL,                 -- open / returned / aborted
    wet_positions_json  TEXT NOT NULL,
    ladder_positions_json TEXT NOT NULL,
    clamps_json         TEXT NOT NULL,                 -- 建单时夹具登记快照
    plan_json           TEXT NOT NULL,                 -- 求解出的逐步清单
    total_actions       INTEGER NOT NULL,
    ladder_actions      INTEGER NOT NULL,
    next_step_no        INTEGER NOT NULL DEFAULT 1,    -- 下一个待回报动作序号
    last_completed_step INTEGER NOT NULL DEFAULT 0,    -- 已完成的最大序号
    reason              TEXT,                          -- 中止原因 / 排不出原因
    created_at          TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    updated_at          TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);

CREATE TABLE IF NOT EXISTS clamp_order_actions (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id      TEXT NOT NULL REFERENCES clamp_orders(id) ON DELETE CASCADE,
    step_no       INTEGER NOT NULL,
    action        TEXT NOT NULL,                       -- 夹 / 卸
    clamp_id      TEXT NOT NULL,
    position      INTEGER,
    ladder        INTEGER NOT NULL DEFAULT 0,
    status        TEXT NOT NULL,                       -- completed / duplicate
    reporter      TEXT,
    idem_key      TEXT NOT NULL,                       -- 幂等键：order_id + step_no
    created_at    TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    UNIQUE(order_id, idem_key)
);

CREATE INDEX IF NOT EXISTS idx_job_boards_job ON job_boards(job_id);
CREATE INDEX IF NOT EXISTS idx_fixed_job ON fixed_placements(job_id);
CREATE INDEX IF NOT EXISTS idx_reports_job ON reports(job_id);
CREATE INDEX IF NOT EXISTS idx_clamp_orders_job ON clamp_orders(job_id);
CREATE INDEX IF NOT EXISTS idx_clamp_actions_order ON clamp_order_actions(order_id);
"""


def new_job_id() -> str:
    return "job-" + uuid.uuid4().hex[:12]


def new_clamp_order_id() -> str:
    return "clamp-" + uuid.uuid4().hex[:12]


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
        clamp_orders = [dict(r) for r in conn.execute(
            "SELECT * FROM clamp_orders WHERE job_id=? ORDER BY created_at DESC, id DESC",
            (row["id"],),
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
            "clamp_orders": clamp_orders,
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

    # ---- 还夹单 -----------------------------------------------------------

    def insert_clamp_order(
        self, conn: sqlite3.Connection, *, order_id: str, job_id: str,
        target_clamp_id: str, objective: str, wet_positions: list[int],
        ladder_positions: list[int], clamps_snapshot: list[dict[str, Any]],
        plan: list[dict[str, Any]], total_actions: int, ladder_actions: int,
    ) -> None:
        conn.execute(
            """INSERT INTO clamp_orders
               (id, job_id, target_clamp_id, objective, status, wet_positions_json,
                ladder_positions_json, clamps_json, plan_json, total_actions,
                ladder_actions, next_step_no, last_completed_step)
               VALUES (?,?,?,?,'open',?,?,?,?,?,?,1,0)""",
            (
                order_id, job_id, target_clamp_id, objective,
                json.dumps(wet_positions, ensure_ascii=False),
                json.dumps(ladder_positions, ensure_ascii=False),
                json.dumps(clamps_snapshot, ensure_ascii=False),
                json.dumps(plan, ensure_ascii=False),
                total_actions, ladder_actions,
            ),
        )

    def get_clamp_order_row(
        self, conn: sqlite3.Connection, order_id: str
    ) -> sqlite3.Row | None:
        return conn.execute(
            "SELECT * FROM clamp_orders WHERE id=?", (order_id,)
        ).fetchone()

    def get_clamp_order(self, order_id: str) -> dict[str, Any] | None:
        conn = self.connect()
        try:
            row = self.get_clamp_order_row(conn, order_id)
            if row is None:
                return None
            return self._clamp_order_to_dict(conn, row)
        finally:
            conn.close()

    def list_clamp_order_rows(
        self, conn: sqlite3.Connection, job_id: str
    ) -> list[sqlite3.Row]:
        return list(conn.execute(
            "SELECT * FROM clamp_orders WHERE job_id=? ORDER BY created_at DESC, id DESC",
            (job_id,),
        ))

    def find_open_clamp_order_row(
        self, conn: sqlite3.Connection, job_id: str
    ) -> sqlite3.Row | None:
        """同一工单同时只允许一张在办（open）还夹单。"""
        return conn.execute(
            "SELECT * FROM clamp_orders WHERE job_id=? AND status='open' LIMIT 1",
            (job_id,),
        ).fetchone()

    def list_clamp_actions(
        self, conn: sqlite3.Connection, order_id: str
    ) -> list[sqlite3.Row]:
        return list(conn.execute(
            "SELECT * FROM clamp_order_actions WHERE order_id=? ORDER BY id",
            (order_id,),
        ))

    def get_clamp_action(
        self, conn: sqlite3.Connection, order_id: str, idem_key: str
    ) -> sqlite3.Row | None:
        return conn.execute(
            "SELECT * FROM clamp_order_actions WHERE order_id=? AND idem_key=?",
            (order_id, idem_key),
        ).fetchone()

    def insert_clamp_action(
        self, conn: sqlite3.Connection, *, order_id: str, step_no: int,
        action: str, clamp_id: str, position: int | None, ladder: bool,
        status: str, reporter: str | None, idem_key: str,
    ) -> int:
        cur = conn.execute(
            """INSERT INTO clamp_order_actions
               (order_id, step_no, action, clamp_id, position, ladder, status,
                reporter, idem_key)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            (order_id, step_no, action, clamp_id, position, 1 if ladder else 0,
             status, reporter, idem_key),
        )
        return int(cur.lastrowid)

    def advance_clamp_order(
        self, conn: sqlite3.Connection, order_id: str, step_no: int,
        new_status: str | None = None,
    ) -> None:
        """推进已完成序号；末步完成时由调用方指定 new_status='returned'。"""
        if new_status is not None:
            conn.execute(
                """UPDATE clamp_orders
                   SET last_completed_step=?, next_step_no=? + 1, status=?,
                       updated_at=datetime('now','localtime')
                   WHERE id=?""",
                (step_no, step_no, new_status, order_id),
            )
        else:
            conn.execute(
                """UPDATE clamp_orders
                   SET last_completed_step=?, next_step_no=? + 1,
                       updated_at=datetime('now','localtime')
                   WHERE id=?""",
                (step_no, step_no, order_id),
            )

    def abort_clamp_order(
        self, conn: sqlite3.Connection, order_id: str, reason: str | None
    ) -> None:
        conn.execute(
            """UPDATE clamp_orders
               SET status='aborted', reason=?, updated_at=datetime('now','localtime')
               WHERE id=?""",
            (reason, order_id),
        )

    def _clamp_order_to_dict(
        self, conn: sqlite3.Connection, row: sqlite3.Row
    ) -> dict[str, Any]:
        actions = [dict(r) for r in self.list_clamp_actions(conn, row["id"])]
        return {
            "id": row["id"],
            "job_id": row["job_id"],
            "target_clamp_id": row["target_clamp_id"],
            "objective": row["objective"],
            "status": row["status"],
            "wet_positions": json.loads(row["wet_positions_json"]),
            "ladder_positions": json.loads(row["ladder_positions_json"]),
            "clamps": json.loads(row["clamps_json"]),
            "plan": json.loads(row["plan_json"]),
            "total_actions": row["total_actions"],
            "ladder_actions": row["ladder_actions"],
            "next_step_no": row["next_step_no"],
            "last_completed_step": row["last_completed_step"],
            "reason": row["reason"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "actions": actions,
        }

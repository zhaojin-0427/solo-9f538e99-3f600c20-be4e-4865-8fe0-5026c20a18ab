"""SQLite 持久层。

关键留痕规则：
- 报告只新增、不删除、不原地改写。重新提交时把该站当前生效报告标记为
  ``superseded``（记录作废原因与新提交 id），新结论另起一行；
- 段、对时点、标记随提交整体快照保存（JSON），保证旧报告能还原当时依据。
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
from datetime import datetime, timezone

from .timeutils import format_utc

SCHEMA = """
CREATE TABLE IF NOT EXISTS stations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    code TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    predicted_start_utc TEXT,
    predicted_end_utc TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS submissions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    station_id INTEGER NOT NULL REFERENCES stations(id),
    payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS reports (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    station_id INTEGER NOT NULL REFERENCES stations(id),
    submission_id INTEGER NOT NULL REFERENCES submissions(id),
    status TEXT NOT NULL CHECK (status IN ('positive', 'negative', 'pending')),
    disappearance_utc TEXT,
    reappearance_utc TEXT,
    reasons_json TEXT NOT NULL,
    gaps_json TEXT NOT NULL,
    report_state TEXT NOT NULL
        CHECK (report_state IN ('active', 'superseded', 'draft')),
    supersede_reason TEXT,
    created_at TEXT NOT NULL,
    superseded_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_reports_station ON reports(station_id);
CREATE INDEX IF NOT EXISTS idx_submissions_station ON submissions(station_id);
"""


def default_db_path() -> str:
    here = os.path.dirname(os.path.abspath(__file__))
    return os.environ.get(
        "OCCULT_DB_PATH", os.path.join(os.path.dirname(here), "data", "occult.db")
    )


def connect(db_path: str | None = None, *, check_same_thread: bool = True) -> sqlite3.Connection:
    path = db_path or default_db_path()
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    conn = sqlite3.connect(path, check_same_thread=check_same_thread)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    # 多 worker / 多连接同时写同一 SQLite 原卷（Docker Compose gunicorn 2
    # workers）时：WAL 让读不阻塞写、写不阻塞读；busy_timeout 让锁等待
    # 在 SQLite 层排队而不是立刻 SQLITE_BUSY。
    try:
        conn.execute("PRAGMA journal_mode = WAL")
    except sqlite3.DatabaseError:
        # 某些只读/特殊文件系统不支持 WAL 附属文件时退回默认回滚日志
        pass
    conn.execute("PRAGMA busy_timeout = 10000")
    return conn


def _is_lock_error(exc: BaseException) -> bool:
    return isinstance(exc, sqlite3.OperationalError) and (
        "locked" in str(exc).lower() or "busy" in str(exc).lower()
    )


def run_write_unit(fn, *, attempts: int = 4):
    """执行一个“要么全部入账、要么全部回滚”的写事务单元。

    ``fn`` 内部完成全部 DML 并在成功时 commit、失败时 rollback 后重抛。
    遇到跨进程短暂锁冲突（database is locked/busy）时整体重试——事务已
    回滚，重跑整个单元是安全的；业务冲突（如 DraftIssueConflict）与其它
    错误立即上抛。
    """
    delay = 0.02
    for attempt in range(attempts):
        try:
            return fn()
        except Exception as exc:  # noqa: BLE001 - 分类后决定重试或上抛
            if not _is_lock_error(exc) or attempt == attempts - 1:
                raise
            time.sleep(delay)
            delay = min(delay * 2, 0.3)


class DraftIssueConflict(Exception):
    """人工换发被拒绝：草稿不存在/已非草稿，或不是本站最新提交的待复核草稿。

    路由层把它转换成 409 与面向汇总员的核对提示；拒绝时不做任何写入。
    """


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    conn.commit()


def _now() -> str:
    return format_utc(datetime.now(timezone.utc))


def create_station(
    conn: sqlite3.Connection,
    code: str,
    name: str,
    predicted_start_utc: str | None = None,
    predicted_end_utc: str | None = None,
) -> int:
    cur = conn.execute(
        "INSERT INTO stations(code, name, predicted_start_utc, predicted_end_utc, "
        "created_at) VALUES (?, ?, ?, ?, ?)",
        (code, name, predicted_start_utc, predicted_end_utc, _now()),
    )
    conn.commit()
    return int(cur.lastrowid)


def update_station_window(
    conn: sqlite3.Connection,
    station_id: int,
    predicted_start_utc: str | None,
    predicted_end_utc: str | None,
) -> None:
    conn.execute(
        "UPDATE stations SET predicted_start_utc = ?, predicted_end_utc = ? WHERE id = ?",
        (predicted_start_utc, predicted_end_utc, station_id),
    )
    conn.commit()


def get_station(conn: sqlite3.Connection, station_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM stations WHERE id = ?", (station_id,)).fetchone()


def list_stations(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return list(conn.execute("SELECT * FROM stations ORDER BY code"))


def latest_submission(conn: sqlite3.Connection, station_id: int) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM submissions WHERE station_id = ? ORDER BY id DESC LIMIT 1",
        (station_id,),
    ).fetchone()


def insert_submission(conn: sqlite3.Connection, station_id: int, payload: dict) -> int:
    cur = conn.execute(
        "INSERT INTO submissions(station_id, payload_json, created_at) VALUES (?, ?, ?)",
        (station_id, json.dumps(payload, ensure_ascii=False, sort_keys=True), _now()),
    )
    return int(cur.lastrowid)


def supersede_active_reports(
    conn: sqlite3.Connection, station_id: int, reason: str, new_submission_id: int
) -> int:
    """作废该站所有 active/draft 报告，返回作废条数。"""
    cur = conn.execute(
        "UPDATE reports SET report_state = 'superseded', supersede_reason = ?, "
        "superseded_at = ? WHERE station_id = ? AND report_state IN ('active', 'draft')",
        (
            f"{reason}（新提交 #{new_submission_id}）",
            _now(),
            station_id,
        ),
    )
    return cur.rowcount


def insert_report(
    conn: sqlite3.Connection,
    station_id: int,
    submission_id: int,
    judgment: dict,
    state: str,
) -> int:
    cur = conn.execute(
        "INSERT INTO reports(station_id, submission_id, status, disappearance_utc, "
        "reappearance_utc, reasons_json, gaps_json, report_state, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            station_id,
            submission_id,
            judgment["status"],
            judgment.get("disappearance_utc"),
            judgment.get("reappearance_utc"),
            json.dumps(judgment["reasons"], ensure_ascii=False),
            json.dumps(judgment["gaps"], ensure_ascii=False),
            state,
            _now(),
        ),
    )
    return int(cur.lastrowid)


def record_correction(
    conn: sqlite3.Connection,
    station_id: int,
    payload: dict,
    judgment: dict,
    mode: str,
) -> dict:
    """一次更正的**唯一入账事务**。

    预测窗同步、提交快照、旧报（active/draft）停用、新报插入四件事必须同时
    提交：任一步失败（含写库异常）整体回滚，已入账资料保持原样。调用方须先
    完成纯计算判定；本函数不做判定。两次重报各自调用本函数，SQLite 按提交
    顺序串行入账，保留两份记录，以最后提交的一次为准。
    """
    if mode not in ("auto", "manual"):
        raise ValueError(f"未知报送模式: {mode!r}")
    report_state = "active" if mode == "auto" else "draft"

    def _attempt() -> dict:
        try:
            # 首个 DML 隐式开启事务（Python sqlite3 默认隔离模式），以下语句共用
            # 同一事务，直到末尾一次 commit。
            conn.execute(
                "UPDATE stations SET predicted_start_utc = ?, predicted_end_utc = ? "
                "WHERE id = ?",
                (
                    payload.get("predicted_start_utc") or None,
                    payload.get("predicted_end_utc") or None,
                    station_id,
                ),
            )
            submission_id = insert_submission(conn, station_id, payload)
            superseded = supersede_active_reports(
                conn,
                station_id,
                reason="更正对时点/重新上报，旧报停用",
                new_submission_id=submission_id,
            )
            report_id = insert_report(
                conn, station_id, submission_id, judgment, report_state
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        return {
            "report_id": report_id,
            "submission_id": submission_id,
            "superseded_count": superseded,
            "report_state": report_state,
        }

    # 跨 worker 短暂写锁冲突时整体重试；任何数据错误仍按失败回滚上抛。
    return run_write_unit(_attempt)


def list_reports(conn: sqlite3.Connection, station_id: int | None = None) -> list[sqlite3.Row]:
    if station_id is None:
        rows = conn.execute(
            "SELECT r.*, s.code AS station_code, s.name AS station_name "
            "FROM reports r JOIN stations s ON s.id = r.station_id "
            "ORDER BY r.id DESC"
        )
    else:
        rows = conn.execute(
            "SELECT r.*, s.code AS station_code, s.name AS station_name "
            "FROM reports r JOIN stations s ON s.id = r.station_id "
            "WHERE r.station_id = ? ORDER BY r.id DESC",
            (station_id,),
        )
    return list(rows)


def get_report(conn: sqlite3.Connection, report_id: int) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT r.*, s.code AS station_code, s.name AS station_name "
        "FROM reports r JOIN stations s ON s.id = r.station_id WHERE r.id = ?",
        (report_id,),
    ).fetchone()


def activate_draft(conn: sqlite3.Connection, report_id: int) -> sqlite3.Row | None:
    """人工复核通过：把 draft 报告转为 active（底层原语，不含最新提交校验）。"""
    row = get_report(conn, report_id)
    if row is None or row["report_state"] != "draft":
        return row
    conn.execute(
        "UPDATE reports SET report_state = 'active' WHERE id = ?", (report_id,)
    )
    conn.commit()
    return get_report(conn, report_id)


def latest_draft_report(
    conn: sqlite3.Connection, station_id: int
) -> sqlite3.Row | None:
    """本站最新一份待复核草稿（按报告 id 倒序）。正常流程每站至多一份。"""
    return conn.execute(
        "SELECT r.*, s.code AS station_code, s.name AS station_name "
        "FROM reports r JOIN stations s ON s.id = r.station_id "
        "WHERE r.station_id = ? AND r.report_state = 'draft' "
        "ORDER BY r.id DESC LIMIT 1",
        (station_id,),
    ).fetchone()


def issue_latest_draft(
    conn: sqlite3.Connection, report_id: int
) -> sqlite3.Row | None:
    """人工换发的唯一入账路径（带并发与最新提交守卫）。

    规则：
    - 报告必须存在且当前为 ``draft``，否则 :class:`DraftIssueConflict`；
    - 草稿所属提交必须是本站**最新提交**，否则拒绝并提示汇总员按最新一次
      报送重新核对（旧草稿即使被旧接口/竞态读到，也不能再换发生效）；
    - 状态翻转用条件更新 ``WHERE id=? AND report_state='draft'``，与后续
      重报的停用操作在 SQLite 写锁下线性化：若重报先入账，本更新命中 0 行，
      整体回滚并返回冲突，绝不会把已停用草稿复活；
    - 换发同时兜底停用同站其它残留 active 报告，保证当前报告唯一。

    成功时一次 commit；跨进程锁冲突整体重试；业务冲突与其它错误回滚后上抛。
    """
    if get_report(conn, report_id) is None:
        return None

    def _attempt() -> sqlite3.Row:
        # 每次重试都重新读取，避免锁等待期间状态已被其它进程推进。
        row = get_report(conn, report_id)
        if row is None:
            raise DraftIssueConflict(f"报告 {report_id} 不存在")
        station_id = row["station_id"]
        latest = latest_submission(conn, station_id)
        latest_id = latest["id"] if latest is not None else None
        if row["report_state"] != "draft":
            if row["report_state"] == "superseded":
                raise DraftIssueConflict(
                    f"报告 #{report_id} 已随更新的重报作废（来自提交 "
                    f"#{row['submission_id']}）；本站最新提交为 #{latest_id}，"
                    "不能换发已停用草稿，请汇总员按最新一次报送重新核对"
                )
            raise DraftIssueConflict(
                f"报告 #{report_id} 当前状态为 {row['report_state']}，"
                "只有待人工复核的草稿可换发"
            )
        if latest is None or row["submission_id"] != latest_id:
            raise DraftIssueConflict(
                f"草稿 #{report_id} 来自提交 #{row['submission_id']}，"
                f"不是本站最新提交 #{latest_id} 的待复核草稿；最新一次报送已另行入账，"
                "请汇总员按最新报送重新核对后再换发"
            )
        try:
            cur = conn.execute(
                "UPDATE reports SET report_state = 'active' "
                "WHERE id = ? AND station_id = ? AND report_state = 'draft'",
                (report_id, station_id),
            )
            if cur.rowcount != 1:
                conn.rollback()
                raise DraftIssueConflict(
                    f"草稿 #{report_id} 在换发入账时已被更新的重报停用，"
                    "请按最新一次报送重新核对"
                )
            # 兜底：正常流程里创建该草稿的更正事务已停用旧生效报告；
            # 这里保证交错/历史异常下换发后本站也只有一份生效报告。
            conn.execute(
                "UPDATE reports SET report_state = 'superseded', "
                "supersede_reason = ?, superseded_at = ? "
                "WHERE station_id = ? AND report_state = 'active' AND id <> ?",
                (
                    f"人工换发草稿 #{report_id}（提交 #{row['submission_id']}），"
                    "原生效报告停用",
                    _now(),
                    station_id,
                    report_id,
                ),
            )
            conn.commit()
        except DraftIssueConflict:
            raise
        except Exception:
            conn.rollback()
            raise
        updated = get_report(conn, report_id)
        assert updated is not None
        return updated

    return run_write_unit(_attempt)


def station_snapshot(
    conn: sqlite3.Connection, station_id: int
) -> tuple[sqlite3.Row | None, sqlite3.Row | None, sqlite3.Row | None,
           sqlite3.Row | None, list[sqlite3.Row]]:
    """在同一个只读事务快照内取站点主档、最近提交、当前生效报告、最新草稿
    与全部报告留痕，保证站点详情的四块内容来自**同一入账时点**。"""
    conn.execute("BEGIN")
    try:
        station = get_station(conn, station_id)
        latest = latest_submission(conn, station_id)
        active = active_report(conn, station_id)
        latest_draft = latest_draft_report(conn, station_id)
        reports = list_reports(conn, station_id)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return station, latest, active, latest_draft, reports


def active_report(conn: sqlite3.Connection, station_id: int) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT r.*, s.code AS station_code, s.name AS station_name "
        "FROM reports r JOIN stations s ON s.id = r.station_id "
        "WHERE r.station_id = ? AND r.report_state = 'active' "
        "ORDER BY r.id DESC LIMIT 1",
        (station_id,),
    ).fetchone()


def report_to_dict(row: sqlite3.Row) -> dict:
    return {
        "id": row["id"],
        "station_id": row["station_id"],
        "station_code": row["station_code"],
        "station_name": row["station_name"],
        "submission_id": row["submission_id"],
        "status": row["status"],
        "disappearance_utc": row["disappearance_utc"],
        "reappearance_utc": row["reappearance_utc"],
        "reasons": json.loads(row["reasons_json"]),
        "gaps": json.loads(row["gaps_json"]),
        "report_state": row["report_state"],
        "supersede_reason": row["supersede_reason"],
        "created_at": row["created_at"],
        "superseded_at": row["superseded_at"],
    }

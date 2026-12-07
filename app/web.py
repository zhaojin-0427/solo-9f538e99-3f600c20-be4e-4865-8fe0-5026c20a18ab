"""框架无关的 HTTP 路由与处理器。

处理器只依赖一个 :class:`Context`，返回 ``(状态码, payload)``。
Flask（生产/演示）和 wsgiref（本机无 Flask 时的冒烟服务）各自做薄适配，
保证业务路由在两种容器下行为一致。
"""

from __future__ import annotations

import json
import sqlite3
import threading
from dataclasses import dataclass, field

from . import db
from .judge import judge_station


class HttpError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


@dataclass
class Context:
    conn: sqlite3.Connection
    method: str
    path: str
    query: dict = field(default_factory=dict)
    body: object = None


# 进程内串行化同一套路由的处理：本应用（Flask 适配层与 wsgiref 冒烟服务）
# 都复用一条长连接，交错重报/换发在线程内并发进入时，各处理器的“一个入账
# 事务”不会在语句层面互相穿插。跨进程（gunicorn 多 worker）则由 SQLite
# 事务、busy_timeout 与条件更新保证线性化。
_DISPATCH_LOCK = threading.RLock()


# ---------------------------------------------------------------- 辅助

def _require_dict(body, name="请求体") -> dict:
    if not isinstance(body, dict):
        raise HttpError(400, f"{name}必须是 JSON 对象")
    return body


def _station_or_404(conn: sqlite3.Connection, station_id: int):
    row = db.get_station(conn, station_id)
    if row is None:
        raise HttpError(404, f"站点 {station_id} 不存在")
    return row


def _station_summary(
    conn: sqlite3.Connection,
    row: sqlite3.Row,
    *,
    latest: sqlite3.Row | None = None,
    active: sqlite3.Row | None = None,
    latest_draft: sqlite3.Row | None = None,
) -> dict:
    if active is None:
        active = db.active_report(conn, row["id"])
    if latest is None:
        latest = db.latest_submission(conn, row["id"])
    if latest_draft is None:
        latest_draft = db.latest_draft_report(conn, row["id"])
    return {
        "id": row["id"],
        "code": row["code"],
        "name": row["name"],
        "predicted_start_utc": row["predicted_start_utc"],
        "predicted_end_utc": row["predicted_end_utc"],
        "latest_submission_id": latest["id"] if latest else None,
        "active_report": db.report_to_dict(active) if active else None,
        "latest_draft_report": (
            db.report_to_dict(latest_draft) if latest_draft else None
        ),
    }


# ---------------------------------------------------------------- 处理器

def health(ctx: Context):
    return 200, {"status": "ok"}


def list_stations(ctx: Context):
    rows = db.list_stations(ctx.conn)
    return 200, {"stations": [_station_summary(ctx.conn, r) for r in rows]}


def station_detail(ctx: Context, station_id: int):
    row = _station_or_404(ctx.conn, station_id)
    # 预测窗 / 最近提交 / 当前报告 / 最新草稿 / 历史留痕取同一快照事务，
    # 杜绝“窗口来自后一次重报、生效报告来自前一次重报”的跨入账点拼装。
    station_row, latest, active, latest_draft, reports = db.station_snapshot(
        ctx.conn, station_id
    )
    summary = _station_summary(
        ctx.conn,
        station_row or row,
        latest=latest,
        active=active,
        latest_draft=latest_draft,
    )
    return 200, {
        "station": summary,
        "latest_submission": (
            {
                "id": latest["id"],
                "created_at": latest["created_at"],
                "payload": json.loads(latest["payload_json"]),
            }
            if latest
            else None
        ),
        "reports": [db.report_to_dict(r) for r in reports],
        "snapshot": {
            "submission_id": latest["id"] if latest else None,
            "recorded_at": latest["created_at"] if latest else None,
            "consistent": True,
            "note": "预测窗、最近提交、当前报告与历史状态来自同一入账时点",
        },
    }


def create_station(ctx: Context):
    body = _require_dict(ctx.body)
    code = str(body.get("code", "")).strip()
    name = str(body.get("name", "")).strip()
    if not code or not name:
        raise HttpError(400, "code 与 name 均不能为空")
    try:
        station_id = db.create_station(
            ctx.conn,
            code,
            name,
            body.get("predicted_start_utc") or None,
            body.get("predicted_end_utc") or None,
        )
    except sqlite3.IntegrityError as exc:
        raise HttpError(409, f"站点代号 {code} 已存在") from exc
    return 201, {"station_id": station_id}


def submit(ctx: Context, station_id: int):
    _station_or_404(ctx.conn, station_id)
    body = _require_dict(ctx.body)
    mode = body.get("mode", "auto")
    if mode not in ("auto", "manual"):
        raise HttpError(400, "mode 只能是 auto（直接重判换发）或 manual（转人工复核）")
    payload = body.get("data")
    if not isinstance(payload, dict):
        raise HttpError(400, "缺少 data 对象（段、对时点、标记等上报内容）")
    segments = payload.get("segments")
    if not isinstance(segments, list):
        raise HttpError(400, "data.segments 必须是数组")

    # 判定是纯计算，先于任何写库：阳性/阴性/待核都只是结论，待核照常入账。
    # 不允许在判定前单独提交预测窗（旧实现的窗口早提交会在写库失败/交错时
    # 留下与报告不一致的窗口）。
    judgment = judge_station(payload).to_dict()

    # 预测窗、提交快照、旧报停用、新报在 db.record_correction 内同一事务入账；
    # 失败时该函数已回滚，这里转成统一 500，已入账资料不受影响。
    try:
        recorded = db.record_correction(
            ctx.conn, station_id, payload, judgment, mode
        )
    except Exception as exc:
        raise HttpError(
            500,
            "更正入账失败：预测窗、提交快照、新报与旧报停用已整体回滚，"
            f"已有入账资料未改动（{exc}）",
        ) from exc

    report_id = recorded["report_id"]
    return 201, {
        "report_id": report_id,
        "submission_id": recorded["submission_id"],
        "superseded_count": recorded["superseded_count"],
        "report_state": recorded["report_state"],
        "judgment": judgment,
        "report": db.report_to_dict(db.get_report(ctx.conn, report_id)),
    }


def seed_demo(ctx: Context):
    from .seed import seed

    body = ctx.body if isinstance(ctx.body, dict) else {}
    result = seed(ctx.conn, reset=bool(body.get("reset")))
    return 201, result


def list_reports(ctx: Context):
    station_id = ctx.query.get("station_id")
    if station_id is not None:
        try:
            station_id = int(station_id)
        except ValueError as exc:
            raise HttpError(400, "station_id 必须是整数") from exc
        _station_or_404(ctx.conn, station_id)
    rows = db.list_reports(ctx.conn, station_id)
    return 200, {"reports": [db.report_to_dict(r) for r in rows]}


def report_detail(ctx: Context, report_id: int):
    row = db.get_report(ctx.conn, report_id)
    if row is None:
        raise HttpError(404, f"报告 {report_id} 不存在")
    return 200, {"report": db.report_to_dict(row)}


def issue_draft(ctx: Context, report_id: int):
    try:
        updated = db.issue_latest_draft(ctx.conn, report_id)
    except db.DraftIssueConflict as exc:
        # 非草稿、或不是本站最新提交的草稿、或换发瞬间已被重报停用：
        # 退回该份并提示汇总员按最新报送重新核对。
        raise HttpError(409, str(exc)) from exc
    if updated is None:
        raise HttpError(404, f"报告 {report_id} 不存在")
    return 200, {"report": db.report_to_dict(updated)}


# ---------------------------------------------------------------- 路由表

# (method, path 模板, handler, 参数名列表)
ROUTES = [
    ("GET", "/api/health", health, []),
    ("GET", "/api/stations", list_stations, []),
    ("POST", "/api/stations", create_station, []),
    ("POST", "/api/seed", seed_demo, []),
    ("GET", "/api/stations/<station_id>", station_detail, ["station_id"]),
    ("POST", "/api/stations/<station_id>/submissions", submit, ["station_id"]),
    ("GET", "/api/reports", list_reports, []),
    ("GET", "/api/reports/<report_id>", report_detail, ["report_id"]),
    ("POST", "/api/reports/<report_id>/issue", issue_draft, ["report_id"]),
]


def _match(method: str, path: str):
    for m, template, handler, param_names in ROUTES:
        if m != method:
            continue
        t_parts = [p for p in template.strip("/").split("/") if p]
        p_parts = [p for p in path.strip("/").split("/") if p]
        if len(t_parts) != len(p_parts):
            continue
        params: dict = {}
        matched = True
        for tp, pp in zip(t_parts, p_parts):
            if tp.startswith("<") and tp.endswith(">"):
                name = tp[1:-1]
                if name in ("station_id", "report_id"):
                    try:
                        params[name] = int(pp)
                    except ValueError:
                        matched = False
                        break
                else:
                    params[name] = pp
            elif tp != pp:
                matched = False
                break
        if matched:
            return handler, params
    return None, None


def dispatch(
    conn: sqlite3.Connection,
    method: str,
    path: str,
    query: dict | None = None,
    body: object = None,
):
    """统一入口，返回 (status, payload_dict)。"""
    handler, params = _match(method, path)
    if handler is None:
        return 404, {"error": f"无此路由: {method} {path}"}
    ctx = Context(conn=conn, method=method, path=path, query=query or {}, body=body)
    with _DISPATCH_LOCK:
        try:
            return handler(ctx, **params)
        except HttpError as exc:
            # 共享长连接上的失败写语句可能遗留打开的事务/写锁（如重复代号
            # 触发 IntegrityError）；统一回滚，保证错误请求不污染后续请求
            # 与其它进程的写入。已自行回滚的事务再 rollback 是空操作。
            conn.rollback()
            return exc.status, {"error": exc.message}
        except Exception as exc:  # 兜底：任何未预期错误都返回 JSON 500
            conn.rollback()
            return 500, {"error": f"服务器内部错误: {exc}"}

"""北岭站事故回归：交错重报、写库失败原子性、人工换发最新草稿守卫、
详情同一入账时点、待核照常报送与站间隔离。

这些用例直接走 ``web.dispatch``（与 Flask / wsgiref 两个入口共用路由），
并包含真实 socket 的 HTTP 复测。
"""

import json
import os
import sqlite3
import tempfile
import threading
import unittest
from http.client import HTTPConnection
from wsgiref.simple_server import make_server

from app import db, web
from app.seed import seed
from tools.smoke_server import make_application

WIN_1156_S = "2026-12-08T11:56:00Z"
WIN_1156_E = "2026-12-08T12:11:00Z"
WIN_1205_S = "2026-12-08T12:05:00Z"
WIN_1205_E = "2026-12-08T12:20:00Z"
WIN_INIT_S = "2026-12-08T11:55:00Z"
WIN_INIT_E = "2026-12-08T12:10:00Z"


def positive_payload(win_s, win_e, dis_cam="12:01:11", rep_cam="12:04:44"):
    """对时偏差恒定 -60 秒、斜率 1：相机时刻减 60 秒即 UTC，
    标记与录像区间都在对时覆盖（11:50~12:20 相机）之内。"""
    return {
        "predicted_start_utc": win_s,
        "predicted_end_utc": win_e,
        "no_disappearance": False,
        "segments": [
            {
                "name": "主机全程段",
                "calibrations": [
                    {"camera": "11:50:00", "utc": "2026-12-08T11:49:00Z"},
                    {"camera": "12:20:00", "utc": "2026-12-08T12:19:00Z"},
                ],
                "valid_intervals": [
                    {"camera_start": "11:55:30", "camera_end": "12:19:30"}
                ],
                "marks": [
                    {"kind": "disappearance", "camera_time": dis_cam},
                    {"kind": "reappearance", "camera_time": rep_cam},
                ],
            }
        ],
    }


P_INIT = positive_payload(WIN_INIT_S, WIN_INIT_E, "12:03:11", "12:06:44")
P_1156 = positive_payload(WIN_1156_S, WIN_1156_E)
P_1205 = positive_payload(WIN_1205_S, WIN_1205_E, "12:07:11", "12:10:44")


class _Fixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.conn = db.connect(
            os.path.join(self.tmp.name, "regress.db"), check_same_thread=False
        )
        db.init_db(self.conn)
        self.sid = db.create_station(
            self.conn, "S1", "北岭站", WIN_INIT_S, WIN_INIT_E
        )
        st, body = self.call(
            "POST", f"/api/stations/{self.sid}/submissions",
            {"mode": "auto", "data": P_INIT},
        )
        self.assertEqual(st, 201, body)
        self.initial_report_id = body["report_id"]

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def call(self, method, path, body=None, query=None):
        return web.dispatch(self.conn, method, path, query=query, body=body)

    def detail(self):
        st, data = self.call("GET", f"/api/stations/{self.sid}")
        self.assertEqual(st, 200, data)
        return data

    def assert_same_ledger_point(self, data, expected_window_start=None):
        """预测窗、最近提交快照窗、当前生效报告所属提交窗必须一致，
        且生效报告就是最近一次提交的报告、全站至多一份 active。"""
        station = data["station"]
        latest = data["latest_submission"]
        active = station["active_report"]
        self.assertIsNotNone(latest)
        latest_window = latest["payload"]["predicted_start_utc"]
        self.assertEqual(station["predicted_start_utc"], latest_window)
        self.assertEqual(data["snapshot"]["submission_id"], latest["id"])
        if active is not None:
            active_sub = self.conn.execute(
                "SELECT payload_json FROM submissions WHERE id = ?",
                (active["submission_id"],),
            ).fetchone()
            active_window = json.loads(active_sub["payload_json"])[
                "predicted_start_utc"
            ]
            self.assertEqual(active_window, station["predicted_start_utc"])
            self.assertEqual(active["submission_id"], latest["id"])
            n_active = self.conn.execute(
                "SELECT COUNT(*) AS c FROM reports WHERE station_id = ? "
                "AND report_state = 'active'",
                (self.sid,),
            ).fetchone()["c"]
            self.assertEqual(n_active, 1)
        if expected_window_start is not None:
            self.assertEqual(station["predicted_start_utc"], expected_window_start)


class InterleavedResubmissionTest(_Fixture):
    def test_order_1156_then_1205_last_1205_wins_and_detail_aligns(self):
        _, a = self.call(
            "POST", f"/api/stations/{self.sid}/submissions",
            {"mode": "auto", "data": P_1156},
        )
        _, b = self.call(
            "POST", f"/api/stations/{self.sid}/submissions",
            {"mode": "auto", "data": P_1205},
        )
        self.assertEqual(a["judgment"]["status"], "positive")
        self.assertEqual(b["judgment"]["status"], "positive")
        self.assertEqual(
            db.active_report(self.conn, self.sid)["id"], b["report_id"]
        )
        self.assertEqual(
            db.get_report(self.conn, a["report_id"])["report_state"], "superseded"
        )
        # 三份记录（初始 + 两次重报）全部物理保留
        self.assertEqual(len(db.list_reports(self.conn, self.sid)), 3)
        self.assert_same_ledger_point(self.detail(), WIN_1205_S)

    def test_order_1205_then_1156_last_1156_wins_detail_shows_1156(self):
        """事故原样：11:56 的报告最后入账时，详情不得仍显示 12:05。"""
        _, b = self.call(
            "POST", f"/api/stations/{self.sid}/submissions",
            {"mode": "auto", "data": P_1205},
        )
        _, a = self.call(
            "POST", f"/api/stations/{self.sid}/submissions",
            {"mode": "auto", "data": P_1156},
        )
        self.assertEqual(
            db.active_report(self.conn, self.sid)["id"], a["report_id"]
        )
        self.assertEqual(
            db.get_report(self.conn, b["report_id"])["report_state"], "superseded"
        )
        detail = self.detail()
        self.assertEqual(
            detail["station"]["predicted_start_utc"], WIN_1156_S
        )
        self.assertEqual(
            detail["station"]["active_report"]["status"], "positive"
        )
        self.assertEqual(
            detail["station"]["active_report"]["disappearance_utc"],
            "2026-12-08T12:00:11.000Z",  # 12:01:11 相机 - 60s，属 11:56 窗
        )
        self.assert_same_ledger_point(detail, WIN_1156_S)

    def test_concurrent_threads_both_succeed_records_kept_last_wins(self):
        outcomes = {}

        def post(key, payload):
            status, body = self.call(
                "POST", f"/api/stations/{self.sid}/submissions",
                {"mode": "auto", "data": payload},
            )
            outcomes[key] = (status, body)

        t_a = threading.Thread(target=post, args=("A", P_1156))
        t_b = threading.Thread(target=post, args=("B", P_1205))
        t_a.start()
        t_b.start()
        t_a.join(20)
        t_b.join(20)
        self.assertFalse(t_a.is_alive() and t_b.is_alive())
        self.assertEqual(outcomes["A"][0], 201, outcomes.get("A"))
        self.assertEqual(outcomes["B"][0], 201, outcomes.get("B"))
        self.assertEqual(len(db.list_reports(self.conn, self.sid)), 3)
        active = db.active_report(self.conn, self.sid)
        winner_window = (
            WIN_1156_S
            if active["id"] == outcomes["A"][1]["report_id"]
            else WIN_1205_S
        )
        self.assert_same_ledger_point(self.detail(), winner_window)

    def test_detail_snapshot_carries_ledger_marker(self):
        data = self.detail()
        self.assertTrue(data["snapshot"]["consistent"])
        self.assertEqual(
            data["snapshot"]["submission_id"],
            data["latest_submission"]["id"],
        )
        self.assertIn("同一入账时点", data["snapshot"]["note"])


class WriteFailureAtomicityTest(_Fixture):
    def test_failed_correction_changes_nothing_and_retry_works(self):
        win_before = db.get_station(self.conn, self.sid)["predicted_start_utc"]
        subs_before = len(self.conn.execute("SELECT id FROM submissions").fetchall())
        reps_before = len(db.list_reports(self.conn, self.sid))

        def _boom(*_args, **_kwargs):
            raise sqlite3.OperationalError("injected write failure")

        original = db.insert_report
        db.insert_report = _boom
        try:
            status, body = self.call(
                "POST", f"/api/stations/{self.sid}/submissions",
                {"mode": "auto", "data": positive_payload(
                    "2026-12-08T11:56:30Z", "2026-12-08T12:11:30Z"
                )},
            )
        finally:
            db.insert_report = original

        # 路由层把入账失败转成 500 JSON，而不是让进程吞掉/留下半账
        self.assertEqual(status, 500, body)
        self.assertIn("回滚", body["error"])

        self.assertEqual(
            db.get_station(self.conn, self.sid)["predicted_start_utc"], win_before
        )
        self.assertEqual(
            len(self.conn.execute("SELECT id FROM submissions").fetchall()),
            subs_before,
        )
        self.assertEqual(len(db.list_reports(self.conn, self.sid)), reps_before)
        active = db.active_report(self.conn, self.sid)
        self.assertEqual(active["id"], self.initial_report_id)
        self.assertEqual(active["report_state"], "active")
        # 旧报的作废标记也随事务回滚，supersede_reason 不应出现新提交号
        self.assertIsNone(active["superseded_at"])

        # 故障排除后同连接可继续报送
        status, body = self.call(
            "POST", f"/api/stations/{self.sid}/submissions",
            {"mode": "auto", "data": P_1156},
        )
        self.assertEqual(status, 201, body)
        self.assert_same_ledger_point(self.detail(), WIN_1156_S)


class DraftIssueGuardTest(_Fixture):
    def _manual(self, payload):
        status, body = self.call(
            "POST", f"/api/stations/{self.sid}/submissions",
            {"mode": "manual", "data": payload},
        )
        self.assertEqual(status, 201, body)
        self.assertEqual(body["report_state"], "draft")
        return body["report_id"]

    def test_old_draft_after_newer_submission_is_rejected_with_recheck_hint(self):
        d1 = self._manual(P_1156)
        self.assertIsNone(db.active_report(self.conn, self.sid))
        d2 = self._manual(P_1205)
        self.assertEqual(
            db.get_report(self.conn, d1)["report_state"], "superseded"
        )

        status, body = self.call("POST", f"/api/reports/{d1}/issue")
        self.assertEqual(status, 409)
        self.assertIn("最新提交", body["error"])
        self.assertIn("重新核对", body["error"])
        # 已停用草稿绝不能被换发复活
        self.assertEqual(db.get_report(self.conn, d1)["report_state"], "superseded")
        self.assertEqual(db.get_report(self.conn, d2)["report_state"], "draft")

        # 只接受最新提交的草稿
        status, body = self.call("POST", f"/api/reports/{d2}/issue")
        self.assertEqual(status, 200, body)
        self.assertEqual(body["report"]["report_state"], "active")
        self.assert_same_ledger_point(self.detail(), WIN_1205_S)

        # 已生效报告不可重复换发
        status, _ = self.call("POST", f"/api/reports/{d2}/issue")
        self.assertEqual(status, 409)

    def test_issue_missing_report_404(self):
        status, body = self.call("POST", "/api/reports/99999/issue")
        self.assertEqual(status, 404)
        self.assertIn("不存在", body["error"])

    def test_concurrent_issue_old_draft_with_resubmit_never_revives(self):
        d1 = self._manual(P_1156)
        outcome = {}

        def issue():
            outcome["issue"] = self.call("POST", f"/api/reports/{d1}/issue")

        def resubmit():
            outcome["resub"] = self.call(
                "POST", f"/api/stations/{self.sid}/submissions",
                {"mode": "auto", "data": P_1205},
            )

        t_i = threading.Thread(target=issue)
        t_r = threading.Thread(target=resubmit)
        t_i.start()
        t_r.start()
        t_i.join(20)
        t_r.join(20)

        self.assertEqual(outcome["resub"][0], 201)
        new_active_id = outcome["resub"][1]["report_id"]
        self.assertEqual(
            db.active_report(self.conn, self.sid)["id"], new_active_id
        )
        # 无论换发与重报如何线性化，旧草稿都不得保持 active
        self.assertNotEqual(
            db.get_report(self.conn, d1)["report_state"], "active"
        )
        n_active = self.conn.execute(
            "SELECT COUNT(*) AS c FROM reports WHERE station_id = ? "
            "AND report_state = 'active'",
            (self.sid,),
        ).fetchone()["c"]
        self.assertEqual(n_active, 1)
        self.assert_same_ledger_point(self.detail(), WIN_1205_S)


class PendingAndIsolationTest(_Fixture):
    def test_pending_verdict_is_still_recorded_as_active_report(self):
        gapped = json.loads(json.dumps(P_INIT))
        gapped["segments"][0]["valid_intervals"] = [
            {"camera_start": "11:55:30", "camera_end": "12:02:30"},
            {"camera_start": "12:04:00", "camera_end": "12:19:30"},
        ]
        status, body = self.call(
            "POST", f"/api/stations/{self.sid}/submissions",
            {"mode": "auto", "data": gapped},
        )
        self.assertEqual(status, 201, body)
        self.assertEqual(body["judgment"]["status"], "pending")
        self.assertTrue(body["judgment"]["gaps"])
        self.assertEqual(body["report_state"], "active")
        stored = db.get_report(self.conn, body["report_id"])
        self.assertEqual(stored["status"], "pending")
        self.assertEqual(stored["report_state"], "active")

        status, listed = self.call(
            "GET", "/api/reports", query={"station_id": str(self.sid)}
        )
        self.assertEqual(status, 200)
        self.assertTrue(
            any(
                r["id"] == body["report_id"] and r["status"] == "pending"
                for r in listed["reports"]
            )
        )

    def test_other_stations_keep_reporting_and_querying(self):
        seed(self.conn)
        s2 = self.conn.execute(
            "SELECT id FROM stations WHERE code='S2'"
        ).fetchone()["id"]
        s3 = self.conn.execute(
            "SELECT id FROM stations WHERE code='S3'"
        ).fetchone()["id"]
        s3_before = db.active_report(self.conn, s3)["id"]

        status, _ = self.call(
            "POST", f"/api/stations/{self.sid}/submissions",
            {"mode": "auto", "data": P_1156},
        )
        self.assertEqual(status, 201)
        # 北岭（本夹具 S1 代号也是 S1）更正不影响东河/高岭
        self.assertEqual(db.active_report(self.conn, s3)["id"], s3_before)
        status, listing = self.call("GET", "/api/stations")
        self.assertEqual(status, 200)
        by_code = {s["code"]: s for s in listing["stations"]}
        self.assertEqual(by_code["S3"]["active_report"]["status"], "negative")
        self.assertEqual(by_code["S2"]["active_report"]["status"], "pending")
        # 列表摘要带最新草稿字段（ additive ）
        self.assertIn("latest_draft_report", by_code["S1"])


class ErrorTransactionCleanupTest(_Fixture):
    def test_duplicate_code_409_rolls_back_shared_connection(self):
        status, body = self.call(
            "POST", "/api/stations", {"code": "S1", "name": "重复代号"}
        )
        self.assertEqual(status, 409, body)
        # 失败写语句不得在长连接上遗留打开的事务/写锁
        self.assertFalse(self.conn.in_transaction)
        # 同一连接随后的更正照常入账
        status, body = self.call(
            "POST", f"/api/stations/{self.sid}/submissions",
            {"mode": "auto", "data": P_1156},
        )
        self.assertEqual(status, 201, body)
        self.assert_same_ledger_point(self.detail(), WIN_1156_S)

    def test_failed_request_does_not_block_other_connection(self):
        status, _ = self.call(
            "POST", "/api/stations", {"code": "S1", "name": "重复代号"}
        )
        self.assertEqual(status, 409)
        other = db.connect(os.path.join(self.tmp.name, "regress.db"))
        try:
            # 旧实现这里会因前一个连接遗留的写锁等待 busy_timeout 后报 locked
            new_id = db.create_station(other, "S9", "邻站")
            self.assertGreater(new_id, 0)
            self.assertIsNone(db.active_report(other, new_id))
        finally:
            other.close()


class HttpIncidentReplayTest(unittest.TestCase):
    """真实 socket + wsgiref 回放北岭事故与旧草稿换发冲突。"""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.db_path = os.path.join(cls.tmp.name, "http_regress.db")
        cls.conn = db.connect(cls.db_path, check_same_thread=False)
        db.init_db(cls.conn)
        cls.httpd = make_server(
            "127.0.0.1", 0, make_application(cls.conn)
        )
        cls.port = cls.httpd.server_address[1]
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.conn.close()
        cls.tmp.cleanup()

    def _req(self, method, path, body=None):
        conn = HTTPConnection("127.0.0.1", self.port, timeout=5)
        headers = {"Content-Type": "application/json"} if body is not None else {}
        conn.request(
            method, path,
            body=json.dumps(body) if body is not None else None,
            headers=headers,
        )
        resp = conn.getresponse()
        raw = resp.read()
        conn.close()
        return resp.status, json.loads(raw.decode("utf-8"))

    def test_http_replay_interleave_order_and_issue_conflict(self):
        status, created = self._req(
            "POST", "/api/stations",
            {"code": "BL", "name": "北岭站",
             "predicted_start_utc": WIN_INIT_S, "predicted_end_utc": WIN_INIT_E},
        )
        self.assertEqual(status, 201, created)
        sid = created["station_id"]
        status, first = self._req(
            "POST", f"/api/stations/{sid}/submissions",
            {"mode": "auto", "data": P_INIT},
        )
        self.assertEqual(status, 201, first)

        # 先 12:05 重报，再 11:56 重报（事故的最终入账次序）
        self.assertEqual(
            self._req("POST", f"/api/stations/{sid}/submissions",
                      {"mode": "auto", "data": P_1205})[0], 201
        )
        _, last = self._req(
            "POST", f"/api/stations/{sid}/submissions",
            {"mode": "auto", "data": P_1156},
        )
        self.assertEqual(last["judgment"]["status"], "positive")

        status, detail = self._req("GET", f"/api/stations/{sid}")
        self.assertEqual(status, 200)
        self.assertEqual(
            detail["station"]["predicted_start_utc"], WIN_1156_S
        )
        self.assertEqual(
            detail["station"]["active_report"]["id"], last["report_id"]
        )
        self.assertEqual(
            detail["latest_submission"]["payload"]["predicted_start_utc"],
            WIN_1156_S,
        )

        # manual 草稿链：先提交 P_1205 草稿，再提交 P_1156 草稿（最新）。
        # 换发最新的 P_1156 草稿应成功；更早的 P_1205 草稿已被作废，换发必须 409。
        _, draft_1205 = self._req(
            "POST", f"/api/stations/{sid}/submissions",
            {"mode": "manual", "data": P_1205},
        )
        d_1205 = draft_1205["report_id"]
        _, draft_1156 = self._req(
            "POST", f"/api/stations/{sid}/submissions",
            {"mode": "manual", "data": P_1156},
        )
        d_1156 = draft_1156["report_id"]
        status, issued = self._req("POST", f"/api/reports/{d_1156}/issue")
        self.assertEqual(status, 200, issued)
        status, err = self._req("POST", f"/api/reports/{d_1205}/issue")
        self.assertEqual(status, 409, err)
        self.assertIn("重新核对", err["error"])


if __name__ == "__main__":
    unittest.main()

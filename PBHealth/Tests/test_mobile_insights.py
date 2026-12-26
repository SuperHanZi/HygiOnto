"""Read-only paired mobile history, in-memory requests and synthetic reports only."""
import datetime as dt
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "agent"))
import checkins
from operations import paired_handler
from receiver import atomic_save
from test_checkins import sample
from test_private_web import MemoryRequest, WRITE, READ, EVENTS, WEB, basic


class MobileInsights(unittest.TestCase):
    path = "/v1/insights"
    date = "2026-01-03"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        for name, key in (("events.token", EVENTS), ("write.token", WRITE)):
            atomic_save(self.home / name, key.encode())
        self.handler = paired_handler(self.home, "127.0.0.1", 8443, WRITE, READ, EVENTS, WEB)
        self.report = {}
        self.seen = []

        def read(home, day):
            self.seen.append(day)
            return self.report

        self.module = SimpleNamespace(read=read, METRICS={"steps": ("步数", "步")})
        scope = patch.dict(sys.modules, insights=self.module)
        scope.start()
        self.addCleanup(scope.stop)

    def get(self, status=200, *, query="", auth="Bearer " + EVENTS, grant=WRITE, extra="", method="GET"):
        pair = "" if grant is None else "X-PB-Pair-Write: " + grant + "\r\n"
        req = MemoryRequest((f"{method} {self.path}{query} HTTP/1.1\r\nHost: 127.0.0.1:8443\r\n"
                             f"Authorization: {auth}\r\n{pair}{extra}\r\n").encode())
        self.handler(req, ("127.0.0.1", 50000), object())
        head, _, body = req.response.getvalue().partition(b"\r\n\r\n")
        self.assertEqual(int(head.split()[1]), status)
        self.assertIn(b"no-store", head)
        self.assertNotIn(b"Set-Cookie", head)
        self.assertLessEqual(len(body), 65536)
        for secret in [WRITE, READ, WEB, EVENTS, "private-marker"]:
            self.assertNotIn(secret.encode(), head + body)
        if status != 200:
            self.assertEqual(body, b"")
            return
        return json.loads(body)

    def test_dual_live_authorization_before_and_after_read(self):
        for role in ("", "Bearer " + WRITE, "Bearer " + READ, basic()):
            self.get(401, auth=role)
        for value in (None, "", "Bearer " + WRITE, EVENTS, WEB):
            self.get(401, grant=value)
        for extra in ("Authorization: Bearer " + EVENTS, "X-PB-Pair-Write: " + WRITE):
            self.get(401, extra=extra + "\r\n")
        self.assertEqual(self.seen, [])
        for name, key in (("events.token", EVENTS), ("write.token", WRITE)):
            path = self.home / name
            path.unlink()
            self.get(401)
            atomic_save(path, key.encode())
            def revoke(*_):
                atomic_save(path, key.encode())
                return {}
            with patch.object(self.module, "read", revoke):
                self.get(401)
        self.assertEqual(self.seen, [])

    def test_only_strict_dates_default_to_hub_day_and_no_write_route(self):
        for query in ("?", "?date=2026-02-30", "?date=20260103", "?date=2026-01-03&date=2026-01-04",
                      "?zone=UTC", "?date=2026-01-03#x"):
            self.get(400, query=query)
        self.get(404, method="POST")
        self.assertEqual(self.seen, [])
        result = self.get()
        self.assertEqual(result["day"], dt.datetime.now(ZoneInfo("Asia/Shanghai")).date().isoformat())
        self.assertEqual(result["mode"], "unknown")
        self.assertTrue(result["partial"])
        self.assertIsNone(result["updatedAt"])
        self.assertEqual(result["metrics"], [])
        self.assertEqual(len(list(self.home.iterdir())), 2)
        checkins.store(self.home, sample())
        result = self.get(query="?date=" + self.date)
        self.assertEqual(result["mode"], "pending")
        self.assertEqual(result["day"], self.date)
        self.assertEqual(result["zone"], "Asia/Shanghai")

    def test_strip_source_answers_latest_and_unapproved_keys(self):
        row = {"7": dict(days=6, median=50), "30": dict(days=10, median=0),
               "90": dict(days=25, median=123.5), "all": dict(days=210, median=149),
               "today": 654321, "savingKinds": ["private-marker"]}
        self.report = dict(mode="model", updatedAt="2026-01-03T09:00:00.123456+00:00", partial=False,
                           zone="Asia/Tokyo", interpretation="可对照近期和长期变化。", facts=["private-marker"],
                           answer="private-marker", metrics={"steps": row, "private-marker": row})
        result = self.get(query="?date=" + self.date)
        self.assertEqual(result, dict(day=self.date, zone="Asia/Tokyo", partial=False, mode="model",
              updatedAt=self.report["updatedAt"], interpretation=self.report["interpretation"],
              metrics=[dict(key="steps", label="步数", unit="步", windows=[
                  dict(period="7", days=6, median=None), dict(period="30", days=10, median=0),
                  dict(period="90", days=25, median=123.5), dict(period="all", days=210, median=149)])]))
        for mode in ("local", "error", "pending"):
            self.report.update(mode=mode, interpretation="private-marker")
            row["90"]["median"] = float("nan")
            row["all"]["median"] = -1
            result = self.get()
            self.assertEqual(result["mode"], mode)
            self.assertIsNone(result["interpretation"])
            self.assertEqual([i["median"] for i in result["metrics"][0]["windows"]], [None, 0, None, None])

    def test_never_copy_transcript_or_address_into_model_summary(self):
        checkins.store(self.home, sample(text="原始自述不应回传"))
        for unsafe in ("原始自述不应回传", "私网 10.23.45.67", "private-marker"):
            self.report = dict(mode="model", interpretation=unsafe)
            self.assertIsNone(self.get(query="?date=" + self.date)["interpretation"])

    def test_fail_closed_on_cache_error_or_out_of_bounds_response(self):
        with patch.dict(sys.modules, insights=None):
            self.get(503)
        with patch.object(self.module, "read", side_effect=OSError("private-marker")):
            self.get(503)
        self.report = dict(mode="model", interpretation="啊"*30000, metrics={})
        self.get(503)

    def test_plain_day_and_history_keep_legacy_interpretation_role(self):
        plain = dict(headline="最近一周走得比平时多。", explanation="每天约 7,400 步，比平时多 500 步。",
                     nextObservation="看看周末走得怎么样。", methodNote="比较此前一周和长期的完整记录。")
        for mode in ("model", "local", "error", "pending"):
            self.report = dict(plain, mode=mode, interpretation="旧版的解读。")
            for query in ("", "?date=2016-04-05"):
                result = self.get(query=query)
                self.assertEqual({k: result[k] for k in plain}, plain)
                self.assertEqual(result["interpretation"], "旧版的解读。" if mode == "model" else None)
                self.assertEqual(result["mode"], mode)

    def test_unsafe_or_missing_plain_fields_never_break_windows_or_headers(self):
        checkins.store(self.home, sample(text="合成原句不回传"))
        self.report = dict(mode="local", headline="合成原句不回传", explanation="私网 10.20.30.40",
                           nextObservation="private-marker", methodNote="例" * 501)
        self.get(401, grant=READ)
        self.assertFalse(self.seen)
        for invalid in (self.report, dict(mode="local", headline=None, explanation=[], methodNote=42)):
            self.report = invalid
            result = self.get(query="?date=" + self.date)
            self.assertEqual(result["metrics"], [])
            for key in ("headline", "explanation", "nextObservation", "methodNote"):
                self.assertIsNone(result.get(key))

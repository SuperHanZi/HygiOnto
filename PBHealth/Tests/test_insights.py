"""Synthetic history and self-reports only. No real model, microphone or phone."""
import datetime as dt
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "agent"))
import history_store
import insights
from model_provider import ModelError, ModelProvider

NOW = dt.datetime(2026, 1, 3, 9, tzinfo=dt.timezone.utc)
DAY = "2026-01-03"
ZONE = "Asia/Shanghai"
ANSWER = dict(evidence=[0, 1], insight="@0与@1来自不同记录，可在当天结束后一起回看。",
              followUp="观察下一完整日的@1是否延续同样的变化。")
REPLY = json.dumps(ANSWER, ensure_ascii=False)


def sample(offset, value, source="synthetic-origin", partial=False):
    day = (NOW.date() - dt.timedelta(days=offset)).isoformat()
    return dict(date=day, partial=partial, metrics={
        "steps": dict(method="sum", value=value, unit="steps", sources=[source],
                      state="observed" if value is not None else "noData")})


def note(text, revision=1):
    return dict(id="fixture-id", day=DAY, recordedAt=NOW.isoformat(), revision=revision,
                source="voice", timeZone=ZONE, text=text, receivedAt=NOW.isoformat())


class Insights(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.notes = []
        mock = patch.object(insights, "_notes", side_effect=lambda home, day=None: self.notes.copy())
        self.addCleanup(mock.stop)
        mock.start()

    def archive(self, row, zone=ZONE):
        with history_store.database(self.home) as db:
            db.execute("INSERT OR REPLACE INTO days VALUES(?,?,?)", (row["date"], zone, json.dumps(row)))

    def snapshot(self, *rows):
        path = self.home / "snapshot.json"
        path.touch(mode=0o600)
        path.write_text(json.dumps(dict(schemaVersion="0.1", source="HealthKit", timeZone=ZONE,
                                        generatedAt=NOW.isoformat(), days=rows)))

    def read(self):
        return insights.read(self.home, DAY)

    def refresh(self, minutes=0):
        return insights.refresh(self.home, NOW + dt.timedelta(minutes=minutes))

    def test_overlap_real_zero_missing_source_zone_and_late_edit(self):
        for i in range(1, 9):
            self.archive(sample(i, i))
        self.archive(sample(10, 999), "UTC")
        self.archive(sample(31, 999, "other"))
        self.archive(sample(90, 30))
        self.archive(sample(120, 40))
        self.snapshot(sample(2, None), sample(1, 0), sample(0, 999, partial=True))
        self.refresh()
        data = self.read()["metrics"]["steps"]
        self.assertEqual(data["today"], 999)
        self.assertEqual(data["7"], {"days": 6, "median": None})
        self.assertEqual(data["30"], {"days": 7, "median": 5})
        self.assertEqual(data["90"]["days"], 8)
        self.assertEqual(data["all"]["days"], 9)
        self.assertFalse(insights.read(self.home, sample(1, 0)["date"])["partial"])
        with patch.object(insights, "_analyze", side_effect=AssertionError):
            self.assertEqual(self.refresh()["updated"], 0)
        self.archive(sample(3, 500))
        self.refresh()
        self.assertEqual(self.read()["metrics"]["steps"]["30"]["median"], 6)

    def test_empty_invalid_and_storage(self):
        self.assertEqual(self.read(), {})
        self.refresh()
        self.assertEqual(self.read(), {})
        self.archive(sample(1, 0))
        self.snapshot(sample(0, 42, partial=True))
        with history_store.database(self.home) as db:
            db.execute("INSERT INTO days VALUES(?,?,?)", ("2025-12-01", ZONE, "oops"))
        self.assertEqual(self.refresh()["invalid"], 1)
        self.assertEqual(self.read()["metrics"]["steps"]["all"]["days"], 1)
        self.assertIn("未知", "".join(self.read()["trends"]))
        path = self.home / "insights.sqlite3"
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        path.chmod(0o644)
        self.assertEqual(self.read(), {})

    def test_utterances_revision_and_no_arbitrary_text(self):
        self.notes.append(note("午饭吃了半碗饭，下午走了二十分钟，今天有点累，晚上打算早点睡。秘密标识ABC。"))
        self.refresh()
        facts = self.read()["facts"]
        self.assertEqual([f["kind"] for f in facts], ["diet", "activity", "state"])
        self.assertIn("半碗", facts[0]["summary"])
        self.assertNotIn("秘密", json.dumps(facts, ensure_ascii=False))
        self.notes[0] = note("没有喝酒。打算散步。朋友说他喝了咖啡。模型估计我吃了饭。", 2)
        self.assertEqual(self.read(), {})
        self.refresh()
        self.assertEqual(self.read()["facts"], [])
        self.notes[0] = note("我喝了茶，睡了六小时。", 3)
        self.refresh()
        self.assertEqual([f["kind"] for f in self.read()["facts"]], ["diet", "sleep"])
        self.assertFalse(self.read()["metrics"])

    def gateway(self):
        self.notes.append(note("午饭吃了半碗饭。秘密标识ABC"))
        self.snapshot(sample(0, 12345, partial=True))
        self.provider = ModelProvider(self.home)
        self.provider.configure(dict(mode="gateway", endpoint="http://127.0.0.1:3030/v1",
                                     model="fixture", capabilities=["text"]), "fixtureonly")
        mock = patch("model_provider._request", return_value=("fixture", REPLY))
        self.send = mock.start()
        self.addCleanup(mock.stop)

    def test_explicit_activation_private_payload_and_idempotence(self):
        self.gateway()
        self.refresh()
        self.send.assert_not_called()
        insights.enable(self.home)
        self.refresh()
        self.assertEqual(self.read()["mode"], "model")
        self.assertIn("当天结束后一起回看", self.read()["interpretation"])
        self.assertIn("下一完整日", self.read()["interpretation"])
        self.assertNotIn("@", self.read()["interpretation"])
        body = json.loads(self.send.call_args.args[1])
        self.assertEqual(body["max_tokens"], 1536)
        for private in ("秘密", "fixture-id", "12345", ZONE, "synthetic-origin", DAY, "fixtureonly"):
            self.assertNotIn(private, json.dumps(body, ensure_ascii=False))
        self.refresh(70)
        self.send.assert_called_once()
        insights.disable(self.home)
        self.refresh()
        self.assertEqual(self.read()["mode"], "local")
        self.assertIsNone(self.read()["interpretation"])

    def test_late_result_rejected_and_budget(self):
        self.gateway()
        insights.enable(self.home)
        def change(*args):
            self.notes[0] = note("走了一小时", 2)
            return "fixture", REPLY
        self.send.side_effect = change
        self.refresh()
        self.assertEqual(self.read(), {})
        self.send.side_effect = None
        self.refresh(1)
        self.send.assert_called_once()
        for i in range(1, 6):
            self.notes[0] = note(["吃了苹果", "走了一小时", "睡了六小时", "今天有点累", "累，吃了饭"][i-1], i+2)
            self.refresh(i*60)
        self.assertEqual(self.send.call_count, 4)
        self.assertEqual(self.read()["mode"], "pending")

    def test_failure_backoff_and_untrusted_reply(self):
        self.gateway()
        insights.enable(self.home)
        self.send.side_effect = ModelError("network")
        self.refresh()
        self.assertEqual(self.read()["mode"], "error")
        self.notes[0] = note("走了一小时", 2)
        self.refresh(20)
        self.send.assert_called_once()
        self.send.side_effect = None
        self.send.return_value = "fixture", '{"focus":0,"extra":"禁止展示"}'
        self.refresh(61)
        self.assertNotIn("禁止展示", str(self.read()))
        self.assertEqual(self.read()["mode"], "error")
        self.refresh(150)
        self.assertEqual(self.send.call_count, 2)

    def test_cli(self):
        for action in ("status", "refresh", "disable"):
            cmd = [sys.executable, "-I", "-B", insights.__file__, "--home", self.home, action]
            self.assertFalse(json.loads(subprocess.check_output(cmd))["enabled"])

    def test_explicit_probe_https_ca_hostname_and_binding_change(self):
        import ssl
        import threading
        from http.server import ThreadingHTTPServer
        from test_model_switch import Handler

        ca = self.home / "model-ca.pem"
        key = self.home / "fixture-private"
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                        "-keyout", key, "-out", ca, "-days", "1", "-subj", "/CN=localhost",
                        "-addext", "subjectAltName=DNS:localhost"], check=True, capture_output=True)
        ca.chmod(0o600)
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(server.server_close)
        server.status, server.answer, server.calls = 200, REPLY, []
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.load_cert_chain(ca, key)
        server.socket = tls.wrap_socket(server.socket, server_side=True)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        config = dict(mode="gateway", endpoint=f"https://localhost:{server.server_port}/v1",
                      model="fixture", capabilities=["text"])
        provider = ModelProvider(self.home)
        provider.configure(config, "fixtureonly")
        self.assertEqual(insights.probe(self.home), {"probe": "ok"})
        self.assertEqual(server.calls[0][0], "/v1/chat/completions")
        self.assertEqual(server.calls[0][1], "Bearer fixtureonly")
        self.notes.append(note("喝了茶"))
        self.snapshot(sample(0, 42, partial=True))
        insights.enable(self.home)
        self.assertEqual(self.refresh()["result"], "ok")
        self.assertEqual(self.read()["mode"], "model")
        ca.chmod(0o644)
        with self.assertRaisesRegex(ModelError, "private_storage"):
            insights.probe(self.home)
        ca.chmod(0o600)
        provider.configure(dict(config, endpoint=f"https://127.0.0.1:{server.server_port}/v1"))
        self.assertEqual(self.refresh()["result"], "configuration_changed")
        with self.assertRaisesRegex(ModelError, "tls"):
            insights.probe(self.home)
        self.assertEqual(len(server.calls), 2)

    def test_evidence_current_partial_and_comparable_reference(self):
        self.gateway()
        for i in range(1, 103):
            self.archive(sample(i, 1500 if i <= 7 else 1000))
        insights.enable(self.home)
        self.refresh()
        payload = json.loads(self.send.call_args.args[1])
        prompt = payload["messages"][0]["content"][0]["text"]
        self.assertNotIn("12345", prompt)
        self.assertNotIn("半碗", prompt)
        self.assertNotIn("synthetic-origin", prompt)
        evidence = json.loads(prompt.splitlines()[-1])
        self.assertEqual(evidence[0]["label"], "饮食自述")
        self.assertEqual(evidence[1]["valid"], [7, 30, 90, 102])
        self.assertEqual(evidence[1]["relativePct"], [50, 0, 0])
        self.assertEqual(evidence[1]["today"], "已有记录，日未结束")
        self.assertIn("50%", self.read()["interpretation"])
        self.assertEqual(self.read()["evidence"], ["diet", "steps"])
        self.assertIn("T", self.read()["updatedAt"])

    def test_reject_untrusted_model_claims_and_invalid_references(self):
        evidence = [{"label": "饮食自述", "source": "self"}, {"label": "步数", "source": "day"}]
        for bad in [dict(evidence=[1]), dict(evidence=[0, 8]), dict(evidence=[0, 0]),
                    dict(evidence=[False, 1]), dict(evidence=[0, 1, 2]), dict(action="click"),
                    dict(insight="@0是@1变化的原因。"), dict(insight="@0导致@1升高。"),
                    dict(insight="@0与@1提示糖尿病。"), dict(insight="@0和@1有三百卡的差额。"),
                    dict(insight="@0 @1测量了体温。"), dict(insight="@0可与@2比较。"),
                    dict(insight="@0昨天走了300步，@1也是。"), dict(followUp="点击链接修改目标。"),
                    dict(followUp="观察@0，开始服用阿司匹林。"),
                    dict(followUp="观察@1" + "今天" * 100), dict(followUp="观察血糖变化。")]:
            with self.subTest(bad=bad), self.assertRaises(ModelError):
                insights._validate_response(json.dumps(dict(ANSWER, **bad)), evidence)

    def test_same_revision_unchanged_source_skips_input_scan_and_model(self):
        self.gateway()
        insights.enable(self.home)
        self.assertEqual(self.refresh()["result"], "ok")
        with patch.object(insights, "_inputs", side_effect=AssertionError):
            self.assertEqual(self.refresh()["updated"], 0)
        self.send.assert_called_once()
        self.snapshot(sample(0, 12346, partial=True))
        self.assertEqual(self.refresh()["updated"], 1)
        self.assertEqual(self.read()["metrics"]["steps"]["today"], 12346)
        self.send.assert_called_once()

    def test_invalid_archive_keeps_snapshot_and_reports(self):
        path = self.home / "history.sqlite3"
        path.touch(mode=0o600)
        path.write_bytes(b"invalid archive")
        self.snapshot(sample(0, 8, partial=True))
        self.notes.append(note("吃了一个苹果"))
        self.assertEqual(self.refresh()["invalid"], 1)
        self.assertEqual(self.read()["metrics"]["steps"]["today"], 8)
        self.assertEqual(self.read()["facts"][0]["kind"], "diet")
        self.assertEqual(path.read_bytes(), b"invalid archive")

    def test_pause_and_disable_while_waiting_for_model(self):
        self.gateway()
        insights.enable(self.home)
        def pause(*args):
            self.assertEqual(self.refresh()["result"], "busy")
            self.assertEqual(self.read()["mode"], "pending")
            insights.disable(self.home)
            return "fixture", REPLY
        self.send.side_effect = pause
        self.assertEqual(self.refresh()["result"], "superseded")
        self.assertEqual(self.read()["mode"], "local")
        self.assertIsNone(self.read()["interpretation"])
        path = self.home / "operator-mode"
        path.touch(mode=0o600)
        path.write_bytes(b"paused")
        self.assertEqual(self.refresh()["result"], "paused")

    def test_explicit_rejection_can_recover_after_backoff(self):
        self.gateway()
        insights.enable(self.home)
        self.send.side_effect = ModelError("authentication")
        self.assertEqual(self.refresh()["result"], "authentication")
        self.provider.rotate("new-fixture-key")
        self.send.side_effect = None
        self.refresh(10)
        self.send.assert_called_once()
        self.assertEqual(self.refresh(61)["result"], "ok")
        self.assertEqual(self.read()["mode"], "model")
        self.assertEqual(self.send.call_count, 2)

    def test_plain_language_from_existing_cache_is_read_only(self):
        self.gateway()
        self.send.return_value = "fixture", REPLY.replace("[0, 1]", "[0, 2]").replace("@1", "@2")
        for i in range(1, 25):
            row = sample(i, 9056 if i <= 7 else 7553)
            row["metrics"]["sleep_night_window"] = dict(method="asleep_interval_union", unit="min",
                                                        state="observed", value=435 if i<=7 else 421)
            self.archive(row)
        insights.enable(self.home)
        self.refresh()
        dbfile = self.home/"insights.sqlite3"
        with insights._store(self.home) as db:
            raw = db.execute("SELECT report FROM days WHERE day=?", (DAY,)).fetchone()[0]
            stored = json.loads(raw)
        before = dbfile.read_bytes()
        view = self.read()
        self.assertNotIn("headline", stored)
        self.assertEqual(view["interpretation"], stored["interpretation"])
        self.assertEqual(view["evidence"], ["diet","steps"])
        self.assertIn("最近一周", view["headline"])
        self.assertIn("走得比平时多", view["headline"])
        self.assertIn("9,056步", view["explanation"])
        self.assertIn("7,553步", view["explanation"])
        self.assertNotIn("平均", view["explanation"])
        self.assertIn("中位数", view["methodNote"])
        self.assertIn("24天",view["methodNote"])
        self.assertTrue(view["nextObservation"])
        self.assertNotIn("9056", str(self.send.call_args))
        self.assertEqual(dbfile.read_bytes(), before)
        self.send.assert_called_once()
        self.assertEqual(self.read(), view)

    def test_plain_language_sleep_and_missing_comparable_history(self):
        for i in range(1, 18):
            row = sample(i, 9000)
            row["metrics"]["sleep_night_window"] = dict(method="asleep_interval_union", unit="min",
                                                        state="observed", value=398 if i <= 7 else 455)
            self.archive(row)
        self.refresh()
        report = self.read()
        self.assertIn("睡", report["headline"])
        self.assertIn("6小时38分钟",report["explanation"])
        self.assertIn("7小时35分钟",report["explanation"])
        self.assertIn("来源",report["methodNote"])
        self.assertIn("睡",report["nextObservation"])
        early = insights.read(self.home,sample(14,0)["date"])
        self.assertIn("还",early["headline"])
        self.assertNotIn("0分钟",early["explanation"])
        self.assertNotIn("0步",early["explanation"])
        for key in ("headline","explanation","methodNote","nextObservation"):
            self.assertLess(len(report[key]), 500)
            self.assertNotRegex(report[key], "[a-zA-Z]")

    def test_plain_language_rejects_missing_and_identical_windows(self):
        self.notes.append(note("午饭吃了半碗饭。"))
        self.refresh()
        self.assertIn("自述",self.read()["explanation"])
        for i in range(1,8):
            self.archive(sample(i, 100))
        self.refresh()
        self.assertIn("还",self.read()["headline"])
        for i in range(8,25):
            self.archive(sample(i, 50,"other"))
        self.refresh()
        self.assertIn("还",self.read()["headline"])
        self.assertIn("来源",self.read()["methodNote"])

    def test_unavailable_does_not_replay_after_probe_or_user_reenable(self):
        self.gateway()
        insights.enable(self.home)
        self.send.side_effect = ModelError("unavailable")
        self.assertEqual(self.refresh()["result"], "unavailable")
        self.send.side_effect = None
        self.assertEqual(insights.probe(self.home), {"probe":"ok"})
        insights.disable(self.home)
        insights.enable(self.home)
        self.assertEqual(self.refresh(70)["result"], "unavailable")
        self.assertEqual(self.send.call_count, 2)  # One original attempt and one synthetic probe.

"""Synthetic in-memory HTTPS handler tests. No socket, key, or installed service is used."""
import base64
import contextlib
import datetime as dt
from io import BytesIO
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "agent"))
from operations import paired_handler
from receipts import recent, reconcile
from runtime import open_home, Service
from test_contract import fixture

WRITE, READ, EVENTS, WEB = ("w" * 64, "r" * 64, "e" * 64, "b" * 64)


def basic(password=WEB, user="owner"):
    return "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()


class MemoryRequest:
    def __init__(self, request):
        self.request = BytesIO(request)
        self.response = BytesIO()

    def makefile(self, mode, buffering):
        return self.request

    def sendall(self, data):
        self.response.write(data)

    def settimeout(self, *_):
        pass


class PrivateWebTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = open_home(Path(tmp.name), "Asia/Shanghai")
        self.render = Mock(return_value="<html>合成测试</html>")
        web = self.home / "web.token"
        web.touch(mode=0o600)
        web.write_text(WEB)
        self.handler = self.build(WEB)

    def test_revoked_owner_grant_never_opens_reports(self):
        path = self.home / "web.token"
        path.write_text("x" * 64)
        self.assertEqual(self.request("/", basic())[0], 401)
        path.unlink()
        self.assertEqual(self.request("/", basic())[0], 401)
        self.render.assert_not_called()

    def build(self, web):
        return paired_handler(self.home, "127.0.0.1", 8443, WRITE, READ, EVENTS, web, self.render)

    def request(self, path, auth="", *, headers="", data=None, method=None):
        method = method or ("POST" if data is not None else "GET")
        payload = json.dumps(data).encode() if data is not None else b""
        request = (f"{method} {path} HTTP/1.1\r\nHost: 127.0.0.1:8443\r\nAuthorization: {auth}\r\n"
                   f"Content-Type: application/json\r\nContent-Length: {len(payload)}\r\n{headers}\r\n")
        transport = MemoryRequest(request.encode() + payload)
        self.handler(transport, ("127.0.0.1", 50000), object())
        raw = transport.response.getvalue()
        for token in (WRITE, READ, EVENTS, WEB):
            self.assertNotIn(token.encode(), raw)
        return int(raw.split()[1]), raw

    def test_web_disabled_reused_or_wrong_role(self):
        for credential in (WRITE, READ, EVENTS, "short"):
            with self.assertRaises(ValueError):
                self.build(credential)
        self.handler = self.build(None)
        self.assertEqual(self.request("/", basic())[0], 404)
        self.handler = self.build(WEB)
        for value in ("", "Bearer " + WEB, basic(READ), basic(WRITE), basic(EVENTS), basic(user="admin")):
            status, raw = self.request("/", value)
            self.assertEqual(status, 401)
            self.assertIn(b"WWW-Authenticate: Basic", raw)
            self.assertIn(b"no-store", raw)
        self.assertEqual(self.request("/v1/events", basic())[0], 401)
        self.assertEqual(self.request("/v1/snapshot", basic())[0], 401)
        self.assertEqual(self.request("/v1/events", "Bearer " + EVENTS)[0], 200)
        self.render.assert_not_called()
        self.assertEqual(recent(self.home), [])

    def test_web_date_policy(self):
        status, raw = self.request("/day?date=2026-01-03", basic())
        self.assertEqual(status, 200)
        self.render.assert_called_once_with(self.home, "2026-01-03")
        for value in ("no-store", "frame-ancestors 'none'", "style-src 'unsafe-inline'", "script-src 'none'",
                      "Referrer-Policy: no-referrer", "合成测试"):
            self.assertIn(value.encode(), raw)
        self.assertEqual(self.request("/", basic())[0], 200)
        self.assertEqual(self.render.call_args.args[1],
                         dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).date().isoformat())
        for path in ("/day?date=2026-02-30", "/day?date=a", "/day?date=2026-01-01&date=2026-01-02"):
            self.assertEqual(self.request(path, basic())[0], 400)
        for header in ("Sec-Fetch-Site: cross-site", "Origin: https://example.invalid",
                       "Host: example.invalid", "Authorization: " + basic()):
            self.assertNotEqual(self.request("/", basic(), headers=header + "\r\n")[0], 200)
        self.assertEqual(self.request("/day?date=2026-01-03", basic(), method="POST")[0], 405)
        self.render.side_effect = ValueError("secret")
        status, raw = self.request("/", basic())
        self.assertEqual(status, 503)
        self.assertNotIn(b"secret", raw)

    def test_settings_exact_origin_and_live_owner_credentials(self):
        path = "/settings/model"
        def handle(handler, home):
            handler.web_reply(200, handler.command.encode())
        origin = "Origin: https://127.0.0.1:8443\r\n"
        with patch.dict(sys.modules, model_settings=SimpleNamespace(handle=handle)):
            status, body = self.request(path, basic())
            self.assertEqual(status, 200)
            self.assertTrue(body.endswith(b"GET"))
            for headers in (origin, origin + "Sec-Fetch-Site: same-origin\r\n"):
                status, body = self.request(path, basic(), headers=headers, method="POST")
                self.assertEqual(status, 200)
                self.assertTrue(body.endswith(b"POST"))
            for invalid in ("", "Origin: null\r\n", "Origin: http://127.0.0.1:8443\r\n",
                            "Origin: https://example.invalid\r\n", origin + origin,
                            origin + "Sec-Fetch-Site: cross-site\r\n", origin + "Host: example.invalid\r\n"):
                self.assertEqual(self.request(path, basic(), method="POST", headers=invalid)[0], 403)
            for method in ("GET", "POST"):
                for token in ("", "Bearer " + WRITE, basic(READ), basic(user="other")):
                    status, _ = self.request(path, token, headers=origin, method=method)
                    self.assertEqual(status, 401)
                self.assertEqual(self.request(path, basic(), method=method,
                                              headers=origin + "Authorization: " + basic() + "\r\n")[0], 401)
            self.assertEqual(self.request(path + "?other", basic())[0], 404)
            self.assertEqual(self.request(path, basic(), method="PUT")[0], 405)
            (self.home / "web.token").unlink()
            self.assertEqual(self.request(path, basic(), method="POST", headers=origin)[0], 401)
            self.handler = self.build(None)
            self.assertEqual(self.request(path, basic(), method="GET")[0], 404)
            self.assertEqual(self.request(path, basic(), method="POST", headers=origin)[0], 404)

    def test_settings_failure_cannot_block_readonly_report(self):
        with patch.dict(sys.modules, model_settings=None):
            self.assertEqual(self.request("/settings/model", basic())[0], 503)
            status, body = self.request("/", basic())
            self.assertEqual(status, 200)
            self.assertIn(b"form-action 'none'", body)

    def packet(self):
        s = fixture()
        for row in s["days"]:
            row["date"] = "2001" + row["date"][4:]
        s["generatedAt"] = "2001-12-23T07:30:00Z"
        return s

    def test_snapshot_evidence_and_readback(self):
        s = self.packet()
        s["collectionTrigger"] = "observerBackground"
        s["days"][-1]["metrics"]["hrv_sdnn"].update(sourceProductKinds=["AppleWatch"],
                                                        latestWatchSampleEnd="2001-12-23T06:00:00Z")
        self.assertEqual(self.request("/v1/snapshot", "Bearer " + READ, data=s)[0], 401)
        self.assertFalse(recent(self.home))
        def post(packet, delivery=""):
            headers = "X-PB-Delivery: " + delivery + "\r\n" if delivery else ""
            return self.request("/v1/snapshot", "Bearer " + WRITE, data=packet, headers=headers)[0]

        self.assertEqual(post(s), 200)
        first = recent(self.home)[0]
        self.assertEqual(first["trigger"], "observerBackground")
        self.assertEqual(first["state"], "first")
        self.assertIsNone(first["readbackAt"])
        self.assertIsNone(first["deviceLocked"])
        reconcile(self.home)
        self.assertIsNotNone(recent(self.home)[0]["readbackAt"])
        self.assertEqual(post(s, "protectedDataUnavailableRetry"), 200)
        retry = recent(self.home)[0]
        self.assertEqual(retry["delivery"], "protectedDataUnavailableRetry")
        self.assertEqual(retry["trigger"], "observerBackground")
        self.assertEqual(retry["state"], "replay")
        self.assertFalse(retry["watchAdvanced"])
        self.assertFalse(retry["hasChanges"])
        s.pop("collectionTrigger")
        s.update(recoveryTrigger="protectedDataAvailable", generatedAt="2001-12-23T07:32:00Z")
        self.assertEqual(post(s), 200)
        latest = recent(self.home)[0]
        self.assertEqual(latest["state"], "newer")
        self.assertFalse(latest["hasChanges"])
        self.assertFalse(latest["watchAdvanced"])
        self.assertEqual(latest["trigger"], "protectedDataAvailable")
        self.assertEqual(post(self.packet()), 409)
        self.assertEqual(len(recent(self.home)), 3)
        reconcile(self.home)
        self.assertIsNotNone(recent(self.home)[0]["readbackAt"])
        self.assertIsNone(recent(self.home)[1]["readbackAt"])
        for term in ("hrv", "steps", "metric", "method", "value", "sourceProductKinds", READ, WRITE):
            self.assertNotIn(term, json.dumps(recent(self.home)))
        self.assertEqual((self.home / "receipts.sqlite3").stat().st_mode & 0o777, 0o600)

    def test_delta_replay_empty_and_archive(self):
        feed = self.home / "events.json"
        feed.touch(mode=0o600)
        feed.write_text('{"archive":true,"intake":[],"windows":[]}')
        page = dict(kind="steps", complete=True, deleted=[], samples=[])
        def post(delta=True):
            headers = "X-PB-Delivery: backgroundDelta\r\n" if delta else ""
            self.assertEqual(self.request("/v1/history", "Bearer " + WRITE, data=page, headers=headers)[0], 200)
            return recent(self.home)[0]
        self.assertEqual(post()["state"], "empty")
        page["samples"] = [dict(id="0"*32, start=10, end=20, value=1, unit="steps",
                               source="synthetic", device="Unknown")]
        self.assertEqual(post()["state"], "changed")
        replay = post()
        self.assertTrue(replay["isDelta"])
        self.assertFalse(replay["hasChanges"])
        self.assertEqual(replay["state"], "replay")
        reconcile(self.home)
        self.assertIsNotNone(recent(self.home)[0]["readbackAt"])
        page.update(deleted=["0"*32], samples=[])
        self.assertEqual(post()["state"], "changed")
        self.assertEqual(post()["state"], "replay")
        self.assertFalse(post(False)["isDelta"])
        self.assertNotIn("steps", json.dumps(recent(self.home)))
        with contextlib.closing(sqlite3.connect(self.home / "history.sqlite3")) as db:
            indices = {r[1] for r in db.execute("PRAGMA index_list(samples)")}
            self.assertTrue({"samples_kind_finish", "samples_kind_removed_begin"} <= indices)

    def test_worker_confirms_after_success_only(self):
        packet = self.packet()
        packet["collectionTrigger"] = "foreground"
        self.assertEqual(self.request("/v1/snapshot", "Bearer " + WRITE, data=packet)[0], 200)
        with patch("runtime.ThreadingHTTPServer"):
            tick = Mock(side_effect=RuntimeError("private"))
            service = Service(self.home, 0, tick, "synthetic", receiver=True)
            service.cycle()
            self.assertIsNone(recent(self.home)[0]["readbackAt"])
            tick.side_effect = None
            tick.return_value = {"pending": 0}
            service.cycle()
        first = recent(self.home)[0]
        self.assertEqual(first["trigger"], "foreground")
        self.assertGreaterEqual(first["readbackAt"], first["receivedAt"])
        packet.pop("collectionTrigger")
        packet.update(recoveryTrigger="scheduledRefresh", generatedAt="2001-12-23T07:40:00Z")
        self.assertEqual(self.request("/v1/snapshot", "Bearer " + WRITE, data=packet)[0], 200)
        self.assertIsNone(recent(self.home)[0]["readbackAt"])
        self.assertEqual(recent(self.home)[0]["trigger"], "scheduledRefresh")

    def test_history_day_retransmission(self):
        feed = self.home / "events.json"
        feed.touch(mode=0o600)
        feed.write_text('{"archive":true}')
        page = dict(kind="days", zone="Asia/Shanghai", complete=True, days=self.packet()["days"][:-1])
        for expected in ("changed", "replay"):
            self.assertEqual(self.request("/v1/history", "Bearer " + WRITE, data=page)[0], 200)
            self.assertEqual(recent(self.home)[0]["state"], expected)

    def test_receipt_exception_does_not_cause_client_retries(self):
        with patch("operations.record", side_effect=OSError("private")):
            status, response = self.request("/v1/snapshot", "Bearer " + WRITE, data=self.packet())
        self.assertEqual(status, 200)
        self.assertNotIn(b"private", response)
        self.assertTrue((self.home / "snapshot.json").is_file())
        self.assertEqual(recent(self.home), [])

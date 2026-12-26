"""Owner form tests with synthetic configuration, headers and model probes."""
from email.message import Message
import io
from pathlib import Path
import re
import sys
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import urlencode

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "agent"))
import insights
import model_settings
from model_provider import ModelError, ModelProvider


class Handler:
    path = "/settings/model"

    def __init__(self, fields=None):
        self.command = "GET" if fields is None else "POST"
        self.headers = Message()
        self.headers["Host"] = "127.0.0.1:8000"
        self.headers["Origin"] = "https://127.0.0.1:8000"
        data = urlencode(fields or {}).encode()
        self.headers["Content-Length"] = str(len(data))
        self.headers["Content-Type"] = "application/x-www-form-urlencoded"
        self.rfile = io.BytesIO(data)
        self.wfile = io.BytesIO()
        self.response = {}
        self.status = None

    def owner_status(self):
        return None

    def send_response(self, status):
        self.status = status

    def send_header(self, key, value):
        self.response[key] = value

    def end_headers(self):
        pass


class Settings(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.client = ModelProvider(self.home)
        self.config = dict(mode="gateway", endpoint="http://127.0.0.1:8080/v1",
                           capabilities=["text"], model="example-model")
        self.old = "old-fixture-only"
        self.new = "new-fixture-only"

    def render(self, request, expected=200):
        model_settings.handle(request, self.home)
        body = request.wfile.getvalue().decode()
        self.assertEqual(request.status, expected)
        self.assertIn("no-store", request.response["Cache-Control"])
        self.assertIn("form-action 'self'", request.response["Content-Security-Policy"])
        self.assertIn("script-src 'none'", request.response["Content-Security-Policy"])
        self.assertEqual(request.response["Referrer-Policy"], "same-origin")
        self.assertNotIn(self.old, body)
        self.assertNotIn(self.new, body)
        self.assertNotIn("<script", body)
        return body

    def csrf(self):
        return re.search(r'name="csrf" value="([a-zA-Z0-9_-]+)"', self.render(Handler()))[1]

    def post(self, action, *, code=200, **fields):
        return self.render(Handler(dict(csrf=self.csrf(), action=action, **fields)), code)

    def test_no_config_and_target_locked(self):
        self.assertIn("管理员", self.render(Handler()))
        self.assertFalse(self.client.file.exists())
        self.client.configure(self.config, self.old)
        token = self.csrf()
        self.post("save", endpoint="https://elsewhere.invalid", model="new", key="", code=400)
        self.assertEqual(self.client._read()["endpoint"], self.config["endpoint"])
        self.client.configure(dict(self.config, endpoint="http://127.0.0.1:8001/v1"), "")
        self.render(Handler(dict(action="save", csrf=token, model="old", key=self.old)), 409)
        self.assertFalse(self.client._read()["key"])

    def test_save_pause_enable_and_probe(self):
        self.client.configure(self.config, self.old)
        with patch("model_provider._request", side_effect=AssertionError):
            self.assertIn("留空", self.render(Handler()))
            self.post("enable")
            self.assertTrue(insights.status(self.home)["enabled"])
            self.post("save", model="replacement", key="")
            self.assertFalse(insights.status(self.home)["enabled"])
            self.assertEqual(self.client._read()["key"], self.old)
            self.assertEqual(self.client._read()["model"], "replacement")
            self.post("save", model="replacement", key=self.new)
            self.assertEqual(self.client._read()["key"], self.new)
            with patch.object(insights, "probe", return_value={"probe": "ok"}) as probe:
                self.assertIn("试连通过", self.post("probe"))
                probe.assert_called_once_with(self.home)
            self.assertFalse(insights.status(self.home)["enabled"])
            self.post("enable")
            self.post("disable")
            self.assertFalse(insights.status(self.home)["enabled"])

    def test_invalid_origin_csrf_replay_media_and_size(self):
        self.client.configure(self.config, self.old)
        self.render(Handler(dict(action="enable", csrf="invalid")), 403)
        token = self.csrf()
        fields = dict(action="enable", csrf=token)
        self.render(Handler(fields))
        self.render(Handler(fields), 403)
        for name, bad in [("Origin", "https://other.invalid"), ("Content-Type", "text/plain"),
                          ("Content-Length", "99999"), ("Transfer-Encoding", "chunked")]:
            request = Handler(dict(action="disable", csrf=self.csrf()))
            del request.headers[name]
            request.headers[name] = bad
            model_settings.handle(request, self.home)
            self.assertIn(request.status, (400, 403, 413, 415))
        self.post("save", model="<script>", key=self.new, code=400)
        self.post("save", model=self.old, key="", code=400)
        self.assertTrue(insights.status(self.home)["enabled"])
        self.assertEqual(self.client._read()["key"], self.old)

    def test_generic_failure_does_not_echo_private_data(self):
        self.client.configure(self.config, self.old)
        with patch.object(insights, "probe", side_effect=ModelError("authentication")):
            self.assertIn("认证", self.post("probe", code=502))
        with patch.object(insights, "probe", side_effect=OSError(self.old)):
            self.post("probe", code=503)

    def test_save_and_cli_do_not_interleave(self):
        self.client.configure(self.config, self.old)
        with self.client.editing():
            self.post("save", model="replacement", key=self.new, code=409)
        self.assertEqual(self.client._read()["key"], self.old)
        self.assertEqual(self.client._read()["model"], "example-model")

    def test_slow_probe_has_bounded_timeout_and_allows_status_and_pause(self):
        self.client.configure(self.config, self.old)
        insights.enable(self.home)
        with patch("model_provider.http.client.HTTPConnection") as connection:
            def awaiting_response():
                self.assertIn("已启用", self.render(Handler()))
                self.post("disable")
                raise TimeoutError("private fixture")
            connection.return_value.getresponse.side_effect = awaiting_response
            body = self.post("probe", code=502)
            self.assertEqual(connection.call_args.kwargs["timeout"], 90)
            self.assertIn("等待超时", body)
            self.assertNotIn("private fixture", body)
            self.assertFalse(insights.status(self.home)["enabled"])
            connection.assert_called_once()

    def test_initial_backfill_busy_still_serves_owner(self):
        import sqlite3
        self.client.configure(self.config, self.old)
        with patch.object(insights, "status", side_effect=sqlite3.OperationalError("locked")):
            body = self.render(Handler())
            self.assertIn("重新查看设置", body)
            self.assertNotIn("<form", body)

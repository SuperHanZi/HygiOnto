"""Two disposable homes and loopback stand-ins only. Never contact a model service."""
import base64
import contextlib
import io
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
import wave
import zlib
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "agent"))
import model_provider as mp

KEY = "fixture-only-one"
OTHER = "fixture-only-two"


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.calls.append((self.path, self.headers.get("Authorization"), payload))
        status = self.server.status
        self.send_response(status)
        self.send_header("Location", "/should-never-follow")
        self.end_headers()
        data = {"model": "fixture-v1", "choices": [{"message": {"content": self.server.answer}}]}
        if status != 200:
            data = {"error": {"message": KEY, "code": "unsupported_modality"}}
        self.wfile.write(json.dumps(data).encode())


class ModelTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.home = Path(root.name)
        self.a = mp.ModelProvider(self.home)
        self.b = mp.ModelProvider(self.home / "second")
        self.stub = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(self.stub.server_close)
        self.stub.status, self.stub.answer, self.stub.calls = 200, "fixture", []
        threading.Thread(target=self.stub.serve_forever, daemon=True).start()
        self.addCleanup(self.stub.shutdown)
        self.local = {"mode": "local", "endpoint": f"http://127.0.0.1:{self.stub.server_port}/v1",
                      "model": "fixture", "capabilities": ["text"]}
        self.gateway = dict(self.local, mode="gateway", capabilities=["text", "vision", "voice"])
        self.sample = {"text": "test", "version": 3}

    def assert_error(self, code, method, *args):
        with self.assertRaises(mp.ModelError) as caught:
            method(*args)
        self.assertEqual(str(caught.exception), code)

    def test_no_config_no_network_and_cli_no_echo(self):
        expected = {"mode": "local_rules", "capabilities": []}
        self.assertEqual(self.a.status(), expected)
        self.assert_error("unconfigured", self.a.invoke, "text", self.sample)
        cli = [sys.executable, "-I", "-B", mp.__file__, "--home", self.home]
        self.assertEqual(json.loads(subprocess.check_output(cli + ["status"])), expected)
        self.a.configure(self.local, KEY)
        self.assertEqual(json.loads(subprocess.check_output(cli + ["status"])),
                         {"mode": "local", "capabilities": ["text"]})
        for args in (["rotate"], ["configure", "--key", KEY]):
            result = subprocess.run(cli + args, input=KEY + "\n", capture_output=True, text=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertNotIn(KEY, result.stdout + result.stderr)
        self.assertFalse(self.stub.calls)

    def test_switch_restart_rotate_remove(self):
        self.a.configure(self.local, "")
        result = self.a.invoke("text", self.sample)
        self.assertEqual((result["mode"], result["model"], result["version"]), ("local", "fixture-v1", 3))
        self.assertIsNone(self.stub.calls[-1][1])
        self.a.configure(self.gateway, KEY)
        self.b.configure(self.gateway, OTHER)
        fresh = mp.ModelProvider(self.home)
        self.assertEqual(fresh.invoke("text", self.sample)["mode"], "gateway")
        self.assertEqual(self.stub.calls[-1][1], "Bearer " + KEY)
        fresh.rotate("fixture-replacement")
        self.assertEqual(self.a.invoke("text", self.sample)["content"], "fixture")
        self.assertEqual(self.stub.calls[-1][1], "Bearer fixture-replacement")
        self.a.remove()
        self.assert_error("unconfigured", fresh.invoke, "text", self.sample)
        self.b.invoke("text", self.sample)
        self.assertEqual(self.stub.calls[-1][1], "Bearer " + OTHER)

    def test_capabilities_and_payload_boundary(self):
        self.a.configure(self.local, "")
        self.assert_error("capability", self.a.invoke, "vision", self.sample)
        self.assert_error("invalid_input", self.a.invoke, "text", dict(self.sample, raw_history="no"))
        self.assertFalse(self.stub.calls)
        self.a.configure(self.gateway, KEY)
        self.assert_error("invalid_input", self.a.invoke, "text", dict(self.sample, text=KEY))
        self.assertEqual(self.a.probe(), {"text": "ok", "vision": "ok", "voice": "ok"})
        for (path, _, payload), kind in zip(self.stub.calls, ("text", "image_url", "input_audio")):
            self.assertEqual(path, "/v1/chat/completions")
            self.assertEqual(set(payload), {"model", "messages"})
            self.assertEqual(payload["messages"][0]["content"][-1]["type"], kind)
            self.assertNotIn(KEY, json.dumps(payload))
        png_url = self.stub.calls[1][2]["messages"][0]["content"][-1]["image_url"]["url"]
        png = base64.b64decode(png_url.split(",")[1], validate=True)
        self.assertEqual(png[:8], b"\x89PNG\r\n\x1a\n")
        pos = 8
        while pos < len(png):
            size = int.from_bytes(png[pos:pos+4], "big")
            end = pos + 8 + size
            self.assertEqual(zlib.crc32(png[pos+4:end]), int.from_bytes(png[end:end+4], "big"))
            pos = end + 4
        sound = self.stub.calls[2][2]["messages"][0]["content"][-1]["input_audio"]
        with wave.open(io.BytesIO(base64.b64decode(sound["data"], validate=True))) as stream:
            self.assertEqual(stream.getnframes(), 16000)

    def test_errors_never_retry_redirect_or_expose_key(self):
        self.a.configure(self.gateway, KEY)
        log = io.StringIO()
        with contextlib.redirect_stderr(log), contextlib.redirect_stdout(log):
            for count, (status, code) in enumerate([(401, "authentication"), (403, "forbidden"),
                    (400, "capability"), (307, "redirect"), (503, "unavailable")], start=1):
                self.stub.status = status
                self.assert_error(code, self.a.invoke, "text", self.sample)
                self.assertEqual(len(self.stub.calls), count)
            self.stub.status, self.stub.answer = 200, "Bearer " + KEY
            self.assert_error("invalid_response", self.a.invoke, "text", self.sample)
            with patch("http.client.HTTPConnection.request", side_effect=OSError(KEY)):
                self.assert_error("network", self.a.invoke, "text", self.sample)
        self.assertNotIn(KEY, log.getvalue() + json.dumps(self.a.status()))
        self.assertEqual(self.a.status()["mode"], "gateway")

    def test_interactive_configuration_and_rotation(self):
        replies = ["gateway", self.gateway["endpoint"], "fixture", "text"]
        output = io.StringIO()
        with patch("sys.stdin.isatty", return_value=True), patch("builtins.input", side_effect=replies), \
                patch("getpass.getpass", side_effect=[KEY, OTHER]), contextlib.redirect_stdout(output):
            for action in ["configure", "rotate"]:
                with patch.object(sys, "argv", ["model_provider", "--home", str(self.home), action]):
                    self.assertEqual(mp.main(), 0)
        self.assertNotIn(KEY, output.getvalue())
        self.assertNotIn(OTHER, output.getvalue())
        self.assertFalse(self.stub.calls)
        self.a.invoke("text", self.sample)
        self.assertEqual(self.stub.calls[-1][1], "Bearer " + OTHER)

    def test_private_storage_and_endpoints(self):
        for endpoint in ["http://example.invalid", "https://login:pass@example.invalid",
                         "http://127.0.0.1/?token=bad", "http://127.0.0.1:0",
                         "http://localhost/../test", "https://example.invalid"]:
            self.assert_error("invalid_configuration", self.a.configure, dict(self.local, endpoint=endpoint), KEY)
        self.assert_error("invalid_configuration", self.a.configure, self.gateway, "bad\nkey")
        self.a.configure(dict(self.gateway, endpoint="https://example.invalid/v1"), KEY)
        file = self.home / "model-private.json"
        self.assertEqual(file.stat().st_mode & 0o777, 0o600)
        file.chmod(0o644)
        self.assert_error("private_storage", self.a.status)
        file.unlink()
        file.symlink_to(self.home / "other")
        self.assert_error("private_storage", self.a.configure, self.local, KEY)
        self.assertFalse(self.stub.calls)

import contextlib
import datetime as dt
import http.client
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
from zoneinfo import ZoneInfoNotFoundError

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "agent"))
from runtime import open_home, Service
from probes import State, ready


class ServiceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name) / "试 验"
        open_home(self.home, "Asia/Shanghai")

    def test_runtime_home(self):
        path = self.home / "history.sqlite3"
        with contextlib.closing(sqlite3.connect(path)) as db, db:
            db.execute("INSERT INTO progress VALUES ('steps', 'old', 1)")
        open_home(self.home, "UTC")
        with contextlib.closing(sqlite3.connect(path)) as db:
            self.assertEqual(db.execute("SELECT * FROM progress").fetchall(), [("steps", "old", 1)])
        with self.assertRaises(ZoneInfoNotFoundError):
            open_home(self.home, "Unknown/City")
        with mock.patch("os.getuid", return_value=99999), self.assertRaises(ValueError):
            open_home(self.home, "UTC")
        for mode in (0o755, 0o500):
            self.home.chmod(mode)
            self.addCleanup(self.home.chmod, 0o700)
            with self.assertRaises(ValueError):
                open_home(self.home, "UTC")
        self.home.chmod(0o700)
        link = self.home.with_name("link")
        link.symlink_to(self.home)
        with self.assertRaises(ValueError):
            open_home(link, "UTC")

    def test_probe_states(self):
        state = State()
        self.assertFalse(state.working())
        state.success(0, False)
        self.assertTrue(state.working())
        with mock.patch("time.monotonic", return_value=time.monotonic() + 91):
            self.assertFalse(state.working())
        state.failure()
        self.assertFalse(state.working())
        path = self.home / "history.sqlite3"
        self.assertTrue(ready(self.home))
        path.rename(self.home / "saved.db")
        self.assertFalse(ready(self.home))
        self.assertFalse(path.exists())
        with self.assertRaises(ValueError):
            open_home(self.home, "UTC")
        self.assertFalse(path.exists())

    def test_http_stalled_daily_and_recovery(self):
        block, called = threading.Event(), threading.Event()
        def tick(home, now):
            self.assertEqual(now.tzinfo, dt.timezone.utc)
            self.assertEqual(home, self.home)
            called.set()
            if not block.wait(5):
                raise RuntimeError("private")
            return {"pending": 1, "measurements": "private"}

        with Service(self.home, 0, tick, "test", interval=0.05) as service:
            def request(route, method="GET"):
                with contextlib.closing(http.client.HTTPConnection("127.0.0.1", service.port, timeout=2)) as conn:
                    conn.request(method, route)
                    response = conn.getresponse()
                    body = response.read()
                    self.assertNotIn(b"private", body)
                    return response.status, body

            self.assertTrue(called.wait(2))
            self.assertEqual(request("/healthz"), (200, b"ok\n"))
            self.assertEqual(request("/readyz")[0], 200)
            self.assertEqual(request("/workerz")[0], 503)
            self.assertEqual(request("/v1/snapshot")[0], 404)
            self.assertEqual(request("/pause", "POST")[0], 405)
            block.set()
            for _ in range(40):
                if request("/workerz")[0] == 200:
                    break
                time.sleep(.025)
            self.assertEqual(request("/workerz")[0], 200)
            self.assertNotIn(b"measurements", request("/")[1])
            (self.home / "history.sqlite3").rename(self.home / "saved.db")
            self.assertEqual(request("/readyz")[0], 503)
            self.assertEqual(request("/healthz")[0], 200)

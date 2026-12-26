"""An optional analysis job must never own the health worker's thread or its lock."""
import datetime as dt
import json
from pathlib import Path
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "agent"))
from operations import set_paused
from runtime import open_home, Service


class AnalysisWorkerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = open_home(Path(tmp.name), "Asia/Shanghai")

    def test_slow_analysis_and_failure_are_separate_from_the_health_cycle(self):
        started, gate, second, retried = (threading.Event() for _ in range(4))
        calls = []

        def tick(home, now):
            if started.is_set() and not gate.is_set():
                second.set()
            return {"pending": 3}

        def refresh(home, now):
            calls.append((home, now))
            if len(calls) == 1:
                started.set()
                gate.wait(3)
                raise RuntimeError("synthetic secret")
            retried.set()
            return {"mode": "local"}

        with patch.dict(sys.modules, insights=SimpleNamespace(refresh=refresh)), patch("runtime.ThreadingHTTPServer"):
            with Service(self.home, 0, tick, "test", interval=.01, analysis=True, analysis_interval=.02) as service:
                try:
                    self.assertTrue(started.wait(1))
                    self.assertTrue(second.wait(1))
                    self.assertTrue(service.state.working())
                    self.assertEqual(service.state.pending, 3)
                    self.assertEqual(calls[0][0], self.home)
                    self.assertEqual(calls[0][1].tzinfo, dt.timezone.utc)
                finally:
                    gate.set()
                self.assertTrue(retried.wait(1))
                self.assertTrue(service.state.working())
            self.assertFalse(service.analysis_worker.is_alive())
        self.assertNotIn("secret", (self.home / "operations.json").read_text())
        self.assertIsNone(json.loads((self.home / "operations.json").read_text())["error"])

    def test_paused_job_skips_analysis_and_resumes_without_restart(self):
        set_paused(self.home, True)
        called = threading.Event()
        fake = SimpleNamespace(refresh=lambda home, now: called.set())
        with patch.dict(sys.modules, insights=fake), patch("runtime.ThreadingHTTPServer"):
            with Service(self.home, 0, lambda home, now: {"pending": 0}, "test",
                         interval=.01, analysis=True, analysis_interval=.02) as service:
                self.assertFalse(called.wait(.1))
                self.assertEqual(service.state.mode, "paused")
                set_paused(self.home, False)
                self.assertTrue(called.wait(1))

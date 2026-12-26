import datetime as dt
import json
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "agent"))
from operations import address, read_status, set_paused, record_inbound
from receiver import atomic_save
from runtime import Service, open_home
from test_contract import fixture


class OperationsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = open_home(Path(tmp.name), "UTC")

    def test_ops_scope(self):
        self.assertIsNone(read_status(self.home)["lastWatchSample"])
        with mock.patch("os.getuid", return_value=99999):
            for action in (read_status, lambda home: set_paused(home, True)):
                with self.assertRaises(ValueError):
                    action(self.home)
        self.assertFalse((self.home / "paused").exists())
        with self.assertRaises(ValueError):
            set_paused(self.home, "true")

    def test_old_packet_does_not_refresh_watch_sample(self):
        packet = fixture()
        packet["generatedAt"] = "2001-12-23T07:30:00Z"
        for row in packet["days"]:
            row["date"] = "2001" + row["date"][4:]
        sample = packet["days"][-1]["metrics"]["hrv_sdnn"]
        sample.update(sourceProductKinds=["AppleWatch"], latestWatchSampleEnd="2001-12-23T06:00:00Z")
        atomic_save(self.home / "snapshot.json", json.dumps(packet).encode())
        record_inbound(self.home)
        first = read_status(self.home)
        self.assertTrue(first["lastWatchSample"].startswith("2001-12-23T06:00:00"))
        time.sleep(.01)
        record_inbound(self.home)
        second = read_status(self.home)
        self.assertGreater(second["lastReceived"], first["lastReceived"])
        self.assertEqual(second["lastWatchSample"], first["lastWatchSample"])
        self.assertNotIn("steps", json.dumps(second))
        self.assertNotIn("hrv", json.dumps(second))

    def test_private_address_only(self):
        self.assertEqual(str(address("127.0.0.1", "127.0.0.0/8")), "127.0.0.0/8")
        for host, net in [("0.0.0.0", "0.0.0.0/0"), ("8.8.8.8", "8.8.8.0/24"),
                          ("10.1.2.3", "10.2.3.0/24"), ("10.1.2.3", "0.0.0.0/0")]:
            with self.assertRaises(ValueError):
                address(host, net)

    def test_pause_restart_resume_and_failure(self):
        tick = mock.Mock(return_value={"pending": 3})
        with Service(self.home, 0, tick, "test") as worker:
            for _ in range(50):
                if (self.home / "operations.json").exists():
                    break
                time.sleep(.02)
            self.assertEqual(read_status(self.home)["pending"], 3)
            set_paused(self.home, True)
            worker.cycle()
            self.assertTrue(worker.state.working())
            self.assertEqual(worker.state.mode, "paused")
            self.assertEqual(tick.call_count, 1)
        with Service(self.home, 0, tick, "test") as restarted:
            for _ in range(50):
                if restarted.state.working():
                    break
                time.sleep(.02)
            self.assertEqual(restarted.state.mode, "paused")
            self.assertEqual(tick.call_count, 1)
            set_paused(self.home, False)
            before = dt.datetime.now(dt.timezone.utc)
            restarted.cycle()
            self.assertGreaterEqual(tick.call_args.args[1], before)
            tick.side_effect = RuntimeError("private")
            restarted.cycle()
            self.assertFalse(restarted.state.working())
            self.assertNotIn("private", (self.home / "operations.json").read_text())

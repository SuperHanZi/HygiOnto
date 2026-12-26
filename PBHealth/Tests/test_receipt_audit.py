"""Offline synthetic CLI tests. No production module, network, or health store is needed."""
from contextlib import closing
import datetime as dt
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parent / "acceptance/receipt_audit.py"
BASE = dt.datetime(2001, 1, 1, tzinfo=dt.timezone.utc)


def at(second):
    return (BASE + dt.timedelta(seconds=second)).isoformat()


class ReceiptAuditTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name) / "合成 ?#"
        self.home.mkdir(mode=0o700)
        self.script = self.home / "audit.py"
        self.script.write_bytes(SCRIPT.read_bytes())
        self.path = self.home / "receipts.sqlite3"
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("""CREATE TABLE receipts(
                seq INTEGER PRIMARY KEY AUTOINCREMENT, route TEXT NOT NULL,
                receivedAt TEXT NOT NULL, trigger TEXT, delivery TEXT NOT NULL,
                generatedAt TEXT, progressAt TEXT, state TEXT NOT NULL,
                hasChanges INTEGER NOT NULL, watchAdvanced INTEGER, readbackAt TEXT,
                private_extra TEXT DEFAULT 'untrusted-content')""")

    def add(self, seq, trigger="observerBackground", **fields):
        values = dict(seq=seq, route="snapshot", receivedAt=at(10 * seq), trigger=trigger,
                      delivery=trigger or "snapshot", generatedAt=at(10 * seq - 2), progressAt=None,
                      state="newer", hasChanges=1, watchAdvanced=1, readbackAt=at(10 * seq + 1))
        values.update(fields)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("INSERT INTO receipts(" + ",".join(values) + ") VALUES(" +
                       ",".join("?" for _ in values) + ")", tuple(values.values()))

    def run_cli(self, after=0, *, failed=False, home=None):
        result = subprocess.run([sys.executable, "-IB", self.script, "--home", home or self.home,
                                 "--after-seq", str(after)], capture_output=True, timeout=5, cwd=self.home)
        self.assertEqual(result.returncode != 0, failed)
        self.assertNotIn(b"untrusted-content", result.stdout + result.stderr)
        self.assertNotIn(str(self.home).encode(), result.stdout + result.stderr)
        self.assertEqual(result.stderr, b"")
        return json.loads(result.stdout)

    def test_empty_readonly_and_missing(self):
        original = self.path.read_bytes()
        result = self.run_cli()
        self.assertEqual(result["coverage"], "empty")
        self.assertEqual(result["events"], [])
        self.assertIsNone(result["deviceLocked"])
        self.assertIsNone(result["deviceUnlocked"])
        self.assertIsNone(result["pureBackground"])
        self.assertEqual(self.path.read_bytes(), original)
        self.assertEqual(set(self.home.iterdir()), {self.path, self.script})
        missing = self.home / "missing"
        self.run_cli(home=missing, failed=True)
        self.assertFalse(missing.exists())
        self.run_cli(-1, failed=True)
        self.run_cli("untrusted-content", failed=True)

    def test_background_candidate_is_not_lock_or_unlock_attestation(self):
        self.add(1, "foreground", state="first", watchAdvanced=None)
        self.add(2)
        result = self.run_cli(1)
        self.assertEqual(result["coverage"], "complete")
        self.assertEqual([r["seq"] for r in result["events"]], [2])
        self.assertEqual(result["counts"]["observerCandidates"], 1)
        self.assertEqual(result["counts"]["changedSnapshotsReadBack"], 1)
        self.assertIsNone(result["pureBackground"])
        self.assertIsNone(result["deviceLocked"])
        self.assertIsNone(result["deviceUnlocked"])
        self.assertEqual(self.run_cli(2)["coverage"], "empty")

    def test_retry_with_old_trigger_and_direct_recovery(self):
        self.add(1, None, state="first", watchAdvanced=None)
        self.add(2, delivery="protectedDataUnavailableRetry")
        self.add(3, "protectedDataAvailable")
        self.add(4, "scheduledRefresh")
        result = self.run_cli(1)
        self.assertEqual(result["counts"]["protectedRetries"], 1)
        self.assertEqual(result["counts"]["observerBackground"], 0)
        self.assertEqual(result["counts"]["protectedDataAvailable"], 1)
        self.assertEqual(result["counts"]["scheduledRefresh"], 1)
        self.assertEqual(result["events"][0]["sourceTrigger"], "observerBackground")
        self.assertEqual(result["counts"]["observerCandidates"], 0)
        self.assertIsNone(result["deviceUnlocked"])

    def test_no_change_replay_missing_readback_and_old_packets(self):
        self.add(1, None, state="first", watchAdvanced=None)
        self.add(2, state="replay", generatedAt=at(8), hasChanges=0, watchAdvanced=0)
        self.add(3, state="same_generation", generatedAt=at(8))
        self.add(4, generatedAt=at(9))
        self.add(5, hasChanges=0, watchAdvanced=0)
        self.add(6, readbackAt=None)
        self.add(7, watchAdvanced=None)
        result = self.run_cli(1)
        self.assertEqual(result["counts"]["observerCandidates"], 0)
        self.assertEqual(result["counts"]["changedSnapshots"], 3)
        self.assertEqual(result["counts"]["changedSnapshotsReadBack"], 2)
        self.assertIsNone(result["events"][4]["readbackAt"])

    def test_foreground_anywhere_in_window_prevents_promotion(self):
        self.add(1, None, state="first", watchAdvanced=None)
        self.add(2)
        self.add(3, "observerForeground")
        self.add(4, "foreground")
        result = self.run_cli(1)
        self.assertEqual(result["counts"]["foreground"], 2)
        self.assertEqual(result["counts"]["observerCandidates"], 0)

    def test_delta_is_not_new_watch_evidence(self):
        for seq, state in enumerate(("changed", "empty", "replay", "changed"), 1):
            self.add(seq, None, route="history", delivery="backgroundDelta",
                     generatedAt=None, progressAt=at(seq * 10 - 1), state=state,
                     hasChanges=int(state == "changed"), watchAdvanced=None,
                     readbackAt=None if seq == 4 else at(seq * 10 + 1))
        result = self.run_cli()
        self.assertEqual(result["counts"]["backgroundDelta"], 4)
        self.assertEqual(result["counts"]["changedDeltasReadBack"], 1)
        self.assertEqual(result["counts"]["watchAdvanced"], 0)
        self.assertEqual(result["counts"]["observerCandidates"], 0)

    def test_retention_cursor_hole_and_withheld_unknown_fields(self):
        self.add(3)
        self.add(5)
        self.add(6, trigger="untrusted-content")
        self.add(7, readbackAt="untrusted-content")
        self.add(8, readbackAt=at(1))
        result = self.run_cli(1)
        self.assertEqual(result["coverage"], "incomplete")
        self.assertEqual(result["gaps"], [[2, 2], [4, 4]])
        self.assertEqual(result["counts"]["invalid"], 3)
        self.assertEqual(result["counts"]["observerCandidates"], 0)
        self.assertEqual(self.run_cli(9)["coverage"], "cursorAhead")

    def test_late_readback_is_visible_from_same_start(self):
        self.add(1, None, state="first", watchAdvanced=None)
        self.add(2, readbackAt=None)
        self.assertEqual(self.run_cli(1)["counts"]["observerCandidates"], 0)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE receipts SET readbackAt=? WHERE seq=2", (at(23),))
        self.assertEqual(self.run_cli(1)["counts"]["observerCandidates"], 1)

    def test_retained_rows_without_start_or_with_tail_loss(self):
        self.add(2, "foreground", state="first", watchAdvanced=None)
        self.add(3)
        result = self.run_cli(1)
        self.assertEqual(result["coverage"], "incomplete")
        self.assertEqual(result["counts"]["observerCandidates"], 0)
        self.add(4)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("DELETE FROM receipts WHERE seq=4")
        result = self.run_cli(2)
        self.assertEqual(result["latestSeq"], 4)
        self.assertEqual(result["gaps"], [[4, 4]])
        self.assertEqual(result["counts"]["observerCandidates"], 0)

    def test_generation_only_duplicate_clock_and_future_skew(self):
        self.add(1, "foreground", state="first", watchAdvanced=None)
        self.add(2, hasChanges=0, watchAdvanced=0)
        self.add(3, generatedAt=at(18))
        self.add(4, generatedAt=at(45))
        result = self.run_cli(1)
        self.assertEqual(result["counts"]["newSnapshotsReadBack"], 2)
        self.assertEqual(result["counts"]["changedSnapshotsReadBack"], 1)
        self.assertEqual(result["counts"]["observerCandidates"], 0)

    def test_malformed_or_symlinked_store_does_not_leak(self):
        fake = self.home / "untrusted-content"
        fake.mkdir()
        link = fake / "receipts.sqlite3"
        link.symlink_to(self.path)
        self.assertEqual(self.run_cli(home=fake, failed=True), {"error": "receipts_unavailable"})
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("ALTER TABLE receipts RENAME TO unrelated")
            db.execute("CREATE VIEW receipts AS SELECT * FROM unrelated")
        self.assertEqual(self.run_cli(failed=True), {"error": "receipts_unavailable"})

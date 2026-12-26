"""Private commit and later readback evidence. No headers, metric names or raw payloads."""
import contextlib
import datetime as dt
import json
import sqlite3

from contract import timestamp, validate
from history_store import check_private_db


@contextlib.contextmanager
def journal(home, *, write=False):
    path = home / "receipts.sqlite3"
    check_private_db(path)
    if write and not path.exists():
        path.touch(mode=0o600, exist_ok=True)
        check_private_db(path)
    mode = "rw" if write else "ro"
    with contextlib.closing(sqlite3.connect(path.absolute().as_uri() + "?mode=" + mode,
                                            uri=True, timeout=3)) as db:
        db.row_factory = sqlite3.Row
        if write:
            db.execute("PRAGMA synchronous=FULL")
            db.execute("""CREATE TABLE IF NOT EXISTS receipts(
                seq INTEGER PRIMARY KEY AUTOINCREMENT, route TEXT NOT NULL,
                receivedAt TEXT NOT NULL, trigger TEXT, delivery TEXT NOT NULL,
                generatedAt TEXT, progressAt TEXT, state TEXT NOT NULL,
                hasChanges INTEGER NOT NULL, watchAdvanced INTEGER, readbackAt TEXT)""")
        with db:
            yield db


def record(home, *, route, delivery, state, changed, generated=None, progress=None,
           trigger=None, watch_advanced=None):
    received = dt.datetime.now(dt.timezone.utc).isoformat()
    with journal(home, write=True) as db:
        row = db.execute("""INSERT INTO receipts(route,receivedAt,trigger,delivery,generatedAt,progressAt,
                           state,hasChanges,watchAdvanced) VALUES(?,?,?,?,?,?,?,?,?)""",
                         (route, received, trigger, delivery, generated, progress, state, changed, watch_advanced))
        db.execute("DELETE FROM receipts WHERE seq<=?", (row.lastrowid - 4096,))


def recent(home, limit=20):
    if not 1 <= limit <= 500:
        raise ValueError("Choose 1–500 receipts")
    if not (home / "receipts.sqlite3").exists():
        return []
    with journal(home) as db:
        rows = db.execute("""SELECT seq,route,receivedAt,trigger,delivery,generatedAt,state,hasChanges,
                           watchAdvanced,readbackAt FROM receipts ORDER BY seq DESC LIMIT ?""", (limit,))
        result = []
        for row in rows:
            proof = dict(row)
            proof["hasChanges"] = bool(proof["hasChanges"])
            if proof["watchAdvanced"] is not None:
                proof["watchAdvanced"] = bool(proof["watchAdvanced"])
            proof["isDelta"] = proof["delivery"] == "backgroundDelta"
            proof["deviceLocked"] = None
            result.append(proof)
        return result


def reconcile(home):
    """Reopen the durable stores after a completed worker cycle. Never infer unseen packets."""
    if not (home / "receipts.sqlite3").exists():
        return
    with journal(home) as db:
        rows = db.execute("""SELECT seq,route,generatedAt,progressAt,readbackAt FROM receipts
                           ORDER BY seq DESC LIMIT 4096""").fetchall()
    found = []
    # Only the latest accepted snapshot can still be the single durable snapshot.
    snapshot = next((r for r in rows if r["route"] == "snapshot"), None)
    if snapshot and snapshot["readbackAt"] is None:
        path = home / "snapshot.json"
        check_private_db(path)
        payload = validate(json.loads(path.read_bytes()))
        if timestamp(payload["generatedAt"]) == timestamp(snapshot["generatedAt"]):
            found.append(snapshot["seq"])
    pending = [r for r in rows if r["route"] == "history" and r["readbackAt"] is None]
    if pending:
        path = home / "history.sqlite3"
        check_private_db(path)
        with contextlib.closing(sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True)) as db:
            progress = {r[0] for r in db.execute("SELECT refreshed FROM progress")}
        found.extend(row["seq"] for row in pending if row["progressAt"] in progress)
    if found:
        when = dt.datetime.now(dt.timezone.utc).isoformat()
        with journal(home, write=True) as db:
            db.executemany("UPDATE receipts SET readbackAt=? WHERE seq=? AND readbackAt IS NULL",
                           ((when, seq) for seq in found))

"""Versioned local evidence for one owner. This layer does not authenticate a caller."""
import contextlib
import datetime as dt
import json
from pathlib import Path
import sqlite3
from zoneinfo import ZoneInfo

from contract import timestamp
from history_store import check_private_db, check_ring, finite

SCHEMA = """
CREATE TABLE IF NOT EXISTS evidence (
    id TEXT NOT NULL, version INTEGER NOT NULL, day TEXT NOT NULL,
    body TEXT NOT NULL, received TEXT NOT NULL, PRIMARY KEY (id,version)
);
CREATE INDEX IF NOT EXISTS by_day ON evidence(day);
CREATE TABLE IF NOT EXISTS decisions (
    seq INTEGER PRIMARY KEY, day TEXT NOT NULL, topic TEXT NOT NULL,
    checked TEXT NOT NULL, result TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS by_topic ON decisions(day,topic,seq);
CREATE TABLE IF NOT EXISTS contacts (
    day TEXT PRIMARY KEY, action TEXT UNIQUE NOT NULL, channel TEXT NOT NULL,
    reserved TEXT NOT NULL, delivery TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS goals (
    version INTEGER PRIMARY KEY, proposal TEXT UNIQUE NOT NULL,
    starts TEXT UNIQUE NOT NULL, target TEXT NOT NULL, confirmed TEXT NOT NULL
);
PRAGMA user_version=1;
"""

SOURCES = {
    "owner": {"statement", "sleep_note", "plan", "limits", "proposal", "confirmation", "reference", "water"},
    "photo": {"observation"}, "model": {"observation"},
    "watch": {"stage", "ring"}, "measured": {"measurement", "water"}, "label": {"water"},
    "snapshot": {"summary", "water_summary"}, "history": {"stage", "activity", "summary", "water_record"},
}


def encode(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, allow_nan=False, separators=(",", ":"))


@contextlib.contextmanager
def store(home: Path, *, read=False):
    path = home.resolve() / "daily.sqlite3"
    if home.is_symlink():
        raise ValueError("unsafe directory")
    check_private_db(path)
    if not read and not path.exists():
        path.touch(mode=0o600, exist_ok=True)
    mode = "ro" if read else "rw"
    with contextlib.closing(sqlite3.connect(path.as_uri()+"?mode="+mode, uri=True, timeout=15)) as db:
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if not read and not version:
            db.executescript(SCHEMA)
        elif version != 1:
            raise ValueError("unknown daily schema")
        db.row_factory = sqlite3.Row
        with db:
            db.execute("BEGIN" if read else "BEGIN IMMEDIATE")
            yield db


def local_day(instant, zone, *, night=False):
    local = instant.astimezone(ZoneInfo(zone))
    day = local.date()
    if night and local.hour >= 18:
        day += dt.timedelta(days=1)
    return day.isoformat()


def check(e, now, internal):
    day = dt.date.fromisoformat(e["day"])
    kind, source, data = e["kind"], e["source"], e["data"]
    if (e["person"] != "owner" or kind not in SOURCES.get(source, ())
            or not isinstance(e["id"], str) or not e["id"].strip()
            or not isinstance(data, dict) or type(e.get("void", False)) is not bool
            or type(e["version"]) is not int or e["version"] < 1
            or day.isoformat() != e["day"] or timestamp(e["recorded"]) > now
            or (not internal and (e["id"].startswith("@") or source in ("history", "snapshot")))):
        raise ValueError("invalid event")
    ZoneInfo(e["zone"])
    if e.get("void"):
        if data or kind == "confirmation":
            raise ValueError("invalid withdrawal")
        return
    if kind in ("observation", "statement", "reference", "measurement"):
        if not isinstance(data.get("meal"), str) or not data["meal"].strip():
            raise ValueError("missing meal")
        for field in ("rice", "tea", "usual_g", "usual_ml", "actual_g", "actual_ml", "compare_ml"):
            if field in data and (not finite(data[field]) or data[field] <= 0):
                raise ValueError("invalid portion")
        if "vegetables" in data and type(data["vegetables"]) is not bool:
            raise ValueError("invalid food statement")
    elif kind == "water":
        allowed = {"owner": {"confirmed_by_owner", "estimated", "self_report"},
                   "measured": {"measured"}, "label": {"verified_label"}}
        if (data.get("evidence") not in allowed[source] or data.get("unit") != "ml"
                or not finite(data.get("value")) or data["value"] <= 0):
            raise ValueError("invalid water input")
    elif kind == "sleep_note" and "rest" in data:
        start, end = map(timestamp, data["rest"])
        if end <= start:
            raise ValueError("invalid rest")
    elif kind == "stage":
        start, end = timestamp(data["start"]), timestamp(data["end"])
        if (end <= start or end > timestamp(e["recorded"])
                or data["stage"] not in ("awake", "core", "deep", "rem", "asleep", "inBed")
                or local_day(start, e["zone"], night=True) != e["day"]):
            raise ValueError("invalid stage window")
    elif kind == "ring":
        check_ring(dict(date=e["day"], ring=dict(date=e["day"], minutes=data["minutes"], goal=data["goal"])))
        if data.get("sample"):
            sample = timestamp(data["sample"])
            if sample > timestamp(e["recorded"]) or local_day(sample, e["zone"]) != e["day"]:
                raise ValueError("invalid sample time")
    elif kind == "plan":
        if e["id"] in ("goal", "activity", "sleep", "meal", "review"):
            raise ValueError("reserved decision topic")
        if data["topic"] not in ("walk", "review", "question"):
            raise ValueError("invalid plan")
        previous = None
        for start, end in data["windows"]:
            a, b = timestamp(start), timestamp(end)
            if (a >= b or (previous and a < previous)
                    or any(local_day(t, e["zone"]) != e["day"] for t in (a, b-dt.timedelta(microseconds=1)))):
                raise ValueError("invalid opportunity")
            previous = b
    elif kind == "limits":
        if set(data) - {"paused", "refused", "discomfort", "quiet", "conflict", "answered"} or any(
                type(v) is not bool for v in data.values()):
            raise ValueError("unknown limit")
    elif kind == "proposal":
        if timestamp(data["expires"]) <= timestamp(e["recorded"]) or not isinstance(data["target"], str):
            raise ValueError("invalid proposal")


def latest(db, key):
    row = db.execute("SELECT body FROM evidence WHERE id=? ORDER BY version DESC LIMIT 1", (key,)).fetchone()
    return json.loads(row[0]) if row else None


def append(db, e, now, *, internal=False):
    """Caller owns the transaction. A revision is a full replacement, never a patch."""
    check(e, now, internal)
    body = encode(e)
    old = latest(db, e["id"])
    status = "conflict"
    if old and old["version"] >= e["version"]:
        stored = db.execute("SELECT body FROM evidence WHERE id=? AND version=?",
                            (e["id"], e["version"])).fetchone()
        if stored and stored[0] == body:
            status = "duplicate"
    elif (not old and e["version"] == 1 and not e.get("void")) or (
            old and not old.get("void") and old["version"]+1 == e["version"]
            and all(old[k] == e[k] for k in ("kind", "day", "source", "zone"))
            and (e.get("void") or old["data"].get("meal") == e["data"].get("meal"))
            and timestamp(old["recorded"]) <= timestamp(e["recorded"])):
        db.execute("INSERT INTO evidence VALUES(?,?,?,?,?)",
                   (e["id"], e["version"], e["day"], body, now.isoformat()))
        status = "accepted"
    return dict(id=e["id"], version=e["version"], status=status)


def versions(db, day):
    return [dict(json.loads(r[0]), received=r[1]) for r in db.execute(
        "SELECT body,received FROM evidence WHERE day=? ORDER BY rowid", (day,))]


def active(db, day):
    heads = {item["id"]: item for item in versions(db, day)}
    return [e for e in heads.values() if not e.get("void")]


def record(db, day, topic, now, result):
    """Keep original reasons and the evidence revisions used by each change."""
    previous = db.execute("SELECT result FROM decisions WHERE day=? AND topic=? ORDER BY seq DESC LIMIT 1",
                          (day, topic)).fetchone()
    body = encode(result)
    if previous and previous[0] == body:
        return
    if previous and topic == "sleep":
        # Release .3 stored a redundant display range. Ignore it for comparison
        # without rewriting history or suppressing changed sources and durations.
        prior = json.loads(previous[0])
        prior.pop("bounds", None)
        if prior == result:
            return
    db.execute("INSERT INTO decisions(day,topic,checked,result) VALUES(?,?,?,?)",
               (day, topic, now.isoformat(), body))


def timeline(db, day):
    return [dict(topic=r[0], checked=r[1], **json.loads(r[2])) for r in db.execute(
        "SELECT topic,checked,result FROM decisions WHERE day=? ORDER BY seq", (day,))]

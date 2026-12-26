"""Private, append-only owner reports. No device metrics, audio or network access."""
from contextlib import closing
import datetime as dt
import json
from pathlib import Path
import re
import sqlite3
from uuid import UUID
from zoneinfo import ZoneInfo

from contract import timestamp
from history_store import check_private_db
from probes import check_home

LIMIT = 32768
FIELDS = ("id", "revision", "recordedAt", "timeZone", "source", "text")
INSTANT = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
                     r"(?:\.[0-9]+)?(?:Z|[+-][0-9]{2}:[0-5][0-9])")


class Invalid(ValueError):
    """Invalid input. Never include its content in responses."""


class Conflict(ValueError):
    """An existing version differs or the revision chain is incomplete."""


def _unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise Invalid()
    return obj


def decode(raw):
    try:
        if not 0 < len(raw) <= LIMIT:
            raise Invalid()
        return json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)
    except (ValueError, RecursionError):
        raise Invalid() from None


def _identity(packet):
    revision = packet["revision"]
    if (type(revision) is not int or not 1 <= revision <= 2147483647
            or not isinstance(packet["id"], str)):
        raise Invalid()
    try:
        key = str(UUID(packet["id"]))
    except ValueError:
        raise Invalid() from None
    if key != packet["id"].lower():
        raise Invalid()
    return key, revision


def reference(packet):
    if not isinstance(packet, dict) or packet.keys() != {"id", "revision"}:
        raise Invalid()
    return _identity(packet)


def _validate(packet):
    if not isinstance(packet, dict) or packet.keys() != set(FIELDS):
        raise Invalid()
    key, _ = _identity(packet)
    if (not all(isinstance(packet[k], str) for k in FIELDS if k != "revision")
            or packet["source"] not in ("voice", "text")
            or not packet["text"].strip() or len(packet["text"]) > 2000
            or not INSTANT.fullmatch(packet["recordedAt"])):
        raise Invalid()
    try:
        packet["text"].encode("utf-8")  # Also rejects lone UTF-16 surrogates in JSON escapes.
        when = timestamp(packet["recordedAt"])
        day = when.astimezone(ZoneInfo(packet["timeZone"])).date().isoformat()
        instant = when.astimezone(dt.timezone.utc).isoformat(timespec="microseconds")
    except (ValueError, KeyError, OverflowError, OSError):
        raise Invalid() from None
    return dict(packet, id=key), day, instant


def store(home, packet):
    item, day, instant = _validate(packet)
    key, revision = item["id"], item["revision"]
    path = Path(home) / "checkins.sqlite3"
    check_home(path.parent)
    check_private_db(path)
    if not path.exists():
        try:
            path.touch(mode=0o600, exist_ok=False)
        except FileExistsError:
            check_private_db(path)
    with closing(sqlite3.connect(path.absolute().as_uri() + "?mode=rw", uri=True, timeout=3)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA synchronous=FULL")
        # Serialize the version check with the insert, across simultaneous phone retries.
        db.execute("BEGIN IMMEDIATE")
        db.execute("""CREATE TABLE IF NOT EXISTS checkins(
            id TEXT NOT NULL, revision INTEGER NOT NULL, recordedAt TEXT NOT NULL,
            timeZone TEXT NOT NULL, source TEXT NOT NULL, text TEXT NOT NULL,
            day TEXT NOT NULL, receivedAt TEXT NOT NULL, instant TEXT NOT NULL,
            PRIMARY KEY (id, revision))""")
        db.execute("CREATE INDEX IF NOT EXISTS checkins_day ON checkins(day,instant DESC,id)")
        last = db.execute("""SELECT revision, recordedAt, timeZone FROM checkins
                             WHERE id=? ORDER BY revision DESC LIMIT 1""", (key,)).fetchone()
        latest = last["revision"] if last else 0
        if revision <= latest:
            old = db.execute("SELECT * FROM checkins WHERE id=? AND revision=?", (key, revision)).fetchone()
            if old is None or any(old[k] != item[k] for k in FIELDS):
                raise Conflict()
        else:
            if revision != latest + 1 or (last and any(last[k] != item[k] for k in ("recordedAt", "timeZone"))):
                raise Conflict()
            db.execute("""INSERT INTO checkins (id, revision, recordedAt, timeZone, source, text, day, receivedAt, instant)
                          VALUES (:id, :revision, :recordedAt, :timeZone, :source, :text, :day, :receivedAt, :instant)""",
                       dict(item, day=day, receivedAt=dt.datetime.now(dt.timezone.utc).isoformat(), instant=instant))
    return {"status": "stored", "id": key, "revision": revision}


def _read(home, query, args):
    path = Path(home) / "checkins.sqlite3"
    if not path.exists() and not path.is_symlink():
        return []
    check_home(path.parent)
    check_private_db(path)
    with closing(sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
        db.row_factory = sqlite3.Row
        return [dict(row) for row in db.execute(
            "SELECT id,revision,recordedAt,timeZone,source,text,day,receivedAt FROM checkins c " + query, args)]


def latest(home, key):
    """Look up a single dialogue reference without loading other owner records."""
    rows = _read(home, "WHERE id=? ORDER BY revision DESC LIMIT 1", (key.lower(),))
    return rows[0] if rows else None


def current(home, day=None):
    """Latest versions by original instant. A day query uses only that day's index range."""
    query = "WHERE c.revision=(SELECT MAX(revision) FROM checkins WHERE id=c.id)"
    args = ()
    if day is not None:
        query += " AND day=?"
        args = (day,)
    return _read(home, query + " ORDER BY instant DESC,id", args)


def voice_versions(home, day):
    """Return only reference metadata, including voice revisions later corrected in text."""
    path = Path(home) / "checkins.sqlite3"
    if not path.exists() and not path.is_symlink():
        return []
    check_home(path.parent)
    check_private_db(path)
    with closing(sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
        return db.execute("""SELECT id,revision FROM checkins WHERE day=? AND source='voice'
                             ORDER BY id,revision DESC""", (day,)).fetchall()


def is_voice(home, key, revision):
    rows = _read(home, "WHERE id=? AND revision=?", (key, revision))
    return bool(rows and rows[0]["source"] == "voice")

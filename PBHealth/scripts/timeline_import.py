"""Local importer for selected Google Maps Timeline JSON shapes. No network calls."""
import argparse
import contextlib
from datetime import datetime, timedelta, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import stat
from itertools import chain

UTC = timezone.utc
BAD = (ValueError, KeyError, TypeError, OverflowError, OSError, AttributeError)
COORD = re.compile(r"(?:geo:)?([+-]?\d+(?:\.\d+)?)°?\s*,\s*([+-]?\d+(?:\.\d+)?)°?")


def instant(value):
    if not isinstance(value, str) or "T" not in value:
        raise ValueError("Expected a time with UTC offset")
    at = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if at.tzinfo is None:
        raise ValueError("Missing UTC offset")
    return at.astimezone(UTC)


def coordinates(value):
    if isinstance(value, dict):
        value = value["latLng"]
    match = COORD.fullmatch(value.strip())
    if not match:
        raise ValueError("Unrecognized location")
    return tuple(map(float, match.groups()))


def event(kind, start, end, point):
    lat, lon = point
    if not (-90 <= lat <= 90 and -180 <= lon <= 180) or end < start:
        raise ValueError("Invalid coordinates or interval")
    return (kind, start.isoformat(), end.isoformat(), lat, lon)


def record(item):
    if "timestamp" in item:
        at = instant(item["timestamp"])
    else:
        ms = str(item["timestampMs"])
        if not re.fullmatch(r"-?[0-9]{1,15}", ms):
            raise ValueError("Invalid timestamp")
        at = datetime(1970, 1, 1, tzinfo=UTC) + timedelta(milliseconds=int(ms))
    raw = item["latitudeE7"], item["longitudeE7"]
    if any(type(x) is not int for x in raw):
        raise ValueError("Invalid legacy coordinate")
    return event("point", at, at, (raw[0] / 1e7, raw[1] / 1e7))


def path_point(item, start, end):
    if "time" in item:
        at = instant(item["time"])
    else:
        minutes = float(item["durationMinutesOffsetFromStartTime"])
        if not math.isfinite(minutes):
            raise ValueError("Invalid duration")
        at = start + timedelta(minutes=minutes)
    if not start <= at <= end:
        raise ValueError("Point outside segment")
    return event("point", at, at, coordinates(item["point"]))


def optional_number(value, maximum=None):
    if value is None or value == "":
        return None
    if type(value) not in (int, float, str):
        raise ValueError("Invalid activity number")
    number = float(value)
    if not math.isfinite(number) or number < 0 or (maximum is not None and number > maximum):
        raise ValueError("Activity number out of range")
    return number


def activity_candidate(activity, start, end):
    """A Timeline inference. Endpoints never become measured points or confirmed visits."""
    def endpoint(value):
        if value is None or value == "":
            return None, None
        lat, lon = coordinates(value)
        if not (-90 <= lat <= 90 and -180 <= lon <= 180):
            raise ValueError("Invalid activity endpoint")
        return lat, lon

    origin = endpoint(activity.get("start"))
    destination = endpoint(activity.get("end"))
    if start >= end or (origin[0] is None and destination[0] is None):
        raise ValueError("Expected a nonempty trip with at least one endpoint")
    top = activity.get("topCandidate")
    if top is None:
        top = {}
    label = top.get("type")
    if label is not None:
        if not isinstance(label, str):
            raise ValueError("Invalid activity label")
        label = label.strip() or None
    return ("activity_candidate", start.isoformat(), end.isoformat(), *origin, *destination,
            optional_number(activity.get("distanceMeters")),
            optional_number(activity.get("probability"), 1), label,
            optional_number(top.get("probability"), 1))


def extract(data, counts):
    """Preserve the segment and point index for every accepted candidate."""
    if isinstance(data, list):
        shape, items = "array", data
    elif isinstance(data, dict) and isinstance(data.get("semanticSegments"), list):
        shape, items = "semanticSegments", data["semanticSegments"]
    elif isinstance(data, dict) and isinstance(data.get("locations"), list):
        shape, items = "locations", data["locations"]
    else:
        raise ValueError("Unknown Timeline format")
    counts.update(shape=shape, segments=len(items), invalid=0, unsupported=0,
                  point=0, visit_candidate=0, activity_candidate=0)
    for i, item in enumerate(items):
        try:
            if not isinstance(item, dict):
                raise ValueError("Expected object")
            if shape == "locations":
                yield i, -1, record(item)
                continue
            has_activity = shape == "array" and bool(item.get("activity"))
            if not ("visit" in item or "timelinePath" in item or has_activity):
                counts["unsupported"] += 1
                continue
            start, end = instant(item["startTime"]), instant(item["endTime"])
            if end < start:
                raise ValueError("Reversed segment")
            if has_activity:
                try:
                    yield i, None, activity_candidate(item["activity"], start, end)
                except BAD:
                    counts["invalid"] += 1
            if "visit" in item:
                try:
                    place = item["visit"]["topCandidate"]["placeLocation"]
                    if start == end:
                        raise ValueError("Empty visit")
                    yield i, -1, event("visit_candidate", start, end, coordinates(place))
                except BAD:
                    counts["invalid"] += 1
            if "timelinePath" in item:
                points = item["timelinePath"]
                if not isinstance(points, list) or not points:
                    raise ValueError("Missing timeline path")
                for j, point in enumerate(points):
                    try:
                        yield i, j, path_point(point, start, end)
                    except BAD:
                        counts["invalid"] += 1
        except BAD:
            counts["invalid"] += 1


SCHEMA = """
CREATE TABLE IF NOT EXISTS exports(
  digest TEXT PRIMARY KEY, imported TEXT NOT NULL, original BLOB NOT NULL);
CREATE TABLE IF NOT EXISTS candidates(
  id INTEGER PRIMARY KEY, kind TEXT NOT NULL, start TEXT NOT NULL, end TEXT NOT NULL,
  lat REAL NOT NULL, lon REAL NOT NULL, UNIQUE(kind,start,end,lat,lon));
CREATE INDEX IF NOT EXISTS candidate_time ON candidates(start,end);
CREATE TABLE IF NOT EXISTS evidence(
  digest TEXT NOT NULL REFERENCES exports(digest), segment INTEGER NOT NULL,
  point INTEGER NOT NULL, candidate INTEGER NOT NULL REFERENCES candidates(id),
  PRIMARY KEY(digest,segment,point));
CREATE TABLE IF NOT EXISTS activity_candidates(
  id INTEGER PRIMARY KEY, start TEXT NOT NULL, end TEXT NOT NULL,
  start_lat REAL, start_lon REAL, end_lat REAL, end_lon REAL,
  distance_meters REAL, probability REAL, activity_type TEXT, type_probability REAL);
CREATE INDEX IF NOT EXISTS activity_time ON activity_candidates(start,end);
CREATE TABLE IF NOT EXISTS activity_evidence(
  digest TEXT NOT NULL REFERENCES exports(digest), segment INTEGER NOT NULL,
  candidate INTEGER NOT NULL REFERENCES activity_candidates(id), PRIMARY KEY(digest,segment));
"""


def read_export(path):
    # Accept an explicit local JSON file only, never a URL or an archive.
    path = Path(path)
    if path.suffix.lower() != ".json" or not stat.S_ISREG(path.lstat().st_mode):
        raise ValueError("Expected a regular JSON file")
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as f:
        return f.read()


def private_db(home):
    if home.is_symlink() or home.stat().st_uid != os.getuid() or home.stat().st_mode & 0o077:
        raise ValueError("Private owner directory required")
    path = home / "locations.sqlite3"
    if not path.exists():
        with os.fdopen(os.open(path, os.O_EXCL | os.O_WRONLY | os.O_CREAT, 0o600), "wb"):
            pass
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or info.st_mode & 0o077 or info.st_uid != os.getuid()):
        raise ValueError("Private location store required")
    return path


def index_activity(db, values, digest, segment):
    # The exports insert has already acquired the write transaction. IS compares
    # missing fields as equal on replays while keeping unknown distinct from zero.
    row = db.execute("""SELECT id FROM activity_candidates WHERE start=? AND end=?
        AND start_lat IS ? AND start_lon IS ? AND end_lat IS ? AND end_lon IS ?
        AND distance_meters IS ? AND probability IS ? AND activity_type IS ?
        AND type_probability IS ?""", values).fetchone()
    if row is None:
        candidate = db.execute("""INSERT INTO activity_candidates(start,end,start_lat,start_lon,
            end_lat,end_lon,distance_meters,probability,activity_type,type_probability)
            VALUES(?,?,?,?,?,?,?,?,?,?)""", values).lastrowid
    else:
        candidate = row[0]
    if digest is not None:
        db.execute("INSERT OR IGNORE INTO activity_evidence VALUES(?,?,?)", (digest, segment, candidate))
    return int(row is None)


def load(path, home=None):
    blob = read_export(path)
    counts = {}
    rows = extract(json.loads(blob), counts)
    first = next(rows, None)
    if first is None:
        raise ValueError("No supported observations")
    counts.update(stored=home is not None, new=0)
    with contextlib.closing(sqlite3.connect(private_db(home) if home else ":memory:")) as db:
        db.execute("PRAGMA foreign_keys=ON")
        db.executescript(SCHEMA)
        digest = hashlib.sha256(blob).hexdigest()
        with db:
            if home:
                db.execute("INSERT OR IGNORE INTO exports VALUES(?,?,?)",
                           (digest, datetime.now(UTC).isoformat(), blob))
            for i, j, obs in chain((first,), rows):
                counts[obs[0]] += 1
                if obs[0] == "activity_candidate":
                    counts["new"] += index_activity(db, obs[1:], digest if home else None, i)
                    continue
                cur = db.execute("INSERT OR IGNORE INTO candidates(kind,start,end,lat,lon) VALUES(?,?,?,?,?)", obs)
                counts["new"] += cur.rowcount
                if home:
                    db.execute("""INSERT OR IGNORE INTO evidence
                        SELECT ?,?,?,id FROM candidates
                        WHERE kind=? AND start=? AND end=? AND lat=? AND lon=?""",
                        (digest, i, j, *obs))
    counts["repeated"] = sum(counts[k] for k in ("point","visit_candidate","activity_candidate")) - counts["new"]
    return counts


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("file", type=Path)
    parser.add_argument("--store", action="store_true",
                        help="Keep the original and candidate index under ~/.pbhealth")
    args = parser.parse_args()
    try:
        report = load(args.file, Path.home() / ".pbhealth" if args.store else None)
    except (ValueError, OSError, sqlite3.Error, RecursionError):
        parser.exit(2, "Import failed. Check the export format, timestamps and private storage.\n")
    print(json.dumps(report, sort_keys=True))


if __name__ == "__main__":
    main()

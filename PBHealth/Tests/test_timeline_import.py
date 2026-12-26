import contextlib
import hashlib
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import timeline_import as timeline

START = "2020-01-02T00:00:00+08:00"
END = "2020-01-02T01:00:00+08:00"
VISIT = dict(startTime=START, endTime=END,
             visit={"topCandidate": {"placeLocation": "geo:1.5,-2.75"}})
PATH = dict(startTime=START, endTime=END, timelinePath=[
    {"point": "geo:1.25,-2.5", "durationMinutesOffsetFromStartTime": "15"}])


TRIP = dict(startTime=START, endTime=END, activity={
    "start":"geo:1.25,-2.5", "end":"geo:-3.125,4.75",
    "probability":"0.68", "distanceMeters":"412.25",
    "topCandidate":{"type":"walking", "probability":"0.93"}})


class TimelineTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.path = self.home / "example.json"
        self.db = self.home / "locations.sqlite3"

    def example(self, items):
        self.path.write_text(json.dumps(items))
        return self.path

    def test_preview(self):
        report = timeline.load(self.example([VISIT, PATH]))
        self.assertEqual(report["point"], 1)
        self.assertEqual(report["visit_candidate"], 1)
        self.assertFalse(report["stored"])
        self.assertFalse(self.db.exists())
        self.assertNotIn("1.25", str(report))

    def test_original_and_dedup_across_sources(self):
        original = self.example([VISIT, PATH]).read_bytes()
        self.assertEqual(timeline.load(self.path, self.home)["new"], 2)
        self.assertEqual(timeline.load(self.path, self.home)["repeated"], 2)
        path = dict(PATH, timelinePath=[{"point": "1.25°, -2.5°",
                     "time": "2020-01-01T16:15:00Z"}])
        other = {"semanticSegments": [path]}
        self.assertEqual(timeline.load(self.example(other), self.home)["new"], 0)
        self.assertEqual(self.db.stat().st_mode & 0o077, 0)
        with contextlib.closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM candidates").fetchone(), (2,))
            self.assertEqual(db.execute("SELECT count(*) FROM evidence").fetchone(), (3,))
            self.assertIn((original,), db.execute("SELECT original FROM exports").fetchall())
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
        self.assertFalse((self.home / "places.json").exists())
        self.assertFalse((self.home / "history.sqlite3").exists())

    def test_activity_separate_from_points_and_visits(self):
        segment = dict(VISIT, activity=TRIP["activity"], timelinePath=PATH["timelinePath"])
        raw = self.example([segment]).read_bytes()
        preview = timeline.load(self.path)
        self.assertEqual((preview["activity_candidate"], preview["visit_candidate"],
                          preview["point"], preview["new"]), (1, 1, 1, 3))
        self.assertFalse(self.db.exists())
        report = timeline.load(self.path, self.home)
        for private in ("walking", "1.25", "412.25", "0.93", "2020"):
            self.assertNotIn(private, json.dumps(report))
        self.assertEqual(timeline.load(self.path, self.home)["repeated"], 3)
        self.assertEqual(self.path.read_bytes(), raw)
        alias = dict(TRIP, startTime="2020-01-01T16:00:00Z",
                     activity=dict(TRIP["activity"], probability=0.68, distanceMeters=412.25))
        self.assertEqual(timeline.load(self.example([alias]), self.home)["new"], 0)
        with contextlib.closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM candidates").fetchone(), (2,))
            self.assertEqual(db.execute("""SELECT start,end,start_lat,start_lon,end_lat,end_lon,
                distance_meters,probability,activity_type,type_probability FROM activity_candidates""").fetchall(),
                [("2020-01-01T16:00:00+00:00","2020-01-01T17:00:00+00:00",
                  1.25,-2.5,-3.125,4.75,412.25,0.68,"walking",0.93)])
            self.assertEqual(db.execute("SELECT count(*) FROM activity_evidence").fetchone(), (2,))
            self.assertIn((raw,0), db.execute("""SELECT original,segment FROM exports
                JOIN activity_evidence USING(digest) JOIN activity_candidates ON candidate=id""").fetchall())
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
        self.assertFalse((self.home / "history.sqlite3").exists())
        self.assertFalse((self.home / "places.json").exists())

    def test_incomplete_activity_preserves_unknown_and_deduplicates(self):
        partial = dict(TRIP, activity={"start":"geo:1,-2"})
        zero = dict(TRIP, activity={"start":"geo:1,-2","distanceMeters":0,
                                     "topCandidate":{"probability":"0"}})
        other = dict(TRIP, activity={"start":"geo:1,-2","end":"geo:2,3"})
        counts = timeline.load(self.example([partial, zero, other, partial]), self.home)
        self.assertEqual((counts["new"], counts["repeated"]), (3,1))
        with contextlib.closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(db.execute("""SELECT end_lat,distance_meters,activity_type,type_probability
                FROM activity_candidates ORDER BY id""").fetchall(),
                [(None,None,None,None),(None,0,None,0),(2,None,None,None)])
            self.assertEqual(db.execute("SELECT count(*) FROM activity_evidence").fetchone(), (4,))

    def test_activity_backfills_previously_indexed_export(self):
        raw = self.example([PATH, TRIP]).read_bytes()
        digest = hashlib.sha256(raw).hexdigest()
        self.db.touch(mode=0o600)
        with contextlib.closing(sqlite3.connect(self.db)) as db, db:
            db.executescript("""CREATE TABLE exports(digest TEXT PRIMARY KEY, imported TEXT, original BLOB);
                CREATE TABLE candidates(id INTEGER PRIMARY KEY, kind TEXT, start TEXT, end TEXT,
                    lat REAL, lon REAL, UNIQUE(kind,start,end,lat,lon));
                CREATE TABLE evidence(digest TEXT, segment INTEGER, point INTEGER, candidate INTEGER,
                    PRIMARY KEY(digest,segment,point));""")
            db.execute("INSERT INTO exports VALUES(?,?,?)", (digest,"previous",raw))
            at = "2020-01-01T16:15:00+00:00"
            db.execute("INSERT INTO candidates VALUES(7,'point',?,?,1.25,-2.5)",(at,at))
            db.execute("INSERT INTO evidence VALUES(?,0,0,7)",(digest,))
        result = timeline.load(self.path,self.home)
        self.assertEqual((result["new"],result["repeated"]), (1,1))
        self.assertEqual(timeline.load(self.path,self.home)["new"], 0)
        with contextlib.closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(db.execute("SELECT imported,original FROM exports").fetchall(), [("previous",raw)])
            self.assertEqual(db.execute("SELECT candidate FROM evidence").fetchall(), [(7,)])
            self.assertEqual(db.execute("SELECT digest,segment FROM activity_evidence").fetchall(), [(digest,1)])

    def test_bad_activity_does_not_hide_valid_sibling_points(self):
        bad = [{"start":"geo:91,1"}, {"end":"geo:1,181"}, {"distanceMeters":"NaN"},
               {"distanceMeters":-1}, {"probability":True}, {"probability":"1.1"},
               {"topCandidate":{"probability":-0.1}}]
        segments = [dict(PATH,activity=dict(TRIP["activity"],**change)) for change in bad]
        counts = timeline.load(self.example(segments + [dict(TRIP,endTime=START)]))
        self.assertEqual((counts["point"], counts["activity_candidate"], counts["invalid"]), (7,0,8))

    def test_legacy_time_alias(self):
        item = dict(latitudeE7=1234, longitudeE7=-7777)
        data = {"locations": [dict(item, timestampMs="1577894400000"),
                              dict(item, timestamp=START)]}
        report = timeline.load(self.example(data))
        self.assertEqual((report["point"], report["repeated"]), (2, 1))

    def test_invalid_does_not_imply_presence(self):
        broken = [dict(VISIT, startTime=END), dict(VISIT, startTime=START[:19]),
                  dict(PATH, timelinePath=[
                      dict(point="geo:91,0", durationMinutesOffsetFromStartTime=10),
                      dict(point="geo:1,1", durationMinutesOffsetFromStartTime=70),
                      dict(point="geo:1,1", durationMinutesOffsetFromStartTime="NaN")]),
                  {"activity": {}}, VISIT]
        counts = timeline.load(self.example(broken))
        self.assertEqual((counts["invalid"], counts["unsupported"], counts["new"]), (5, 1, 1))
        for data in ([], [None], {"unrecognized": []}):
            with self.assertRaises(ValueError):
                timeline.load(self.example(data), self.home)
        self.assertFalse(self.db.exists())

    def test_reject_unsafe_destinations(self):
        self.example([PATH])
        link = self.home / "link.json"
        link.symlink_to(self.path)
        with self.assertRaises(ValueError):
            timeline.load(link)
        self.db.symlink_to(self.path)
        with self.assertRaises(ValueError):
            timeline.load(self.path, self.home)
        self.home.chmod(0o755)
        with self.assertRaises(ValueError):
            timeline.load(self.path, self.home)

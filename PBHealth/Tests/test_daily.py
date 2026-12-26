"""Synthetic records only. No network, credentials or default home."""
import concurrent.futures
import datetime as dt
import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "agent"))
import evidence as ev

DAY = "2026-01-03"


def clock(time, day=DAY):
    return dt.datetime.fromisoformat(day + "T" + time + "+00:00")


def event(kind, key, data, *, source="owner", day=DAY, zone="UTC", **extra):
    return dict(kind=kind, id=key, day=day, person="owner", zone=zone, source=source,
                version=1, recorded=clock("11:00", day).isoformat(), data=data) | extra


class Synthetic(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.now = clock("12:00")

    def put(self, e):
        with ev.store(self.home) as db:
            return ev.append(db, e, self.now)["status"]


class Versions(Synthetic):
    def test_duplicates_concurrency_and_void(self):
        item = event("statement", "one", {"meal": "lunch", "tea": 1})
        with concurrent.futures.ThreadPoolExecutor(5) as pool:
            self.assertCountEqual(pool.map(self.put, [item]*10), ["accepted"] + ["duplicate"]*9)
            choices = [dict(item, version=2, data=dict(meal="lunch", tea=i)) for i in (2, 3)]
            self.assertCountEqual(pool.map(self.put, choices), ["accepted", "conflict"])
        self.assertEqual(self.put(dict(item, version=3, void=True, data={})), "accepted")
        self.assertEqual(self.put(item), "duplicate")
        self.assertEqual(self.put(dict(item, version=4)), "conflict")
        with ev.store(self.home) as db:
            self.assertEqual(ev.active(db, DAY), [])
            self.assertEqual(len(ev.versions(db, DAY)), 3)
        self.assertEqual((self.home/"daily.sqlite3").stat().st_mode & 0o777, 0o600)

    def test_owner_timezone_and_versions(self):
        item = event("statement", "tea", {"meal":"lunch"}, zone="Asia/Shanghai")
        for invalid in (dict(item, person="visitor"), dict(item, recorded="2030-05-05T00:00Z"),
                        dict(item, version=True),dict(item, source="model")):
            with self.assertRaises(ValueError):
                self.put(invalid)
        self.assertEqual(self.put(item), "accepted")
        self.assertEqual(self.put(dict(item, version=3)), "conflict")
        self.assertEqual(self.put(dict(item, version=2, zone="UTC")), "conflict")
        self.assertEqual(self.put(dict(item, version=2, day="2026-01-02")), "conflict")

import daily


def walk(key="walk", **settings):
    return event("plan", key, {"windows": [[clock("12:00").isoformat(), clock("13:00").isoformat()]],
                               "topic": "walk", "enabled": True} | settings)


def ring(age=30, minutes=12, goal=39, **options):
    reported = clock("12:00")-dt.timedelta(minutes=age)
    return event("ring", "ring", dict(minutes=minutes, goal=goal, sample=reported.isoformat(),
                                       verified=True, complete=True, watch="test") | options,
                 recorded=reported.isoformat(), source="watch")


class Decisions(Synthetic):
    def apply(self, *events):
        for e in events:
            self.assertEqual(daily.apply(self.home, e, self.now)["status"], "accepted")
        return daily.query(self.home, DAY)

    def test_replay(self):
        summary = daily.replay(self.home)
        self.assertTrue(summary["passed"])
        result = daily.query(self.home, DAY)
        self.assertEqual(result["contacts"], [])
        self.assertEqual(result["current"]["walk"]["state"], "cancelled")
        self.assertEqual(result["current"]["review"]["execution"], None)
        self.assertEqual(result["current"]["meal"]["meals"]["lunch"]["rice_g"], 90)
        self.assertIsNone(result["current"]["meal"]["meals"]["lunch"]["tea_ml"])
        with self.assertRaises(ValueError):
            daily.replay(self.home)

    def test_eligible_and_reservation_across_channels(self):
        result = self.apply(ring(), walk())
        self.assertEqual(result["current"]["walk"]["state"], "eligible")
        with concurrent.futures.ThreadPoolExecutor(5) as pool:
            statuses = list(pool.map(lambda i: daily.reserve(self.home, DAY, "walk", str(i), self.now),
                                     range(10)))
        self.assertEqual(statuses.count(True), 1)
        self.assertEqual(self.apply(walk("review-invite", topic="review"))["current"]["review-invite"]["reason"],
                         "daily_limit")
        self.assertFalse(daily.reserve(self.home, DAY, "walk", "again", clock("00:00", "2026-01-04")))
        self.assertEqual(daily.query(self.home, DAY)["contacts"][0]["delivery"], "unknown")

    def test_stale_and_unverified(self):
        self.apply(walk())
        for i, item in enumerate([ring(31), ring(30, verified=False), ring(30, complete=False),
                                   ring(30, sample=clock("11:29").isoformat()), ring(30, watch=None)], 1):
            result = self.apply(dict(item, version=i))
            self.assertEqual(result["current"]["walk"]["state"], "silent")
        daily.tick(self.home, clock("00:01", "2026-01-04"))
        self.assertIsNone(daily.query(self.home, DAY)["current"]["review"]["goal_met"])

    def test_limits(self):
        self.apply(ring(), walk())
        for i, key in enumerate(("discomfort", "conflict", "refused", "paused", "quiet", "answered"), 1):
            result = self.apply(event("limits", "conditions", {key:True}, version=i))
            self.assertEqual(result["current"]["walk"]["reason"], key)
            self.assertFalse(daily.reserve(self.home, DAY, "walk", "phone", self.now))

    def test_estimates_and_corrections(self):
        photo = event("observation", "p", dict(meal="lunch", seen=["vegetables"]), source="photo")
        ref = event("reference", "cup", dict(meal="lunch", scene="home", cup="mug", capacity_ml=250))
        said = event("statement", "said", dict(meal="lunch", vegetables=True, tea=1, scene="home", cup="mug"))
        def meal(*items):
            return self.apply(*items)["current"]["meal"]["meals"]["lunch"]
        self.assertIsNone(meal(photo, ref)["vegetables"])
        self.assertIsNone(meal(said)["tea_ml"])
        self.assertEqual(meal(dict(ref, version=2, data=ref["data"] | {"usual_ml":200}))["tea_ml"], 200)
        correction = dict(said, version=2, data=said["data"] | dict(vegetables=False, scene="office"))
        self.assertIsNone(meal(correction)["tea_ml"])
        self.assertFalse(meal()["vegetables"])
        self.assertEqual(meal(dict(correction, version=3, data=correction["data"] |
                                   dict(compare_ml=200, tea=.5)))["tea_ml"], 100)
        self.assertEqual(meal(event("measurement", "weighed", dict(meal="lunch", actual_ml=84),
                                    source="measured"))["tea_ml"], 84)
        self.assertEqual(meal(dict(said, version=4, void=True, data={}))["tea_ml"], 84)
        self.assertIsNone(meal()["vegetables"])

    def test_goal_unchanged_without_owner_confirmation(self):
        proposal = event("proposal", "opt", dict(target="earlier rest", expires=clock("14:00").isoformat(),
                                                   starts="2026-01-04"))
        confirm = event("confirmation","ok",dict(proposal="opt", version=1, expected=0, accepted=True))
        self.assertEqual(self.apply(proposal, dict(confirm,id="skip",data=confirm["data"] | {"accepted":False}))["goals"], [])
        result = self.apply(confirm, dict(confirm, id="echo"))
        self.assertEqual(len(result["goals"]), 1)
        self.assertIsNone(result["current"]["goal"]["effective"])


class Files(Synthetic):
    def packet(self, generated, **fields):
        packet = dict(schemaVersion="0.1", source="HealthKit", generatedAt=generated.isoformat(),
                      timeZone="UTC", days=[dict({"date":DAY, "partial":True, "metrics":{}}, **fields)])
        path = self.home/"snapshot.json"
        path.touch(mode=0o600)
        path.write_text(json.dumps(packet))

    def test_idle_and_isolated_cli(self):
        import subprocess
        script = Path(daily.__file__)
        for _ in range(2):
            out = subprocess.check_output([sys.executable,"-I","-B",str(script),"tick","--home",str(self.home)])
            self.assertEqual(json.loads(out), {"pending":0, "ingested":0})
        self.assertEqual(daily.query(self.home, DAY)["evidence"], [])
        self.assertFalse((self.home/"synthetic-only").exists())
        with self.assertRaises(ValueError):
            daily.tick(self.home, dt.datetime.now())
        with self.assertRaises(ValueError):
            daily.replay(self.home)

    def test_ring_replay_hiking_and_empty_reads(self):
        self.packet(self.now, metrics={"exercise_minutes":dict(unit="min", method="sum", state="noData")})
        self.assertEqual(daily.tick(self.home, self.now)["ingested"], 0)
        daily.apply(self.home, walk(), self.now)
        now = clock("12:01")
        self.packet(now, ring=dict(date=DAY, goal=42, minutes=39), hikingMinutes=30)
        self.assertFalse(daily.reserve(self.home, DAY, "walk", "phone", now))
        self.assertEqual(daily.query(self.home, DAY)["current"]["activity"]["minutes"], 39)
        now = clock("12:05")
        self.packet(now, ring=dict(date=DAY, goal=42, minutes=42))
        self.assertEqual(daily.tick(self.home, now)["ingested"], 1)
        self.packet(clock("12:00"), ring=dict(date=DAY, goal=42, minutes=1))
        self.assertEqual(daily.tick(self.home, now)["ingested"], 0)
        self.assertEqual(daily.query(self.home, DAY)["current"]["walk"]["state"], "cancelled")
        self.packet(clock("12:08"), ring=dict(date=DAY, goal=42, minutes=42))
        self.assertEqual(daily.tick(self.home, clock("12:08"))["ingested"], 0)
        self.assertEqual(daily.query(self.home, DAY)["current"]["activity"]["query"], now.isoformat())

    def test_history_overnight_tombstone_and_nap(self):
        import history_store
        import uuid
        self.packet(self.now)
        def sample(a,b,v):
            return dict(id=str(uuid.uuid4()), start=a.timestamp(), end=b.timestamp(), value=v,
                        unit="category", source="synthetic", device="AppleWatch")
        sleep = sample(clock("23:00","2026-01-02"),clock("02:30"),3)
        overlap = sample(clock("00:30"),clock("01:00"),2)
        nap = sample(clock("13:30"),clock("14:00"),5)
        now = clock("15:00")
        page = dict(kind="sleep",samples=[sleep,overlap,nap],deleted=[],complete=True)
        history_store.accept(self.home, page)
        self.assertEqual(daily.tick(self.home, now)["ingested"], 3)
        result = daily.query(self.home, DAY)["current"]["sleep"]
        self.assertEqual(result["observed_minutes"], 180)
        self.assertEqual(len(result["naps"]), 1)
        history_store.accept(self.home, dict(page, samples=[], deleted=[sleep["id"]]))
        daily.tick(self.home, now)
        history_store.accept(self.home, page)
        self.assertEqual(daily.tick(self.home, now)["ingested"], 0)
        self.assertIsNone(daily.query(self.home, DAY)["current"]["sleep"]["observed_minutes"])

    def test_no_plan_revival(self):
        daily.apply(self.home, walk(), self.now)
        daily.apply(self.home, ring(), self.now)
        daily.apply(self.home, dict(walk(),data={},version=2,void=True), self.now)
        self.assertFalse(daily.reserve(self.home, DAY, "walk", "phone", self.now))
        self.assertEqual(daily.query(self.home, DAY)["current"]["walk"]["state"], "withdrawn")

    def test_older_packet_after_identical_refresh_and_restart(self):
        for minute, minutes in (("12:00", 35), ("12:20", 35), ("12:10", 11)):
            self.packet(clock(minute), ring=dict(date=DAY, goal=35, minutes=minutes))
            daily.tick(self.home, clock("12:25"))
        result = daily.query(self.home, DAY)
        self.assertTrue(result["current"]["activity"]["met"])
        self.assertEqual(len(result["evidence"]), 1)

    def test_late_withdrawal_rechecks_review(self):
        self.put(event("statement", "meal", dict(tea=1, meal="lunch")))
        tomorrow = clock("00:02", "2026-01-04")
        daily.tick(self.home, tomorrow)
        daily.apply(self.home, event("statement", "meal", {}, version=2, void=True), tomorrow)
        self.assertEqual(daily.query(self.home, DAY)["current"]["review"]["meals"], {})

    def test_protect_local_day_and_quiet_hours(self):
        daily.apply(self.home, walk("ask", topic="question"), self.now)
        self.assertTrue(daily.reserve(self.home, DAY, "ask", "app", self.now))
        self.assertTrue(daily.delivered(self.home, DAY, "ask", self.now))
        self.assertFalse(daily.delivered(self.home, DAY, "ask", self.now))
        late = clock("23:30")
        other = event("plan","invite",dict(topic="review",enabled=True,
                      windows=[["2026-01-03T23:00Z","2026-01-03T23:59Z"]]), day="2026-01-04",
                      zone="Asia/Shanghai",recorded=late.isoformat())
        daily.apply(self.home, other, late)
        self.assertFalse(daily.reserve(self.home, "2026-01-04", "invite", "web", late))

    def test_cross_zone_night_and_overlap(self):
        e = event("stage", "night", dict(stage="rem",start="2026-01-02T15:30Z",end="2026-01-02T16:30Z"),
                  source="watch", zone="Asia/Shanghai")
        daily.apply(self.home, e, self.now)
        self.assertEqual(daily.query(self.home, DAY)["current"]["sleep"]["observed_minutes"], 60)
        self.assertEqual(daily.query(self.home, "2026-01-02")["evidence"], [])

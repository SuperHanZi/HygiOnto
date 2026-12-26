"""Independent synthetic slice of the public snapshot and history formats."""
import datetime as dt
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "agent"))
import daily
import day_report
import history_store

UTC = dt.timezone.utc
DAY = "2026-01-03"


def at(hour, day=DAY):
    return dt.datetime.fromisoformat(f"{day}T{hour}+00:00")


class Water(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.now = at("12:00")
        self.uid = str(uuid.uuid4())

    def packet(self, value, *, time="11:55", zone="UTC", ring=False):
        row = dict(date=DAY, partial=True, metrics={})
        if value != "missing":
            row["metrics"]["dietary_water"] = dict(value=value, state="observed" if value is not None else "noData",
                unit="ml", method="healthkit_daily_sum", sources=["secret-writer"])
        if ring:
            row["ring"] = dict(date=DAY, goal=30, minutes=30)
        p = self.home/"snapshot.json"
        p.touch(mode=0o600)
        p.write_text(json.dumps(dict(schemaVersion="0.1", source="HealthKit", timeZone=zone,
                                     generatedAt=at(time).isoformat(), days=[row])))

    def history(self, value, *, uid=None, manual=True, hour="10:00", day=DAY):
        row = dict(id=uid or self.uid, start=at(hour,day).timestamp(), end=at(hour,day).timestamp(),
                   value=value, unit="ml", device="iPhone", source="secret-writer")
        if manual is not None:
            row["manual"] = manual
        history_store.accept(self.home, dict(kind="dietary_water", provenance=1, samples=[row] if value else [],
                                            deleted=[] if value else [uid or self.uid], complete=True))

    def read(self):
        daily.tick(self.home, self.now)
        return daily.query(self.home, DAY)["current"]

    def test_manual_reconcile_and_no_duplicate(self):
        self.packet(255)
        self.history(255)
        self.history(255)
        result = self.read()
        self.assertEqual(result["meal"]["meals"], {})
        info = result["water"]
        self.assertEqual((info["summary_ml"], info["history_ml"], info["comparison"]), (255,255,"match"))
        self.assertTrue(info["records"][0]["manual"])
        self.assertEqual(info["verified"], [])
        self.assertEqual(daily.tick(self.home,self.now)["ingested"], 0)
        self.assertIn("secret-writer", json.dumps(daily.query(self.home,DAY)["evidence"]))
        html = day_report.report(self.home,DAY)
        for text in ("饮水", "手工录入", "明细与汇总相符", "255 毫升", "10:00", "已核量未知"):
            self.assertIn(text,html)
        for text in ("510 毫升","secret-writer","实测 255","已核对 1 餐"):
            self.assertNotIn(text,html)

    def test_late_deletion_correction_and_older_snapshot(self):
        self.packet(340)
        self.history(240)
        self.history(100, uid=str(uuid.uuid4()),manual=None,hour="08:00")
        self.assertEqual(self.read()["water"]["comparison"],"match")
        self.history(None)
        self.history(240)
        info=self.read()["water"]
        self.assertEqual((info["history_ml"],info["comparison"]),(100,"different"))
        self.assertIn("不一致", day_report.report(self.home,DAY))
        self.packet(100,time="11:56")
        self.assertEqual(self.read()["water"]["comparison"],"match")
        self.packet(340)
        self.assertEqual(self.read()["water"]["summary_ml"],100)
        self.packet(None,time="11:58")
        self.assertIsNone(self.read()["water"]["summary_ml"])

    def test_value_preserved_separately_from_measurement_and_estimate(self):
        self.packet(200)
        self.history(200)
        e = dict(kind="water", person="owner", source="owner", day=DAY, zone="UTC",
                 version=1, id="my-drink", recorded=at("11:30").isoformat())
        daily.apply(self.home,dict(e,data=dict(value=200,unit="ml",evidence="confirmed_by_owner")), self.now)
        daily.apply(self.home,dict(e,id="cup",data=dict(value=125,unit="ml",evidence="estimated")),self.now)
        info=self.read()["water"]
        self.assertEqual(info["verified"][0]["value"],200)
        self.assertEqual(info["estimates"][0]["value"],125)
        self.assertEqual(info["history_ml"],200)
        html=day_report.report(self.home,DAY)
        for text in ("本人核量 200 毫升","暂估 125 毫升","不相加"):
            self.assertIn(text,html)
        for text in ("400 毫升","525 毫升","实测 200"):
            self.assertNotIn(text,html)
        with self.assertRaises(ValueError):
            daily.apply(self.home,dict(e,id="wrong",data=dict(value=200,unit="ml",evidence="measured")),self.now)
        daily.apply(self.home,dict(e,id="cup",version=2,void=True,data={}),self.now)
        self.assertEqual(self.read()["water"]["estimates"],[])

    def test_backward_compatible_same_packet_and_day_slice(self):
        self.packet("missing",ring=True)
        self.read()
        self.now += dt.timedelta(days=7)
        self.packet(180,ring=True)
        self.history(180)
        self.history(350,uid=str(uuid.uuid4()),day="2026-01-02")
        result=self.read()
        self.assertTrue(result["activity"]["met"])
        self.assertEqual(result["review"]["water"]["history_ml"],180)
        self.assertEqual(daily.query(self.home,"2026-01-02")["evidence"],[])
        with sqlite3.connect(self.home/"daily.sqlite3") as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0],1)
        self.history(None)
        self.assertIsNone(self.read()["water"]["history_ml"])

    def test_midnight_sleep_and_water_local_day(self):
        self.packet(70, time="08:00", zone="Asia/Shanghai")
        self.history(70,hour="16:30",day="2026-01-02")
        row = dict(id=str(uuid.uuid4()), start=at("15:00","2026-01-02").timestamp(),
                   end=at("00:00").timestamp(), value=3, unit="category", device="AppleWatch", source="test")
        history_store.accept(self.home,dict(kind="sleep",samples=[row],deleted=[],complete=True))
        result=self.read()
        self.assertEqual(result["water"]["comparison"],"match")
        self.assertEqual(result["sleep"]["observed_minutes"],540)
        self.assertNotIn("sleep",daily.query(self.home,"2026-01-02")["current"])

    def test_single_day_summary_and_unknown(self):
        self.packet(255)
        info = self.read()["water"]
        self.assertEqual(info["summary_ml"],255)
        self.assertEqual(info["comparison"],"unknown")
        self.assertIsNone(info["history_ml"])
        html = day_report.report(self.home,DAY)
        self.assertIn("当日累计",html)
        self.assertIn("已核量未知",html)
        self.assertNotIn("已核对 1 餐",html)
        self.packet(None,time="11:57")
        self.assertIsNone(self.read()["water"]["summary_ml"])

    def test_coincident_sources_and_late_provenance(self):
        self.packet(80)
        sample = dict(id=self.uid, start=at("09:00").timestamp(), end=at("09:00").timestamp(),
                      value=80, unit="ml", device="iPhone", source="test")
        page = dict(kind="dietary_water", samples=[sample], deleted=[], complete=False)
        history_store.accept(self.home,page)
        self.assertIsNone(self.read()["water"]["records"][0]["manual"])
        sample["manual"] = True
        history_store.accept(self.home,dict(page,provenance=1))
        self.assertTrue(self.read()["water"]["records"][0]["manual"])
        self.history(80,hour="09:00",uid=str(uuid.uuid4()))
        info = self.read()["water"]
        self.assertEqual(len(info["records"]),2)
        self.assertIsNone(info["history_ml"])
        self.assertEqual(info["comparison"], "unknown")

    def test_snapshot_sleep_noon_boundary(self):
        self.now = at("16:00")
        self.packet(190)
        row = dict(id=str(uuid.uuid4()), start=at("11:45").timestamp(),end=at("12:15").timestamp(),
                   value=4, unit="category",device="AppleWatch",source="test")
        history_store.accept(self.home,dict(kind="sleep",samples=[row],deleted=[],complete=True))
        sleep = self.read()["sleep"]
        self.assertEqual(sleep["observed_minutes"],15)
        self.assertEqual(len(sleep["naps"]),1)

    def test_idle_decision_compatibility_and_real_withdrawal(self):
        plan = dict(kind="plan",person="owner",source="owner",day=DAY,zone="UTC",version=1,
                    recorded=self.now.isoformat(),id="pending",data=dict(topic="walk",enabled=True,
                    windows=[["2026-01-03T13:00Z","2026-01-03T14:00Z"]]))
        daily.apply(self.home,plan,self.now)
        before = daily.query(self.home,DAY)
        self.assertNotIn("water",before["current"])
        self.assertNotIn("bounds",before["current"]["sleep"])
        self.assertEqual(daily.tick(self.home,self.now)["pending"],1)
        self.assertEqual(before,daily.query(self.home,DAY))
        water = dict(plan,id="glass",kind="water",data=dict(value=110,unit="ml",evidence="estimated"))
        daily.apply(self.home,water,self.now)
        daily.apply(self.home,dict(water,version=2,void=True,data={}),self.now)
        final = daily.query(self.home,DAY)
        self.assertEqual(len([r for r in final["timeline"] if r["topic"]=="water"]),2)
        self.assertEqual(final["current"]["water"]["estimates"],[])
        daily.tick(self.home,self.now)
        self.assertEqual(final,daily.query(self.home,DAY))

    def test_existing_derived_bounds_do_not_rewrite_a_decision(self):
        e = dict(kind="sleep_note",person="owner",source="owner",day=DAY,zone="UTC",version=1,
                 recorded=self.now.isoformat(),id="s",data=dict(awakenings_reported=1))
        daily.apply(self.home,e,self.now)
        with sqlite3.connect(self.home/"daily.sqlite3") as db:
            row = json.loads(db.execute("SELECT result FROM decisions WHERE topic='sleep'").fetchone()[0])
            row["bounds"] = None
            db.execute("UPDATE decisions SET result=? WHERE topic='sleep'",(daily.ev.encode(row),))
        before = daily.query(self.home,DAY)
        self.assertEqual(self.read()["sleep"],before["current"]["sleep"])
        self.assertEqual(before,daily.query(self.home,DAY))
        daily.apply(self.home,dict(e,version=2,data=dict(awakenings_reported=2)),self.now)
        after = daily.query(self.home,DAY)
        self.assertEqual(len(after["timeline"]),len(before["timeline"])+1)
        self.assertEqual(after["current"]["sleep"]["basis"],{"s":2})

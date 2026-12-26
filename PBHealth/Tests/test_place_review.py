import datetime as dt
import json
import pathlib
import sys
import tempfile
import unittest
import uuid

sys.path.insert(0,str(pathlib.Path(__file__).resolve().parents[1]/"agent"))
from history_store import accept,database
from place_review import comparisons, place_view, parse_stays, watch_groups

UTC=dt.timezone.utc
D=dt.datetime(2024,4,10,tzinfo=UTC)
STAY=dict(place="<demo>",arrive=D.isoformat(),depart=(D+dt.timedelta(days=1)).isoformat(),
          zone="UTC",evidence="owner_confirmed")
def record(day,hour,v,source="com.apple.health.mockA",model="Watch6,1"):
    t=(D+dt.timedelta(days=day,hours=hour)).timestamp()
    return dict(id=str(uuid.uuid4()),unit="%",start=t,end=t,value=v,source=source,device="AppleWatch",watchModel=model)

class PlaceTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home=pathlib.Path(tmp.name)
        self.samples=[record(day,hour,95 if day<0 else 96) for day in (-3,-2,-1,1,2,3) for hour in [1,2]]
        self.samples.extend([record(0,hour,91) for hour in [1,2,3]])
    def ingest(self,samples,deleted=None,complete=True):
        accept(self.home,dict(kind="oxygen_saturation",samples=samples,deleted=deleted or [],provenance=1,complete=complete))
    def compare(self,stays=None):
        intervals=parse_stays(stays if stays is not None else [STAY])
        with database(self.home) as db:
            groups,excluded=watch_groups(db)
        return comparisons(groups,intervals,0),excluded
    def test_same_source_same_period(self):
        other=[record(0,2,99,"com.apple.health.mockB"),record(0,3,99,model="Watch7,2"),
               record(0,2,99,"com.apple.sharedApp"),dict(record(0,2,99),manual=True),
               record(0,2,101),record(0,14,82)]
        self.ingest(self.samples+other)
        results,excluded=self.compare()
        self.assertEqual(excluded,3)
        comparable=[r for r in results if r["comparable"]]
        self.assertEqual(len(comparable),1)
        row=comparable[0]
        self.assertEqual((row["before"]["median"],row["during"]["median"],row["after"]["median"]),(95,91,96))
        self.assertEqual(row["during"]["n"],3)
        self.assertEqual(row["hour"],0)
        self.assertEqual(row["before"]["days"],3)
    def test_manual_missing_is_distinct_and_deletion_hides(self):
        rows=self.samples
        self.ingest([{k:v for k,v in r.items() if k!="watchModel"} for r in rows])
        self.ingest(rows)
        self.ingest(rows)
        with database(self.home) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM samples").fetchone()[0],len(rows))
            self.assertEqual(db.execute("SELECT count(*) FROM watch_models").fetchone()[0],len(rows))
        self.ingest([],deleted=[rows[-1]["id"]])
        self.ingest(rows)
        results,_=self.compare()
        self.assertFalse(any(r["comparable"] for r in results))
        self.assertEqual(results[0]["during"]["n"],2)
    def test_timing_exclusions_and_clipping(self):
        self.ingest(self.samples+[record(0,4,72)])
        intervals=[dict(STAY,depart=(D+dt.timedelta(hours=4)).isoformat(),evidence="calendar_plan")]
        rows,_=self.compare(intervals)
        self.assertEqual(rows[0]["during"]["n"],3)
        self.assertFalse(rows[0]["comparable"])
        other=dict(STAY,arrive=(D-dt.timedelta(days=2)).isoformat(),depart=(D-dt.timedelta(days=1)).isoformat())
        rows,_=self.compare([STAY,other])
        self.assertEqual(rows[0]["before"]["days"],2)
        self.assertFalse(rows[0]["comparable"])
    def test_bad_interval_and_unsafe_device(self):
        for attrs in [dict(evidence="inferred"),dict(arrive="2024-04-10"),dict(depart=D.isoformat())]:
            with self.assertRaises(ValueError): parse_stays([dict(STAY,**attrs)])
        with self.assertRaises(ValueError): parse_stays([STAY,STAY])
        for meta in (dict(watchModel="serial"),dict(device="iPhone")):
            with self.assertRaises(ValueError): self.ingest([dict(self.samples[0],**meta)])
    def test_plans_remain_plans_and_private_data_not_exposed(self):
        path=self.home/"places.json"
        path.write_text(json.dumps(dict(stays=[dict(STAY,evidence="calendar_plan")])))
        path.chmod(0o600)
        self.ingest(self.samples)
        with database(self.home) as db:
            page=place_view(db,self.home,"2024-04-22")
        self.assertIn("日历计划",page)
        self.assertIn("未确认到访",page)
        self.assertIn("&lt;demo&gt;",page)
        self.assertIn("Watch6,1",page)
        self.assertNotIn("com.apple.health.mockA",page)
        self.assertNotIn("所在地已确认",page)
        self.assertNotIn(self.samples[0]["id"],page)
    def test_do_not_claim_partial_archive_complete(self):
        self.ingest(self.samples,complete=False)
        with database(self.home) as db:
            self.assertIn("等待血氧",place_view(db,self.home,"2024-04-22"))

    def test_timeline_overlap_is_not_presence(self):
        sys.path.insert(0,str(pathlib.Path(__file__).resolve().parents[1]/"scripts"))
        from timeline_import import load
        from place_review import timeline_context
        end=D+dt.timedelta(days=1)
        item=dict(startTime=D.isoformat(),endTime=end.isoformat(),timelinePath=[
            {"point":"geo:1.23456,2.34567","time":t.isoformat()} for t in [D,end]])
        def visit(a,b):
            return dict(startTime=a.isoformat(),endTime=b.isoformat(),
                        visit={"topCandidate":{"placeLocation":"geo:1.23456,2.34567"}})
        sample=[item,visit(D-dt.timedelta(hours=1),D),visit(D-dt.timedelta(hours=1),end)]
        path=self.home/"example.json"
        path.write_text(json.dumps(sample))
        load(path,self.home)
        load(path,self.home)
        stays=parse_stays([STAY])
        text=timeline_context(self.home,stays,[dict(place="<unknown>",period="?",evidence="owner_recollection")])
        self.assertIn("轨迹点 1 个，候选停留 1 段",text)
        self.assertIn("尚未核实地点",text)
        self.assertIn("&lt;unknown&gt;",text)
        self.assertNotIn("1.23456",text)
        self.assertNotIn("<demo>",text)
        target=self.home/"locations.sqlite3"
        target.chmod(0o644)
        self.assertIn("未能核验",timeline_context(self.home,stays,[]))

    def test_timeline_counts_trips_separately_and_gaps_use_beijing_days(self):
        sys.path.insert(0,str(pathlib.Path(__file__).resolve().parents[1]/"scripts"))
        from timeline_import import load
        from place_review import timeline_context
        def at(hours): return (D+dt.timedelta(hours=hours)).isoformat()
        def trip(a,b):
            return dict(startTime=at(a),endTime=at(b),activity={
                "start":"geo:67.12345,1","end":"geo:68.98765,1",
                "topCandidate":{"type":"private-label"}})
        path=self.home/"synthetic.json"
        points=dict(startTime=at(0),endTime=at(112),timelinePath=[
            dict(point="geo:12.56789,3",time=at(hour)) for hour in (0,15,16,112)])
        visit=dict(startTime=at(-1),endTime=at(1),visit={
            "topCandidate":{"placeLocation":"geo:11.12345,0"}})
        # The two trips touching the window at an endpoint must stay outside.
        data=[points,visit,trip(-1,0),trip(2,16),trip(24,26)]
        path.write_text(json.dumps(data+data))
        load(path,self.home)
        stays=parse_stays([STAY,dict(STAY,place="empty",arrive=at(48),depart=at(72)),
                           dict(STAY,place="plan",arrive=at(72),depart=at(96),evidence="calendar_plan")])
        text=timeline_context(self.home,stays,[])
        self.assertIn("去重合计 8 项",text)
        self.assertIn("轨迹点 4 个，候选停留 1 段，候选行程 3 段",text)
        self.assertIn("有轨迹点 3 天",text)
        self.assertIn("连续 3 天无轨迹点",text)
        self.assertIn("2024-04-12 至 2024-04-14",text)
        self.assertIn("轨迹点 3 个，候选停留 1 段，候选行程 1 段",text)
        self.assertIn("轨迹点 0 个，候选停留 0 段，候选行程 0 段",text)
        self.assertIn("不能据此判断未到访",text)
        for raw in ("plan","private-label","12.56789","67.12345","68.98765","11.12345"):
            self.assertNotIn(raw,text)

    def test_trip_only_export_does_not_supply_points(self):
        sys.path.insert(0,str(pathlib.Path(__file__).resolve().parents[1]/"scripts"))
        from timeline_import import load
        from place_review import timeline_context
        path=self.home/"synthetic.json"
        path.write_text(json.dumps([dict(startTime=D.isoformat(),endTime=(D+dt.timedelta(days=2)).isoformat(),
                                         activity={"start":"geo:12.56789,0"})]))
        load(path,self.home)
        text=timeline_context(self.home,[],[])
        self.assertIn("去重合计 1 项",text)
        self.assertIn("有轨迹点 0 天",text)
        self.assertIn("连续 3 天无轨迹点",text)
        self.assertIn("候选行程 1 段",text)
        self.assertNotIn("12.56789",text)
        self.ingest(self.samples,complete=False)
        with database(self.home) as db:
            page=place_view(db,self.home,"2024-04-22")
        self.assertIn("等待血氧",page)
        self.assertIn("候选行程 1 段",page)

    def test_legacy_timeline_is_read_only_and_marks_unindexed_activity(self):
        from contextlib import closing
        import sqlite3
        from place_review import timeline_context
        target=self.home/"locations.sqlite3"
        target.touch(mode=0o600)
        with closing(sqlite3.connect(target)) as db, db:
            db.executescript("""CREATE TABLE exports(original BLOB);
                CREATE TABLE candidates(kind TEXT,start TEXT,end TEXT);
                INSERT INTO exports VALUES('private-blob');""")
            db.execute("INSERT INTO candidates VALUES('point',?,?)",(D.isoformat(),D.isoformat()))
        before=target.read_bytes()
        text=timeline_context(self.home,parse_stays([STAY]),[])
        self.assertIn("去重合计 1 项",text)
        self.assertIn("候选行程未建索引",text)
        self.assertIn("有轨迹点 1 天",text)
        self.assertIn("每天都有轨迹点",text)
        self.assertNotIn("private-blob",text)
        self.assertEqual(target.read_bytes(),before)

    def test_chart_only_for_matched_groups(self):
        from place_review import chart,label
        self.ingest(self.samples)
        rows,_=self.compare()
        self.assertIn("Series 6",chart(rows[0]))
        self.assertIn("Watch6,1",chart(rows[0]))
        self.assertEqual(chart(dict(rows[0],comparable=False)),"")
        self.assertNotIn("Series",label(("demo","Watch99,99")))

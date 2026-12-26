import json, pathlib, tempfile, unittest, uuid
from test_contract import fixture
from history_store import accept,database,check_ring

class HistoryTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home=pathlib.Path(tmp.name)
        self.record=dict(id=str(uuid.uuid4()),start=1000,end=1200,unit="steps",value=3,source="synthetic",device="AppleWatch")
        self.page=dict(kind="steps",samples=[self.record],deleted=[],complete=False)

    def test_old_database_upgrade_long_read_concurrent_commit_and_live_backup(self):
        import contextlib,sqlite3
        path=self.home/"history.sqlite3"
        path.touch(mode=0o600)
        with contextlib.closing(sqlite3.connect(path)) as old, old:
            old.execute("CREATE TABLE progress(kind TEXT PRIMARY KEY, refreshed TEXT, complete INTEGER)")
            old.execute("INSERT INTO progress VALUES('old','before',1)")
        accept(self.home,self.page)
        with contextlib.closing(sqlite3.connect(path.as_uri()+"?mode=ro",uri=True)) as reader:
            reader.execute("BEGIN")
            self.assertEqual(reader.execute("PRAGMA journal_mode").fetchone(),("wal",))
            self.assertEqual(reader.execute("SELECT count(*) FROM samples").fetchone(),(1,))
            with database(self.home) as writer:
                self.assertEqual(writer.execute("PRAGMA synchronous").fetchone(),(2,))
                self.assertEqual(writer.execute("SELECT refreshed FROM progress WHERE kind='old'").fetchone(),("before",))
                writer.execute("INSERT INTO progress VALUES('new','after',1)")
            self.assertIsNone(reader.execute("SELECT 1 FROM progress WHERE kind='new'").fetchone())
            for suffix in ("","-wal","-shm"):
                self.assertEqual((self.home/("history.sqlite3"+suffix)).stat().st_mode & 0o777,0o600)
            target=self.home/"hot.sqlite3"
            target.touch(mode=0o600)
            with contextlib.closing(sqlite3.connect(path.as_uri()+"?mode=ro",uri=True)) as fresh, \
                    contextlib.closing(sqlite3.connect(target)) as backup:
                fresh.backup(backup,pages=32)
                self.assertEqual(backup.execute("PRAGMA quick_check").fetchone(),("ok",))
                self.assertEqual(backup.execute("SELECT refreshed FROM progress WHERE kind='new'").fetchone(),("after",))
            reader.rollback()
            self.assertEqual(reader.execute("SELECT count(*) FROM progress WHERE kind='new'").fetchone(),(1,))

    def test_unavailable_wal_keeps_durable_rollback_journal(self):
        from unittest.mock import patch
        with patch("history_store.sqlite3.sqlite_version_info",(3,51,2)):
            accept(self.home,self.page)
            with database(self.home) as db:
                self.assertEqual(db.execute("PRAGMA journal_mode").fetchone(),("delete",))
                self.assertEqual(db.execute("PRAGMA synchronous").fetchone(),(2,))
                self.assertEqual(db.execute("SELECT count(*) FROM samples").fetchone(),(1,))

    def test_busy_legacy_read_postpones_wal_until_next_connection(self):
        import sqlite3,contextlib
        from unittest.mock import patch
        with patch("history_store.sqlite3.sqlite_version_info",(3,51,2)):
            accept(self.home,self.page)
        with contextlib.closing(sqlite3.connect(self.home/"history.sqlite3")) as reader:
            reader.execute("BEGIN")
            reader.execute("SELECT count(*) FROM samples").fetchone()
            with database(self.home) as writer:
                self.assertEqual(writer.execute("PRAGMA journal_mode").fetchone(),("delete",))
                self.assertEqual(writer.execute("PRAGMA busy_timeout").fetchone(),(15000,))
        with database(self.home) as writer:
            self.assertEqual(writer.execute("PRAGMA journal_mode").fetchone(),("wal",))

    def test_refuse_unsafe_history_sidecars(self):
        side=self.home/"history.sqlite3-wal"
        side.symlink_to(self.home/"foreign")
        with self.assertRaises(ValueError):
            accept(self.home,self.page)
        self.assertFalse((self.home/"foreign").exists())

    def test_replay_delete_and_retry(self):
        for i in range(2): accept(self.home,self.page)
        with database(self.home) as db:
            self.assertEqual(db.execute("SELECT sum(amount) FROM samples").fetchone()[0],3)
        accept(self.home,dict(kind="steps",samples=[],deleted=[self.record["id"]],complete=True))
        accept(self.home,self.page)
        with database(self.home) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM samples WHERE removed=0").fetchone()[0],0)
        self.assertEqual((self.home/"history.sqlite3").stat().st_mode & 0o777,0o600)

    def test_atomic(self):
        with self.assertRaises(ValueError): accept(self.home,{**self.page,"samples":[self.record,dict(self.record,unit="mg")]})
        with database(self.home) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM samples").fetchone()[0],0)

    def test_day_and_rollback(self):
        days=fixture()["days"][:-1]
        page=dict(kind="days",zone="Asia/Shanghai",complete=True,days=days)
        accept(self.home,page)
        accept(self.home,page)
        days[0]["metrics"]["steps"]["value"]=444
        days[-1]["metrics"]["steps"].update(state="queryFailed",value=None)
        with self.assertRaises(ValueError): accept(self.home,page)
        with database(self.home) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM days").fetchone()[0],len(days))
            s=json.loads(db.execute("SELECT payload FROM days ORDER BY day LIMIT 1").fetchone()[0])
            self.assertNotEqual(s["metrics"]["steps"]["value"],444)

    def test_ring_invalid(self):
        for v in [0,-1,False,float("inf")]:
            with self.assertRaises(ValueError): check_ring(dict(date="x",ring=dict(date="x",goal=v,minutes=15)))

    def test_cross_midnight_provenance(self):
        row=fixture()["days"][0]
        original="2026-12-15T16:00:20Z"
        row["metrics"]["hrv_sdnn"].update(latestWatchSampleEnd=original,sourceProductKinds=["AppleWatch"])
        page=dict(kind="days",zone="Asia/Shanghai",complete=False,days=[row])
        accept(self.home,page)
        with database(self.home) as db:
            saved=json.loads(db.execute("SELECT payload FROM days").fetchone()[0])
        self.assertEqual(saved["unmatchedWatchEnds"]["hrv_sdnn"],original)
        self.assertNotIn("latestWatchSampleEnd",saved["metrics"]["hrv_sdnn"])
        self.assertEqual(saved["metrics"]["hrv_sdnn"]["value"],30)
        self.assertIn("latestWatchSampleEnd",row["metrics"]["hrv_sdnn"])

    def test_metadata_replay_and_delete(self):
        accept(self.home,self.page)
        record=dict(self.record,manufacturer="Example",model="demo",manual=False,indoor=True,writer="Demo")
        page=dict(self.page,samples=[record],provenance=1)
        accept(self.home,page)
        accept(self.home,page)
        with database(self.home) as db:
            [(raw,)]=db.execute("SELECT evidence FROM samples JOIN origins ON samples.origin=origins.id").fetchall()
            meta=json.loads(raw)
            self.assertEqual(meta["model"],"demo")
            self.assertIs(meta["manual"],False)
            self.assertIs(meta["indoor"],True)
            self.assertEqual(meta["device"],"AppleWatch")
        accept(self.home,dict(page,samples=[],deleted=[record["id"]]))
        accept(self.home,page)
        with database(self.home) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM samples WHERE removed=0").fetchone()[0],0)

    def test_missing_metadata_and_flags(self):
        for attrs in [dict(manual=1),dict(model="z"*257),dict(indoor="yes")]:
            with self.assertRaises(ValueError):
                accept(self.home,dict(self.page,provenance=1,samples=[dict(self.record,**attrs)]))
        accept(self.home,dict(self.page,provenance=1))
        with database(self.home) as db:
            raw=db.execute("SELECT evidence FROM origins").fetchone()[0]
            self.assertNotIn("manual",json.loads(raw))

    def test_bounded_decompression(self):
        import zlib
        from receiver import history_body,LIMIT
        data=json.dumps(self.page).encode()
        packed=zlib.compress(data)
        self.assertEqual(history_body(packed,"deflate"),data)
        self.assertEqual(history_body(packed[2:-4],"deflate"),data)
        for bad in [packed+b"x",packed[:-1],zlib.compress(b"a"*(4*LIMIT+1))]:
            with self.assertRaises(ValueError): history_body(bad,"deflate")

    def test_saving_device_does_not_imply_sensor(self):
        from source_review import attributes,source_view
        meta=dict(device='iPhone',kind='workout',source='demo',writer='<app>',indoor=True)
        self.assertEqual(attributes(meta,37),('<app>','室内跑步','iPhone','未提供','未注明'))
        self.assertEqual(attributes(dict(meta,manual=False),11)[-1],"否")
        row=dict(self.record,unit='s',writer='<app>',activity=37,indoor=True)
        page=dict(kind="workout",samples=[row],deleted=[],provenance=1,complete=False)
        accept(self.home,page)
        with database(self.home) as db:
            view=source_view(db)
            self.assertIn("&lt;app&gt;",view)
            self.assertNotIn("<app>",view)
            self.assertNotIn(row["id"],view)
            self.assertIn("室内跑步",view)
            self.assertIn("尚未读完",view)
            self.assertIn("1 条",view)
        accept(self.home,dict(page,samples=[],deleted=[row["id"]]))
        with database(self.home) as db:
            self.assertNotIn("&lt;app&gt;",source_view(db))

    def test_archive_audit_distinguishes_empty_stream_and_gap(self):
        from verify_history import audit,TYPES
        accept(self.home,dict(self.page,provenance=1))
        self.assertEqual(audit(self.home)["status"],"PENDING")
        for k in TYPES:
            accept(self.home,dict(kind=k,samples=[],deleted=[],provenance=1,complete=True))
        accept(self.home,dict(kind="days",days=fixture()["days"][:-1],complete=True,zone="Asia/Shanghai"))
        result=audit(self.home)
        self.assertEqual(result["status"],"PASS")
        self.assertNotIn(self.record["id"],str(result))
        with database(self.home) as db:
            db.execute("DELETE FROM days WHERE day='2026-12-16'")
        self.assertIn("nonconsecutive_days",audit(self.home)["unmet"])

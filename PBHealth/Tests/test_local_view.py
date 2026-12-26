import unittest,sys,pathlib
sys.path.insert(0,str(pathlib.Path(__file__).resolve().parents[1]/"agent"))
from test_contract import fixture
from local_view import render

class Summary(unittest.TestCase):
    def test_trigger_time_and_recovery_are_not_lock_attestation(self):
        for fields,label in [({},"触发未知"),({"collectionTrigger":"foreground"},"前台刷新"),
                             ({"collectionTrigger":"observerForeground"},"前台观察"),
                             ({"collectionTrigger":"observerBackground"},"后台观察"),
                             ({"recoveryTrigger":"protectedDataAvailable"},"恢复后补读"),
                             ({"recoveryTrigger":"scheduledRefresh"},"系统调度补读")]:
            page=render(dict(fixture(),**fields))
            self.assertIn(label,page)
            self.assertIn("2026-12-23 15:30:00",page)
            self.assertIn("不能证明双锁屏",page)

    def test_persistent_cache_tracks_private_inputs_and_missing_output(self):
        import tempfile,json
        from unittest.mock import patch
        from local_view import refresh_dashboard
        sys.path.insert(0,str(pathlib.Path(__file__).resolve().parents[1]/"scripts"))
        from timeline_import import load
        with tempfile.TemporaryDirectory() as tmp:
            home=pathlib.Path(tmp)
            src=fixture()
            self.assertTrue(refresh_dashboard(home,src))
            path=home/"today.html"
            first=path.read_bytes()
            with patch("local_view.render",side_effect=AssertionError("cache hit should skip render")):
                self.assertFalse(refresh_dashboard(home,src))
            src["collectionTrigger"]="observerBackground"
            self.assertTrue(refresh_dashboard(home,src))
            self.assertNotEqual(path.read_bytes(),first)
            for filename,data in [("events.json",{"intake":[]}),("history-notes.json",{}),("places.json",{"stays":[]})]:
                source=home/filename
                source.write_text(json.dumps(data))
                source.chmod(0o600)
                self.assertTrue(refresh_dashboard(home,src))
                self.assertFalse(refresh_dashboard(home,src))
            export=home/"example.json"
            export.write_text(json.dumps({"locations":[{"timestampMs":"1577894400000","latitudeE7":12,"longitudeE7":13}]}))
            load(export,home)
            self.assertTrue(refresh_dashboard(home,src))
            self.assertFalse(refresh_dashboard(home,src))
            from types import SimpleNamespace
            package=home/"synthetic.pyz"
            package.write_bytes(b"release 1")
            with patch("local_view.__loader__",SimpleNamespace(archive=str(package))):
                self.assertTrue(refresh_dashboard(home,src))
                self.assertFalse(refresh_dashboard(home,src))
                package.write_bytes(b"release 2 updated")
                self.assertTrue(refresh_dashboard(home,src))
            path.rename(home/"previous.html")
            self.assertTrue(refresh_dashboard(home,src))
            self.assertEqual(path.stat().st_mode & 0o777,0o600)
            prior=path.read_bytes()
            with patch("local_view.render",side_effect=RuntimeError("interrupted")):
                with self.assertRaises(RuntimeError):
                    refresh_dashboard(home,fixture())
            self.assertEqual(path.read_bytes(),prior)
            self.assertTrue(refresh_dashboard(home,fixture()))

    def test_unreadable_timeline_keeps_previous_page_and_retries(self):
        import tempfile,sqlite3
        from history_store import database
        from local_view import refresh_dashboard
        with tempfile.TemporaryDirectory() as tmp:
            home=pathlib.Path(tmp)
            with database(home):
                pass
            src=fixture()
            refresh_dashboard(home,src)
            before=(home/"today.html").read_bytes()
            bad=home/"locations.sqlite3"
            bad.write_bytes(b"synthetic: broken")
            bad.chmod(0o600)
            for _ in range(2):
                with self.assertRaises(sqlite3.DatabaseError):
                    refresh_dashboard(home,src)
                self.assertEqual((home/"today.html").read_bytes(),before)

    def test_cache_detects_commit_in_wal_before_checkpoint(self):
        import tempfile
        from history_store import database
        from local_view import refresh_dashboard
        with tempfile.TemporaryDirectory() as tmp:
            home=pathlib.Path(tmp)
            with database(home) as db:
                src=fixture()
                self.assertTrue(refresh_dashboard(home,src))
                self.assertFalse(refresh_dashboard(home,src))
                main=home/"history.sqlite3"
                stamp=main.stat().st_mtime_ns
                db.execute("INSERT INTO progress VALUES('steps','now',1)")
                db.commit()
                self.assertEqual(main.stat().st_mtime_ns,stamp)
                self.assertTrue(refresh_dashboard(home,src))
                self.assertIn("明细 1 / 17",(home/"today.html").read_text())
                self.assertFalse(refresh_dashboard(home,src))

    def test_midnight_and_noon_invalidate_cache_but_checks_do_not(self):
        import tempfile,datetime as dt
        from local_view import refresh_dashboard
        from test_pilot import fixture,NOW
        with tempfile.TemporaryDirectory() as tmp:
            home=pathlib.Path(tmp)
            src=fixture()
            src["days"][-1]["ring"]=dict(minutes=40,goal=30)
            src["days"][-1]["metrics"]["sleep_night_window"]["latestWatchSampleEnd"]="2026-12-23T00:00:00Z"
            morning=NOW.replace(hour=1)
            src["generatedAt"]=morning.isoformat()
            path=home/"today.html"
            self.assertTrue(refresh_dashboard(home,src,now=morning))
            self.assertIn("昨晚手表睡眠 · 已收到部分记录",path.read_text())
            self.assertIn("窗口未结束",path.read_text())
            self.assertFalse(refresh_dashboard(home,src,now=morning+dt.timedelta(minutes=2)))
            self.assertTrue(refresh_dashboard(home,src,now=NOW))
            self.assertIn("快照早于中午",path.read_text())
            src["generatedAt"]=NOW.isoformat()
            self.assertTrue(refresh_dashboard(home,src,now=NOW))
            self.assertIn("昨晚手表睡眠 · 已收到记录",path.read_text())
            self.assertIn("目标已达",path.read_text())
            self.assertTrue(refresh_dashboard(home,src,now=NOW,delivery="protectedDataUnavailableRetry"))
            self.assertIn("受保护时重传",path.read_text())
            self.assertNotIn("入站相符",path.read_text())
            self.assertTrue(refresh_dashboard(home,src,now=NOW))
            midnight=NOW.replace(hour=16,minute=0)
            self.assertTrue(refresh_dashboard(home,src,now=midnight))
            self.assertIn("快照已跨日",path.read_text())
            self.assertIn("昨晚手表睡眠 · 未知",path.read_text())
            self.assertNotIn("目标已达",path.read_text())
            self.assertFalse(refresh_dashboard(home,src,now=midnight+dt.timedelta(minutes=2)))

    def test_static_summary(self):
        src=fixture()
        html=render(src)
        self.assertNotIn("<script",html)
        self.assertNotIn("https://",html)
        self.assertIn("default-src 'none'",html)
        self.assertIn("—",html)
        self.assertEqual(html.count("<section>"),10)
        self.assertEqual(html.count("<tr>"),len(src["days"])+1)

    def test_review_excludes_today(self):
        src=fixture()
        for row in src["days"]:
            row["ring"]={"date":row["date"],"minutes":40,"goal":50}
        src["days"][-2]["ring"]["goal"]=30
        src["days"][-1]["ring"]["goal"]=30
        from contract import timestamp
        page=render(src,now=timestamp(src["generatedAt"]))
        self.assertIn("目标已达",page)
        self.assertIn("前 7 天 · 达标 1 / 可核 7 天",page)
        self.assertIn("前 14 天 · 达标 1 / 可核 8 天",page)

    def test_annual_coverage(self):
        import tempfile
        from history_store import accept
        with tempfile.TemporaryDirectory() as folder:
            home=pathlib.Path(folder)
            src=fixture()
            accept(home,dict(kind="days",days=src["days"][:-1],complete=True,zone=src["timeZone"]))
            page=render(src,home)
            self.assertIn("长期趋势",page)
            self.assertIn("2026-12-15 至 2026-12-22",page)

    def test_history_ignores_empty_years_and_compares_actual_goals(self):
        import tempfile
        from history_store import accept
        with tempfile.TemporaryDirectory() as folder:
            home=pathlib.Path(folder)
            src=fixture()
            empty=dict(date="1999-01-01",partial=False,metrics={})
            accept(home,dict(kind="days",days=[empty],complete=True,zone=src["timeZone"]))
            for row,goal in zip(src["days"],[20,40]):
                row["ring"]=dict(date=row["date"],goal=goal,minutes=30)
            del src["days"][0]["metrics"]["steps"]["value"]
            src["days"][0]["metrics"]["steps"]["state"]="noData"
            src["days"][1]["metrics"]["steps"]["value"]=0
            page=render(src,home)
            self.assertNotIn("1999",page)
            self.assertIn("1 / 2 天",page)
            self.assertIn("5,000.0<br><small>7 天",page)
            self.assertIn("明细 0 / 17",page)
            self.assertIn("日汇总已回溯",page)

    def test_early_weight_annotation_follows_visible_sample(self):
        import tempfile,uuid,json
        from history_store import accept
        with tempfile.TemporaryDirectory() as folder:
            home=pathlib.Path(folder)
            uid=str(uuid.uuid4())
            sample=dict(id=uid,start=4000,end=4000,unit="kg",value=81,source="demo",device="Other")
            page=dict(kind="body_mass",samples=[sample],deleted=[],complete=False)
            accept(home,page)
            path=home/"history-notes.json"
            path.write_text(json.dumps(dict(annotations=[dict(kind="body_mass",uid=uid,
                text="<example>",evidence="confirmed_by_owner")])))
            path.chmod(0o600)
            html=render(fixture(),home)
            self.assertIn("81 kg",html)
            self.assertIn("&lt;example&gt;",html)
            self.assertNotIn(uid,html)
            self.assertNotIn("<example>",html)
            accept(home,dict(page,samples=[],deleted=[uid]))
            self.assertNotIn("81 kg",render(fixture(),home))

    def test_matched_dates_and_workout_days(self):
        from local_view import matched_review
        from history_store import database,accept
        import tempfile,uuid,datetime as dt
        with tempfile.TemporaryDirectory() as folder:
            home=pathlib.Path(folder)
            samples=[]
            for year in [2024,2025,2025]:
                stamp=dt.datetime(year,2,1,tzinfo=dt.timezone.utc).timestamp()
                samples.append(dict(id=str(uuid.uuid4()),start=stamp,end=stamp+60,unit="s",
                               activity=52,value=60,source="test",device="AppleWatch"))
            accept(home,dict(kind="workout",samples=samples,deleted=[],complete=True))
            with database(home) as db:
                past={'2024-02-01':dict(steps=0),'2024-02-29':dict(steps=900),
                      '2024-03-01':dict(steps=400),'2025-02-01':dict(steps=100),
                      '2025-03-01':dict(steps=500),'2024-01-01':dict(steps=800)}
                html=matched_review(db,past,"2025-02-28")
                self.assertIn("<td>0.0</td><td>100.0</td><td>1 天</td>",html)
                self.assertIn("步行 1 → 1 天",html)
                self.assertNotIn("900",html)
                self.assertNotIn("800",html)

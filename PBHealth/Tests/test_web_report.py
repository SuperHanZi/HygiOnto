"""Authenticated route rendering, without starting a network listener."""
import datetime as dt
from html.parser import HTMLParser
import json
from pathlib import Path
import re
import sqlite3
import sys
import tempfile
import unittest
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "agent"))
import daily
import day_report
from day_report import web_report
import history_store

DAY = "2026-01-03"
ZONE = "Asia/Shanghai"


class Markup(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.tags = []
        self.links = []
        self.text = ""
        self.feed(html)
        self.close()

    def handle_starttag(self, tag, attrs):
        self.tags.append(tag)
        for name, val in attrs:
            if name.startswith("on") or name in ("src","srcset"):
                raise AssertionError(name)
            if name == "href":
                self.links.append(val)

    def handle_data(self, data):
        self.text += data


class WebReport(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)

    def test_unknown_and_navigation(self):
        html = web_report(self.home, DAY)
        self.assertIn("<div>饮食<strong>未知</strong>", html)
        page = Markup(html)
        for term in ("暂无当日记录", "未知", "今天", "昨天", "上一天", "下一天"):
            self.assertIn(term, page.text)
        date_links = [href for href in page.links if href.startswith("/day?date=")]
        self.assertEqual(len(date_links), 4)
        other_links = [href for href in page.links if href not in date_links]
        settings = Path(day_report.__file__).with_name("model_settings.py")
        self.assertEqual(other_links, ["/settings/model"] if settings.is_file() else [])
        self.assertIn("/day?date=2026-01-02", page.links)
        self.assertIn("/day?date=2026-01-04", page.links)
        self.assertTrue(all(re.fullmatch(r"/day\?date=\d{4}-\d\d-\d\d", href) for href in date_links))
        self.assertFalse(list(self.home.iterdir()))
        for bad in ('2026-01-03"><script>',"20260103","2026-02-30"):
            with self.assertRaises(ValueError):
                web_report(self.home,bad)

    def test_replay_no_writes_or_external_resources(self):
        daily.replay(self.home)
        path = self.home / "daily.sqlite3"
        before = path.read_bytes(), path.stat().st_mtime_ns
        html = web_report(self.home, DAY)
        page = Markup(html)
        for term in ("合成回放","吃到位","睡够时","练够力","复查","接收","2 小时 30 分钟",
                     "17:58","取消散步提醒","茶量未知","撤回","深睡","核心","主动联系 0 次","是否按计划散步未知"):
            self.assertIn(term,page.text)
        self.assertGreaterEqual(page.tags.count("details"), 3)
        self.assertNotIn("https:",html)
        self.assertNotIn(str(self.home),html)
        self.assertNotIn("lunch-note",html)
        self.assertFalse(set(page.tags) & {"script","img","iframe","form","link"})
        self.assertEqual((path.read_bytes(),path.stat().st_mtime_ns),before)

    def test_archive_day_and_indexed_detail_without_daily_db(self):
        row = dict(date=DAY, partial=False, ring=dict(date=DAY,minutes=32.2,goal=35), metrics=dict(
            dietary_water=dict(unit="ml", value=456, method="sum", state="observed"),
            sleep_night_window=dict(unit="min", value=361.782, method="union",state="observed"),
            steps=dict(unit="steps", value=4502, method="sum",state="observed")))
        history_store.accept(self.home,dict(kind="days",zone=ZONE,days=[row],complete=True))
        secret="x-token<script>alert(3)</script>"
        for kind, unit, quantity, t in (("sleep","category",4,7),("dietary_water","ml",456,11)):
            end = dt.datetime.fromisoformat(DAY+f"T{t:02d}:00:00+08:00").timestamp()
            item = dict(id=str(uuid.uuid4()), start=end-3600 if kind=="sleep" else end,end=end,
                        value=quantity,unit=unit,source=secret,device="AppleWatch",manual=kind!="sleep")
            history_store.accept(self.home,dict(kind=kind,provenance=1,samples=[item],deleted=[],complete=True))
        path = self.home/"history.sqlite3"
        with history_store.database(self.home) as db:
            db.execute("CREATE INDEX samples_kind_removed_begin ON samples(kind,removed,begin)")
        before = path.stat().st_mtime_ns
        html = web_report(self.home,DAY)
        page=Markup(html)
        for term in ("历史日汇总","6 小时 2 分钟","456 毫升","手工录入","一致","深睡","4,502","餐食摄入未知"):
            self.assertIn(term,page.text)
        for term in ("x-token","<script>","912 毫升","361.782","32.2 分钟","已达标"):
            self.assertNotIn(term,html)
        self.assertFalse((self.home/"daily.sqlite3").exists())
        self.assertEqual(path.stat().st_mtime_ns,before)

    def test_snapshot_only_is_explicitly_partial_and_no_sleep_chart(self):
        row=dict(date=DAY,partial=True,metrics={"dietary_water":dict(unit="ml",value=312,method="sum",state="observed")})
        packet=dict(schemaVersion="0.1",timeZone=ZONE,generatedAt=DAY+"T08:10:00+08:00",source="HealthKit",days=[row])
        path=self.home/"snapshot.json"
        path.touch(mode=0o600)
        path.write_text(json.dumps(packet))
        html=web_report(self.home,DAY)
        self.assertIn("部分日",html)
        self.assertIn("312 毫升",html)
        self.assertIn("<div>饮食<strong>仅记饮水</strong>",html)
        self.assertNotIn("<div>饮水<strong>",html)
        self.assertIn("<h2>饮水</h2><h3>312 毫升</h3>",html)
        self.assertIn("08:10",html)
        self.assertNotIn('class="chart"',html)
        self.assertFalse((self.home/"daily.sqlite3").exists())

    def test_diet_counts_meals_once_and_only_from_current_intake(self):
        now = dt.datetime.fromisoformat(DAY+"T05:00:00Z")
        def add(key, kind, source, data, version=1):
            event = dict(person="owner", day=DAY, zone=ZONE, id=key, version=version,
                         kind=kind, source=source, recorded=now.isoformat(), data=data)
            self.assertEqual(daily.apply(self.home, event, now)["status"], "accepted")
        add("picture", "observation", "photo", dict(meal="lunch", seen=["rice"]))
        self.assertIn("<div>饮食<strong>待核实</strong>", web_report(self.home, DAY))
        add("note", "statement", "owner", dict(meal="lunch", rice=.5))
        add("scale", "measurement", "measured", dict(meal="lunch", actual_g=90))
        add("drink", "measurement", "measured", dict(meal="snack", actual_ml=180))
        self.assertIn("<div>饮食<strong>已记 1 餐</strong>", web_report(self.home, DAY))
        add("morning", "statement", "owner", dict(meal="breakfast", vegetables=True))
        self.assertIn("<div>饮食<strong>已记 2 餐</strong>", web_report(self.home, DAY))
        add("morning", "statement", "owner", dict(meal="breakfast", vegetables=False), 2)
        self.assertIn("<div>饮食<strong>已记 1 餐</strong>", web_report(self.home, DAY))

    def test_energy_and_caffeine_are_not_meal_counts(self):
        metrics = dict(dietary_energy=dict(unit="kcal",value=520,method="sum",state="observed"),
                       dietary_caffeine=dict(unit="mg",value=72,method="sum",state="observed"))
        packet = dict(schemaVersion="0.1",timeZone=ZONE,generatedAt=DAY+"T08:10:00+08:00",
                      source="HealthKit",days=[dict(date=DAY,partial=True,metrics=metrics)])
        path = self.home/"snapshot.json"
        path.touch(mode=0o600)
        path.write_text(json.dumps(packet))
        html = web_report(self.home, DAY)
        self.assertIn("<div>饮食<strong>有能量记录</strong>", html)
        self.assertIn("膳食能量 520 千卡", html)
        self.assertIn("咖啡因 72 毫克", html)
        del metrics["dietary_energy"]
        path.write_text(json.dumps(packet))
        self.assertIn("<div>饮食<strong>有摄入记录</strong>", web_report(self.home, DAY))

    def test_query_plans_only_read_bounded_sample_ranges(self):
        from unittest.mock import patch
        with history_store.database(self.home) as db:
            db.execute("CREATE INDEX samples_kind_removed_begin ON samples(kind,removed,begin)")
            db.execute("CREATE INDEX samples_kind_finish ON samples(kind,finish)")
        statements = set()
        real_connect = sqlite3.connect
        def recording_connect(*args,**options):
            conn=real_connect(*args,**options)
            conn.set_trace_callback(lambda sql: statements.add(sql) if 'FROM samples' in sql else None)
            return conn
        with patch.object(sqlite3, "connect", recording_connect):
            daily.tick(self.home,dt.datetime.now(dt.timezone.utc))
            web_report(self.home,DAY)
        self.assertGreaterEqual(len(statements),4)
        with history_store.database(self.home) as db:
            for sql in statements:
                access=[row[-1] for row in db.execute("EXPLAIN QUERY PLAN "+sql) if "samples" in row[-1]]
                self.assertTrue(access)
                for plan in access:
                    self.assertIn("SEARCH",plan)
                    self.assertRegex(plan,r"(begin>\? AND begin<\?|finish>\? AND finish<\?|removed=\?\))")

    def test_stale_snapshot_does_not_replace_accepted_amount(self):
        path=self.home/"snapshot.json"
        path.touch(mode=0o600)
        for hour,amount in [(9,205),(8,135)]:
            row=dict(date=DAY,partial=True,metrics={"dietary_water":dict(unit="ml",value=amount,method="sum",state="observed")})
            packet=dict(schemaVersion="0.1",timeZone=ZONE,generatedAt=DAY+f"T{hour:02d}:10:00+08:00",source="HealthKit",days=[row])
            path.write_text(json.dumps(packet))
            daily.tick(self.home,dt.datetime.fromisoformat(DAY+"T12:00:00+00:00"))
        html=web_report(self.home,DAY)
        self.assertIn("205 毫升",html)
        self.assertNotIn("135 毫升",html)

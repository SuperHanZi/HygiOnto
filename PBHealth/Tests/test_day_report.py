"""The offline report is produced from isolated owner records, never a fixture string."""
import datetime as dt
from html.parser import HTMLParser
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "agent"))

import daily
import day_report

DAY = "2026-01-03"
UTC = dt.timezone.utc


class Inspect(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.tags = []
        self.attributes = []
        self.text = ""
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        self.tags.append(tag)
        self.attributes.extend(k for k,v in attrs)

    def handle_data(self, data):
        self.text += data


class DayReport(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.now = dt.datetime(2026,1,3,14,tzinfo=UTC)

    def cli(self, day=DAY):
        return subprocess.run([sys.executable, "-I", "-B", day_report.__file__,
                               "--home", str(self.home), "--day", day],
                              capture_output=True, text=True)

    def test_cli_readonly_replay(self):
        daily.replay(self.home)
        db = self.home / "daily.sqlite3"
        before = db.read_bytes(), db.stat().st_mtime_ns
        result = self.cli()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        parsed = Inspect(result.stdout)
        self.assertEqual(parsed.tags.count("section"), 4)
        for text in ("合成回放", DAY, "吃到位", "睡够时", "练够力", "次日复查",
                     "口述", "照片", "暂估 90 克", "撤回", "100 毫升", "茶量未知", "14:30",
                     "150 分钟", "00:30", "06:30", "改到 18:00", "手表", "40 / 40 分钟",
                     "17:58", "取消散步提醒", "主动联系 0 次", "01-04 08:00", "是否按计划散步未知"):
            self.assertIn(text, parsed.text)
        self.assertNotIn(str(self.home), result.stdout)
        self.assertEqual(before, (db.read_bytes(), db.stat().st_mtime_ns))
        self.assertEqual(result.stdout, self.cli().stdout)
        (self.home / "synthetic-only").rename(self.home / "marker")
        self.assertIn("合成", self.cli().stdout)

    def test_untrusted_fields_are_never_rendered(self):
        unsafe = '<img src="file:///path" onerror="alert(1)">token-URL<script>'
        record = dict(person="owner", id=unsafe, source="measured", version=1,
                      recorded=self.now.isoformat(), day=DAY, zone="Asia/Shanghai",
                      kind="measurement", data=dict(meal=unsafe, actual_ml=173, cup=unsafe, label=unsafe))
        daily.apply(self.home, record, self.now)
        html = day_report.report(self.home, DAY)
        parsed = Inspect(html)
        self.assertIn("本机记录", parsed.text)
        self.assertNotIn("合成回放", parsed.text)
        self.assertIn("实测 173 毫升", parsed.text)
        self.assertIn("22:00", parsed.text)
        self.assertNotIn("token-URL", html)
        self.assertNotIn("file://", html)
        self.assertIn("default-src 'none'", html)
        self.assertFalse(set(parsed.tags) & {"img","script","a","iframe","link","form"})
        self.assertFalse(set(parsed.attributes) & {"href","src","onerror"})
        self.assertNotIn("取消散步提醒", parsed.text)

    def test_missing_or_empty_day_preserves_unknowns(self):
        for bad in (DAY, "x<script>", "2026-02-30"):
            result = self.cli(bad)
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse(result.stdout)
            self.assertNotIn(str(self.home), result.stderr)
            self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(list(self.home.iterdir()), [])
        daily.tick(self.home, self.now)
        html = self.cli().stdout
        self.assertIn("暂无当日记录", html)
        self.assertIn("未知", html)
        self.assertNotIn("0 分钟", html)
        self.assertNotIn("主动联系 0 次", html)
        self.assertNotIn("已达标", html)

    def test_delivery_is_separate_from_action(self):
        p = dict(person="owner", id="arbitrary", source="owner", version=1, recorded=self.now.isoformat(),
                 day=DAY, zone="UTC", kind="plan", data=dict(topic="review",enabled=True,
                 windows=[["2026-01-03T13:30Z", "2026-01-03T14:30Z"]]))
        daily.apply(self.home, p, self.now)
        self.assertTrue(daily.reserve(self.home, DAY, "arbitrary", "secret-channel", self.now))
        html = day_report.report(self.home, DAY)
        self.assertIn("回执待核", html)
        self.assertNotIn("secret-channel", html)
        self.assertNotIn("主动联系 0 次", html)
        daily.delivered(self.home, DAY, "arbitrary", self.now)
        self.assertIn("已送达 1 次", day_report.report(self.home, DAY))

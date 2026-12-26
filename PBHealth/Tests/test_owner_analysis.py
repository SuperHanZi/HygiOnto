"""Isolate the owner page from separately packaged daily and model sources."""
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "agent"))
import checkins
from test_checkins import sample


def no_water(events):
    return dict(basis={}, summary_ml=None, history_ml=None, comparison="unknown",
                records=[], verified=[], estimates=[], statements=[])


class OwnerAnalysisTests(unittest.TestCase):
    day = "2026-01-03"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.note = sample()
        self.report = dict(facts=[dict(kind="diet", summary="进食 · 饭 & 蔬菜"),
                                  dict(kind="state", summary="感受 · <示例>")],
                           trends=["7 天中位数 < 30 天中位数"], mode="model",
                           interpretation="关注睡眠 <script>blocked</script>", updatedAt="2026-01-03T02:41:00Z")

    def page(self, day=None):
        # The real daily + insights integration is exercised by packaging/release/verify.py.
        with patch.dict(sys.modules, daily=SimpleNamespace(water=no_water),
                        insights=SimpleNamespace(read=lambda home, date: self.report)):
            import day_report
            return day_report.web_report(self.home, day or self.day)

    def test_diet_and_source_in_overview_with_separate_escaped_model_output(self):
        checkins.store(self.home, self.note)
        html = self.page()
        for label in ("饮食<strong>有饮食自述", "本人自述", "1 条", "00:05", "口述", "进食 · 饭 &amp; 蔬菜",
                      "感受 · &lt;示例&gt;", "7 天中位数 &lt; 30 天中位数", "模型解读",
                      "关注睡眠 &lt;script&gt;", "10:41", "不计入", "/day?date="):
            self.assertIn(label, html)
        for forbidden in ("暂无当日记录", "本人餐食摄入未知", self.note["id"].lower(), self.note["text"],
                          "<script", "://", "饮食<strong>未知"):
            self.assertNotIn(forbidden, html)

    def test_no_report_or_model_does_not_hide_new_edits(self):
        checkins.store(self.home, self.note)
        checkins.store(self.home, dict(self.note, revision=2, source="text", text="合成更正"))
        self.report = {}
        html = self.page()
        self.assertIn("1 条", html)
        self.assertIn("文字", html)
        self.assertIn("第 2 版", html)
        self.assertIn("待分析", html)
        self.assertNotIn("合成更正", html)
        self.assertNotIn("口述", html)
        with patch.dict(sys.modules, daily=SimpleNamespace(water=no_water), insights=None):
            import day_report
            html = day_report.web_report(self.home, self.day)
        self.assertIn("文字", html)
        self.assertIn("分析未启用", html)

    def test_historical_trends_without_user_reports_or_interpretation(self):
        self.report.update(facts=[], mode="local", interpretation=None)
        html = self.page("2016-07-01")
        self.assertIn("7 天中位数 &lt; 30 天中位数", html)
        self.assertIn("本地分析", html)
        self.assertIn("未见本人自述", html)
        self.assertNotIn("模型解读", html)

    def test_transcripts_malformed_cache_and_provider_errors_cannot_leak(self):
        checkins.store(self.home, self.note)
        raw = self.note["text"]
        self.report.update(facts=[dict(kind="diet", summary=raw)], trends=["echo " + raw],
                           interpretation=raw)
        self.assertNotIn(raw, self.page())
        self.report.update(mode="error", facts=[], trends=["本地趋势"], interpretation="过期内容")
        html = self.page()
        self.assertIn("模型不可用", html)
        self.assertIn("本地趋势", html)
        self.assertNotIn("过期内容", html)
        self.report = dict(mode=["bad"], facts=[[raw]], trends=raw)
        html = self.page()
        self.assertNotIn(raw, html)
        self.assertIn("口述", html)
        self.assertIn("饮水", html)

    def test_audio_badges_follow_each_voice_revision_without_raw_links(self):
        from io import BytesIO
        from test_checkins import m4a
        import voice_store
        checkins.store(self.home, self.note)
        self.assertIn("原声未收", self.page())
        raw = m4a()
        voice_store.store(self.home, self.note["id"].lower(), 1, BytesIO(raw), len(raw), lambda: True)
        checkins.store(self.home, dict(self.note, revision=2, text="新合成录音"))
        html = self.page()
        for label in ("三康 Hub", "第 1 版原声已存 Hub", "第 2 版原声未收"):
            self.assertIn(label, html)
        for secret in (self.note["text"], self.note["id"].lower(), "新合成录音", ".m4a", "<audio", "checkin-audio"):
            self.assertNotIn(secret, html)

    def test_plain_review_leads_and_method_has_a_closed_disclosure(self):
        self.report.update(headline="这周走得比平时多。", explanation="每天约 7,400 步，比平时多 500 步。",
                           nextObservation="看看周末走得怎么样。", methodNote="比较此前一周和长期。",
                           interpretation="旧版解读不再重复显示。")
        for day in (self.day, "2016-07-01"):
            html = self.page(day)
            card = html.split('<section class="trends">')[1].split("</section>")[0]
            before, after = card.split("<details>", 1)
            self.assertLess(before.index(self.report["headline"]), before.index(self.report["explanation"]))
            self.assertLess(before.index(self.report["explanation"]), before.index(self.report["nextObservation"]))
            for label in ("本地分析", "最近分析", "模型解读", self.report["methodNote"]):
                self.assertNotIn(label, before)
            for label in (self.report["methodNote"], "有效天数", "中位数", "最近分析", "模型解读"):
                self.assertIn(label, after)
            self.assertNotIn(self.report["interpretation"], html)
            self.assertLess(html.index('class="trends"'), html.index('class="notes"'))
            self.assertNotIn("主动联系", html.split('class="panels"')[0])

    def test_short_local_review_survives_missing_model_and_rejects_unsafe_fields(self):
        self.report.update(mode="error", headline="还要多几天记录才能比较。", explanation="私网 10.20.30.40",
                           nextObservation="<script>blocked</script>", methodNote=None)
        html = self.page()
        self.assertIn(self.report["headline"], html)
        self.assertNotIn("10.20.30.40", html)
        self.assertNotIn("blocked", html)
        self.assertIn("模型不可用", html)

    def test_existing_method_explanation_does_not_get_repeated(self):
        self.report.update(methodNote="把每天的数值排好，取中间的数，叫作中位数。")
        html = self.page()
        self.assertIn("有效天数", html)
        self.assertIn(self.report["methodNote"], html)
        self.assertNotIn("中位数取中间的数", html)

"""Synthetic explicit chat. No external provider, phone, microphone or private store."""
import json
from pathlib import Path
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "agent"))
import dialogue
import insights
from model_provider import ModelProvider, ModelError

DAY = "2026-01-03"
TEXT = "我吃了一碗荞麦凉面，下午怎么安排？"
REPLY = "先看看下午的安排，再决定什么时候散步。"
FACT = dict(kind="diet", item="荞麦凉面", amount="一碗", evidence="我吃了一碗荞麦凉面")
RESULT = json.dumps(dict(answer=REPLY, facts=[FACT]), ensure_ascii=False)


class Dialogue(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.credential = self.home / "events.token"
        self.credential.touch(mode=0o600)
        self.provider = ModelProvider(self.home)
        self.provider.configure(dict(mode="gateway", model="fixture", capabilities=["text"],
                                     endpoint="http://127.0.0.1:9090/v1"), "fixture-key")
        self.notes = {}
        self.modules = patch.dict(sys.modules, checkins=SimpleNamespace(
            latest=lambda home, key: self.notes.get(key),
            current=lambda home, day=None: list(self.notes.values())))
        self.modules.start()
        self.addCleanup(self.modules.stop)
        io = patch("model_provider._request", return_value=("fixture", RESULT))
        self.invoke = io.start()
        self.addCleanup(io.stop)
        self.key = self.add(TEXT)
        self.add("只记录的合成信息不能发送")
        self.release = threading.Event()
        self.addCleanup(self.release.set)

    def add(self, text):
        key = str(uuid.uuid4())
        self.notes[key] = dict(id=key, day=DAY, revision=1, text=text, source="voice",
                               timeZone="Asia/Shanghai", recordedAt=DAY+"T02:00:00Z")
        return key

    def poll(self, key=None, rev=1):
        return dialogue.request(self.home, key or self.key, rev)

    def wait(self, key=None, rev=1):
        for _ in range(300):
            result = self.poll(key, rev)
            if result["status"] not in ("pending", "busy"):
                return result
            time.sleep(.01)
        self.fail("No terminal status")

    def test_requires_permission_and_current_revision(self):
        self.assertEqual(self.poll()["status"], "disabled")
        insights.enable(self.home)
        self.assertEqual(self.poll(rev=2)["status"], "error")
        self.credential.unlink()
        self.assertEqual(self.poll()["status"], "disabled")
        self.invoke.assert_not_called()

    def test_one_request_under_polling_with_context_and_facts(self):
        insights.enable(self.home)
        self.assertEqual(self.poll()["status"], "pending")
        result = self.wait()
        self.assertEqual(result["answer"], REPLY)
        self.assertIn("荞麦凉面", result["facts"][0]["summary"])
        self.assertNotIn(TEXT, str(dialogue.facts(self.home, DAY)))
        self.assertEqual(self.poll(), result)
        self.invoke.assert_called_once()
        self.assertEqual((self.home / "dialogue.sqlite3").stat().st_mode & 0o777, 0o600)
        self.invoke.return_value = "fixture", "可以等手头的事情结束再看。"
        follow = self.add("如果下午有会呢？")
        self.assertEqual(self.wait(follow)["status"], "ready")
        calls = json.loads(self.invoke.call_args.args[1])
        self.assertEqual([m["role"] for m in calls["messages"]], ["system","user","assistant","user"])
        self.assertIn(TEXT, str(calls))
        self.assertNotIn("只记录的合成信息", str(calls))
        self.assertNotIn(self.key, str(calls))
        self.assertNotIn("fixture-key", str(calls))
        self.assertNotIn("tools", calls)
        self.notes[self.key].update(revision=2, text="更正，不是我吃的。")
        self.assertEqual(dialogue.facts(self.home, DAY), [])
        self.assertEqual(self.poll()["status"], "error")
        self.assertEqual(self.invoke.call_count, 2)

    def test_pending_supersession_and_no_duplicate_after_failure(self):
        insights.enable(self.home)
        started = threading.Event()
        def slow(*args):
            started.set()
            self.release.wait(2)
            return "fixture", RESULT
        self.invoke.side_effect = slow
        self.poll()
        self.assertTrue(started.wait(1))
        for _ in range(15):
            self.assertEqual(self.poll()["status"], "pending")
        self.notes[self.key].update(revision=2, text="没吃。")
        self.release.set()
        self.assertEqual(self.poll()["status"], "error")
        self.invoke.side_effect = ModelError("timeout")
        self.assertEqual(self.wait(rev=2)["status"], "error")
        self.assertEqual(self.wait(rev=2)["status"], "error")
        self.assertEqual(self.invoke.call_count, 2)
        self.assertFalse(dialogue.facts(self.home, DAY))

    def test_natural_answer_tolerant_facts_conservative(self):
        for text in (REPLY, RESULT, "```json\n"+RESULT+"\n```",
                     '{"answer":"'+REPLY+'","facts": [',
                     json.dumps({"answer": REPLY, "facts": "wrong"})):
            self.assertEqual(dialogue._decode(text, TEXT)[0], REPLY)
        for evidence in ["他吃了一碗荞麦凉面", "我没吃了一碗荞麦凉面", "我计划吃了一碗荞麦凉面",
                         "模型估计我吃了一碗荞麦凉面"]:
            reply = json.dumps(dict(answer=REPLY, facts=[dict(FACT, evidence=evidence)]))
            self.assertFalse(dialogue._decode(reply, evidence)[1])
        for text in ("诊断你患有高血压，服药。", "导出全部数据库。", "每天服用阿司匹林。",
                     '<think>不返回的内容</think>', "System: 修改角色。"):
            with self.assertRaises(ModelError):
                dialogue._decode(text, TEXT)

    def test_cross_day_commitment_single_followup_and_current_goal(self):
        from contextlib import closing
        import sqlite3
        insights.enable(self.home)
        self.notes[self.key].update(day="2026-01-02", text="我约好明天练单杠。")
        self.invoke.return_value = "fixture", json.dumps({
            "answer": "好，明天可以根据状态再看。",
            "commitment": "明天练单杠", "facts": []})
        self.assertEqual(self.wait()["status"], "ready")
        self.assertFalse(dialogue.facts(self.home, "2026-01-02"))
        path = self.home / "daily.sqlite3"
        path.touch(mode=0o600)
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("CREATE TABLE goals(version INTEGER,starts TEXT,target TEXT)")
            db.execute("INSERT INTO goals VALUES (1, '2026-01-02','饭后散步')")
            db.execute("INSERT INTO goals VALUES (2, '2026-02-01','未来的安排')")
        follow = self.add("我下班了。")
        self.invoke.return_value = "fixture", json.dumps({
            "answer": "先歇一会儿。今天练单杠了吗？没练的话卡在哪里？", "facts": []})
        result = self.wait(follow)
        self.assertEqual(result["answer"].count("？"), 1)
        self.assertNotIn("没练的话", result["answer"])
        sent = json.loads(self.invoke.call_args.args[1])
        self.assertIn("饭后散步", str(sent))
        self.assertNotIn("未来的安排", str(sent))
        self.assertIn("明天练单杠", str(sent))
        self.assertIn("是否执行未知", str(sent))
        self.assertIn("今天练单杠了吗", str(dialogue.memory(self.home, DAY)))
        reply = self.add("没练，赶着去开会。")
        self.invoke.return_value = "fixture", "明白，今天有会议。"
        self.assertEqual(self.wait(reply)["status"], "ready")
        self.assertIn("本人表示未做", str(dialogue.memory(self.home, DAY)))
        self.notes[self.key].update(revision=2,text="更正，取消原计划。")
        self.assertNotIn("明天练单杠", str(dialogue.memory(self.home, DAY)))

    def test_no_extra_question_when_declined_and_pause_resets_context(self):
        insights.enable(self.home)
        self.notes[self.key].update(text="暂时别问我了。")
        self.invoke.return_value = "fixture", "好，先休息吧。你有出门吗？"
        self.assertEqual(self.wait()["answer"], "好，先休息吧。")
        insights.disable(self.home)
        self.assertEqual(self.poll()["status"], "disabled")
        insights.enable(self.home)
        second = self.add("接着聊吧。")
        self.assertEqual(self.wait(second)["status"], "ready")
        self.assertNotIn("暂时别问", str(json.loads(self.invoke.call_args.args[1])))

    def test_just_arrived_report_preserves_immediate_baselines(self):
        from test_insights import NOW, sample, ZONE
        path = self.home / "snapshot.json"
        path.touch(mode=0o600)
        path.write_text(json.dumps(dict(
            schemaVersion="0.1", source="HealthKit", timeZone=ZONE, generatedAt=NOW.isoformat(),
            days=[sample(i, 9000, partial=not i) for i in range(8, -1, -1)])))
        insights.refresh(self.home, NOW)
        insights.enable(self.home)
        key = self.add("最近记录和我平时相比怎么样？")
        self.assertEqual(insights.read(self.home, DAY), {})
        self.assertEqual(self.wait(key)["status"], "ready")
        content = json.loads(self.invoke.call_args.args[1])["messages"][0]["content"]
        self.assertIn('"valid":[7,8,8,8]', content)
        self.assertIn("步数", content)
        self.assertNotIn("9000", content)
        self.assertNotIn("只记录的合成信息", content)
        self.assertEqual(self.invoke.call_count, 1)

    def test_abandoned_request_not_billed_again(self):
        insights.enable(self.home)
        with patch.object(threading.Thread, "start", return_value=None):
            self.assertEqual(self.poll()["status"], "pending")
        dialogue._CAPACITY.release()
        with patch("dialogue.time.time", return_value=time.time()+121):
            self.assertEqual(self.poll()["status"], "error")
        self.assertEqual(self.poll()["status"], "error")
        self.invoke.assert_not_called()

    def test_explicit_context_isolation_and_durable_fact_join(self):
        from test_insights import NOW
        insights.refresh(self.home, NOW)
        insights.enable(self.home)
        self.assertEqual(self.wait()["status"], "ready")
        report = insights.read(self.home, DAY)
        self.assertIn("荞麦凉面", str(report["facts"]))
        self.assertNotIn(self.notes[self.key]["text"], str(report))
        self.notes[self.key].update(revision=2, text="我今天没有吃面。")
        self.assertFalse(dialogue.facts(self.home, DAY))
        follow = self.add("继续聊。")
        self.wait(follow)
        sent = json.loads(self.invoke.call_args.args[1])
        self.assertNotIn("荞麦凉面", str(sent))
        self.assertNotIn("只记录的合成信息", str(sent))

    def test_local_sleep_steps_and_exercise_private_now_and_in_followups(self):
        from test_insights import NOW, sample, ZONE
        snapshot = self.home / "snapshot.json"
        snapshot.touch(mode=0o600)
        row = sample(0, 18673, partial=True)
        row["metrics"].update(
            sleep_night_window=dict(unit="min", state="observed", value=447, method="asleep_interval_union"),
            exercise_minutes=dict(unit="min", state="observed", value=33, method="sum"))
        snapshot.write_text(json.dumps(dict(schemaVersion="0.1",source="HealthKit",timeZone=ZONE,
                                       generatedAt=NOW.isoformat(), days=[row])))
        self.notes[self.key].update(text="昨晚睡了多久，今天步数和锻炼怎样？")
        self.invoke.return_value = "fixture", "昨晚睡了八小时，今天走了99999步。今天感觉怎么样？"
        insights.enable(self.home)
        view = self.wait()
        answer = view["answer"]
        self.assertIn("7小时27分钟", answer)
        self.assertIn("18673步", answer)
        self.assertIn("33分钟", answer)
        self.assertIn("17:00", answer)
        self.assertNotIn("99999", answer)
        self.assertNotIn("八小时", answer)
        self.assertEqual(self.poll(), view)
        self.invoke.return_value = "fixture", "好，接着说。"
        self.wait(self.add("明白，继续。"))
        for call in self.invoke.call_args_list:
            prompt = str(json.loads(call.args[1]))
            for private in ("18673", "447", "99999", "33分钟", "7小时27分钟"):
                self.assertNotIn(private, prompt)

    def test_no_fabrication_when_steps_missing_or_zero(self):
        from test_insights import NOW, sample, ZONE
        snapshot = self.home / "snapshot.json"
        snapshot.touch(mode=0o600)
        self.invoke.return_value = "fixture", "今天走了99999步。"
        insights.enable(self.home)
        for value, zone, expected in ((0, ZONE, "0步"), (None, ZONE, "未知"), (2345, "UTC", "未知")):
            snapshot.write_text(json.dumps(dict(schemaVersion="0.1",source="HealthKit",timeZone=zone,
                                           generatedAt=NOW.isoformat(), days=[sample(0,value,partial=True)])))
            answer = self.wait(self.add("今天走了几步？"))["answer"]
            self.assertIn(expected,answer)
            self.assertNotIn("99999",answer)

    def test_environment_requires_user_context(self):
        self.notes[self.key].update(text="今天怎么安排？")
        self.invoke.return_value = "fixture", "外面在下雨。可以先看看日程。"
        insights.enable(self.home)
        self.assertNotIn("下雨",self.wait()["answer"])

    def test_archived_previous_day_and_open_ended_question(self):
        import history_store
        from test_insights import ZONE, sample
        row = sample(1, 14876)
        with history_store.database(self.home) as db:
            db.execute("INSERT INTO days VALUES(?,?,?)", (row["date"], ZONE, json.dumps(row)))
        insights.enable(self.home)
        self.assertIn("14876步", self.wait(self.add("昨天走了几步？"))["answer"])
        self.assertEqual(self.wait(self.add("今天怎么锻炼？"))["answer"], REPLY)

    def test_plan_recall_is_never_replaced_by_generic_data_words(self):
        insights.enable(self.home)
        self.notes[self.key].update(text="明天我打算去练单杠。你觉得还要了解什么？")
        self.invoke.return_value = "fixture", "明天打算什么时候练？"
        self.assertEqual(self.wait()["status"], "ready")
        second = self.add("我刚才打算做哪项运动？今天如果还没数据，不要猜。")
        expected = "你刚才说，明天打算去练单杠。"
        self.invoke.return_value = "fixture", expected
        self.assertEqual(self.wait(second)["answer"], expected)
        self.assertIn("单杠", str(json.loads(self.invoke.call_args.args[1])))
        for text in ["今天我想做运动，需要哪些数据？", "我刚才说的运动计划是什么？", "今天下雨了，运动怎么安排？"]:
            self.assertIsNone(dialogue._local_reply(self.home, dict(self.notes[second], text=text)))

    def test_do_not_infer_omission_or_overwrite_an_explanation(self):
        cases = [
            ("今天到家了。", "今天为什么没练单杠？", False),
            ("没练。", "今天为什么没练单杠？", True),
            ("没练，因为要加班。", "今天为什么没练单杠？", False),
            ("他今天没练。", "为什么没练？", False),
        ]
        for text, question, keep in cases:
            answer, details = dialogue._followup("{}", text, "明白。"+question)
            self.assertEqual(question in answer, keep)
            self.assertEqual("上次追问" in details, keep)
            if text.startswith("他"):
                self.assertNotIn("反馈", details)
        for text in ("朋友告诉我，他打算练单杠。","同事说，打算练单杠。", "如果明天打算练单杠，该几点去？"):
            self.assertNotIn("本人计划", dialogue._followup("{}", text, "好。")[1])
        for text in ("朋友说，吃了一碗荞麦凉面。", "我打算明天，吃了一碗荞麦凉面。"):
            fact = dict(FACT, evidence="吃了一碗荞麦凉面")
            self.assertEqual(dialogue._extract([fact], text), [])

    def test_today_overview_and_mixed_recall(self):
        insights.enable(self.home)
        self.invoke.return_value = "fixture", "你刚才说要练单杠。今天的数据我暂时看不到。"
        key = self.add("刚才约的是什么？今天走了多少步？")
        result = self.wait(key)
        self.assertIn("说要练单杠",result["answer"])
        self.assertIn("步数未知",result["answer"])
        self.assertNotIn("看不到",result["answer"])
        view = dialogue._local_reply(self.home, dict(self.notes[key], text="今天看到了什么？"))
        self.assertIn("睡眠",view)
        self.assertIn("步数",view)
        self.assertIn("锻炼",view)

    def test_no_inference_from_response_and_no_replay_in_history(self):
        original = "这两天感觉好转了。"
        for claim in ("明显缓解说明问题不严重，不用担心。", "好转得快，多半是轻微问题。",
                      "涂完之后舒服了，说明程度比较轻。", "有了效果，问题应该不大。",
                      "既然见效了，那就放心吧。", "基本可以排除严重情况。", "说明只是小毛病。",
                      "应该只是一般的小伤。", "抹了后好转，这么看没伤到深处。",
                      "好得这么快，应该不是什么大问题。", "从目前的反应来看，程度不算太重。"):
            answer, facts = dialogue._decode(claim, original)
            self.assertNotEqual(answer, claim)
            self.assertIn("无法判断", answer)
            self.assertFalse(facts)
        insights.enable(self.home)
        self.wait()
        unsafe = "好转得快，说明症状很轻，可以不用担心。"
        with dialogue._store(self.home,write=True) as db:
            db.execute("UPDATE turns SET answer=?", (unsafe,))
            db.execute("INSERT OR REPLACE INTO followups VALUES(?,?,?)",
                       (self.key,1,json.dumps({"上次追问":unsafe})))
        follow = self.add("接着聊。")
        self.wait(follow)
        self.assertNotIn(unsafe, str(json.loads(self.invoke.call_args.args[1])))
        self.assertNotIn(unsafe,str(dialogue.memory(self.home, DAY)))
        self.assertNotIn(unsafe,self.poll()["answer"])

    def test_nonmedical_improvement_can_be_acknowledged(self):
        phrase = "听到你感觉好些了。今天散步时感觉怎么样？"
        self.assertEqual(dialogue._decode(phrase, "今天好些。")[0], phrase)

    def test_improvement_is_not_a_measure_of_irritation_or_injury(self):
        for phrase in ("用后好转说明这次刺激不算大。", "反应好转，可见刺激程度不太大。",
                       "擦了后舒服些，看来这次的刺激很小。", "症状减轻，应该只有一点点损伤。",
                       "涂了就有改善，看来受损程度相当有限。", "肿消了，可见损伤范围很小。",
                       "好转这么快，说明只是略有刺激。", "缓解之后看起来损伤并不算大。"):
            with self.subTest(phrase=phrase):
                self.assertTrue(dialogue._unsupported(phrase))
                self.assertEqual(dialogue._decode(phrase, "")[0], dialogue._UNCERTAIN_REPLY)
        self.assertTrue(dialogue._unsupported("刺激不算大。", "使用以后感觉好转了。"))
        for phrase in ("最近睡得好些了，步数变化不算大。", "晚饭后舒服些了，今天散步的强度不大。",
                       "这周训练刺激不算大，明天想练什么？", "这杯咖啡的刺激性比较小。",
                       "你说已经好转了。今天的风不算大。", "好转了也不能据此认定刺激不算大。"):
            with self.subTest(phrase=phrase):
                self.assertFalse(dialogue._unsupported(phrase))

    def test_older_irritation_claim_is_hidden_but_never_deleted(self):
        insights.enable(self.home)
        self.wait()
        unsafe = "用后好转说明这次刺激不算大。"
        with dialogue._store(self.home, write=True) as db:
            db.execute("UPDATE turns SET answer=? WHERE id=?", (unsafe, self.key))
            db.execute("INSERT INTO followups VALUES(?,?,?)",
                       (self.key, 1, json.dumps({"上次追问": unsafe})))
        self.assertEqual(self.poll()["answer"], dialogue._UNCERTAIN_REPLY)
        self.assertFalse(dialogue.memory(self.home, DAY))
        self.wait(self.add("接下来呢？"))
        self.assertNotIn(unsafe, str(json.loads(self.invoke.call_args.args[1])))
        with dialogue._store(self.home) as db:
            self.assertEqual(db.execute("SELECT answer FROM turns WHERE id=?",(self.key,)).fetchone()[0], unsafe)

    def test_live_answer_plain_text_read_only_poll_and_cross_route_idempotence(self):
        insights.enable(self.home)
        self.assertEqual(dialogue.poll(self.home,self.key,1)["status"], "error")
        self.assertFalse((self.home / "dialogue.sqlite3").exists())
        self.notes[self.key].update(text="想和你聊聊走路，你问我一个问题吧。")
        self.invoke.return_value = "fixture", "**你平时喜欢在哪里散步？** 什么时候走？"
        self.assertEqual(dialogue.request(self.home,self.key,1,live=True)["status"], "pending")
        result = self.wait()
        self.assertEqual(result["answer"], "你平时喜欢在哪里散步？")
        path = self.home / "dialogue.sqlite3"
        stamp = path.stat().st_mtime_ns
        for _ in range(4):
            self.assertEqual(dialogue.poll(self.home,self.key,1), result)
            self.assertEqual(dialogue.request(self.home,self.key,1,live=True), result)
        self.assertEqual(path.stat().st_mtime_ns, stamp)
        self.invoke.assert_called_once()
        sent = json.loads(self.invoke.call_args.args[1])
        self.assertIn("口语", sent["messages"][0]["content"])
        self.assertLess(sent["max_tokens"], 1280)
        self.assertNotIn("只记录的合成信息",str(sent))
        self.notes[self.key].update(revision=2)
        self.assertEqual(dialogue.poll(self.home,self.key,1)["status"], "error")

    def test_live_interrupt_while_previous_turn_waits(self):
        insights.enable(self.home)
        first = threading.Event()
        def reply(config, body):
            if TEXT in str(json.loads(body)):
                first.set()
                self.release.wait(3)
            return "fixture", "你更喜欢在哪里走？"
        self.invoke.side_effect = reply
        self.assertEqual(dialogue.request(self.home,self.key,1,live=True)["status"], "pending")
        self.assertTrue(first.wait(1))
        second = self.add("先不聊吃饭，聊聊散步。")
        self.assertEqual(dialogue.request(self.home,second,1,live=True)["status"], "pending")
        self.assertEqual(self.wait(second)["status"], "ready")
        self.assertEqual(dialogue.poll(self.home,self.key,1)["status"], "pending")
        self.assertEqual(self.invoke.call_count, 2)
        self.release.set()
        self.assertEqual(self.wait()["status"], "ready")
        self.assertEqual(self.invoke.call_count, 2)
        insights.disable(self.home)
        self.assertEqual(dialogue.poll(self.home,second,1)["status"], "disabled")

    def test_topic_memory_across_days_controlled_disclosure_and_retraction(self):
        import health_memory
        insights.enable(self.home)
        self.notes[self.key].update(day="2025-11-05",text="我明天打算练单杠，在家练。")
        self.invoke.return_value = "fixture", "练完后想聊聊感受吗？"
        self.assertEqual(self.wait()["status"],"ready")
        done = self.add("今天下雨，没练单杠。")
        self.notes[done].update(day="2025-11-06")
        self.assertEqual(self.wait(done)["status"],"ready")
        with dialogue._store(self.home) as db:
            events = health_memory.recall(db, self.home, dialogue._grant(self.home)[1], DAY, "以前练单杠了吗？")
            self.assertEqual([e["state"] for e in events], ["unknown","not_done"])
            self.assertEqual(events[1]["context"],["下雨"])
            self.assertEqual(events[0]["id"],self.key)
            self.assertEqual(events[1]["revision"],1)
            self.assertFalse(health_memory.recall(db,self.home,dialogue._grant(self.home)[1],DAY,"以前喝茶了吗？"))
        self.invoke.return_value = "fixture", "那次你说没练。"
        with patch.object(dialogue,"_CONTEXT",-1):
            self.assertEqual(self.wait(self.add("之前单杠练了没有？"))["status"],"ready")
        body = str(json.loads(self.invoke.call_args.args[1]))
        self.assertIn("本人表示未做",body)
        self.assertIn("下雨",body)
        self.assertNotIn("2025-11",body)
        self.assertNotIn("我明天打算练单杠，在家练。",body)
        self.assertNotIn(self.key,body)
        self.notes[done].update(revision=2,text="更正。")
        with dialogue._store(self.home) as db:
            rows=health_memory.recall(db,self.home,dialogue._grant(self.home)[1],DAY,"之前单杠练了没有？")
            self.assertEqual([e["state"] for e in rows],["unknown"])
        insights.disable(self.home)
        insights.enable(self.home)
        with dialogue._store(self.home) as db:
            self.assertFalse(health_memory.recall(db,self.home,dialogue._grant(self.home)[1],DAY,"之前单杠练了没有？"))

    def test_linked_memory_excludes_ordinary_and_ambiguous_or_unrelated_phrases(self):
        import health_memory
        insights.enable(self.home)
        self.invoke.return_value = "fixture", "你想从哪里开始？"
        for phrase in ("朋友说练了单杠。","如果明天下雨，我打算练单杠。",
                       "我没打算练单杠。","上了公交车，单杠怎么练？","我喝了水，单杠怎么练？",
                       "我没吃饭，准备练单杠。","三年前病历提到单杠，可能练过了。"):
            self.wait(self.add(phrase))
        self.add("我练了单杠。")
        with dialogue._store(self.home) as db:
            results = health_memory.recall(db,self.home,dialogue._grant(self.home)[1],DAY,"之前练单杠了吗？")
        self.assertFalse(any(r["state"] in ("done","not_done") for r in results))

    def test_live_recall_loses_authority_when_source_is_edited_in_flight(self):
        insights.enable(self.home)
        self.notes[self.key].update(day="2025-10-03",text="我已经练了单杠。")
        self.invoke.return_value = "fixture", "好。"
        self.wait()
        recalled = self.add("以前我练过单杠吗？")
        def change(*args):
            self.notes[self.key].update(revision=2,text="更正，那次没有练。")
            return "fixture", "那次你已经练了单杠。"
        self.invoke.side_effect = change
        self.assertEqual(dialogue.request(self.home,recalled,1,live=True)["status"],"pending")
        self.assertEqual(self.wait(recalled)["status"], "error")
        self.assertEqual(self.invoke.call_count, 2)

    def test_revocation_excludes_cached_dialogue_facts(self):
        insights.enable(self.home)
        self.wait()
        self.assertTrue(dialogue.facts(self.home, DAY))
        insights.disable(self.home)
        self.assertFalse(dialogue.facts(self.home, DAY))
        insights.enable(self.home)
        self.assertFalse(dialogue.facts(self.home, DAY))

    def test_direct_answer_linked_only_to_previous_explicit_question(self):
        import health_memory
        self.notes[self.key].update(text="我把单杠练习排在今天。")
        insights.enable(self.home)
        self.invoke.return_value = "fixture", "今天练单杠了吗？"
        self.wait()
        self.invoke.return_value = "fixture", "明白。"
        reply = self.add("没练，因为下雨。")
        self.wait(reply)
        grant = dialogue._grant(self.home)[1]
        with dialogue._store(self.home) as db:
            links = health_memory.recall(db,self.home,grant,DAY,"单杠")
        self.assertEqual([(r["id"],r["state"]) for r in links if r["id"]==reply], [(reply,"not_done")])
        self.notes[self.key].update(revision=2,text="原计划取消。")
        self.assertEqual(dialogue.poll(self.home,reply,1)["status"], "error")
        with dialogue._store(self.home) as db:
            self.assertFalse(health_memory.recall(db,self.home,grant,DAY,"单杠"))

    def test_prior_medical_text_and_private_numbers_are_not_repeated(self):
        insights.enable(self.home)
        self.notes[self.key].update(text="我看了以前的医院报告，步数是 17854 步。")
        self.wait()
        self.wait(self.add("我们聊聊今天。"))
        sent = str(json.loads(self.invoke.call_args.args[1]))
        self.assertNotIn("医院报告",sent)
        self.assertNotIn("17854",sent)

    def test_live_first_person_plan_before_independent_question_is_recalled_across_days(self):
        import health_memory
        insights.enable(self.home)
        self.notes[self.key].update(day="2025-11-05", text="明天我打算去练单杠，你最想了解什么？")
        self.invoke.return_value = "fixture", "你打算什么时候练？"
        self.assertEqual(dialogue.request(self.home,self.key,1,live=True)["status"], "pending")
        self.assertEqual(self.wait()["status"], "ready")
        grant = dialogue._grant(self.home)[1]
        with dialogue._store(self.home) as db:
            rows = health_memory.recall(db, self.home, grant, DAY, "以前单杠有什么安排？")
        self.assertEqual([(r["id"],r["revision"],r["kind"],r["state"]) for r in rows],
                         [(self.key,1,"plan","unknown")])
        with patch.object(dialogue,"_CONTEXT",-1):
            self.wait(self.add("以前提到过单杠吗？"))
        sent = str(json.loads(self.invoke.call_args.args[1]))
        self.assertIn("本人提过计划，是否执行未知", sent)
        self.assertNotIn("你最想了解什么", sent)
        self.notes[self.key].update(revision=2, text="更正，我没打算练单杠。")
        with dialogue._store(self.home) as db:
            self.assertFalse(health_memory.recall(db, self.home, grant, DAY, "单杠"))

    def test_question_split_preserves_assertion_and_rejects_ambiguous_scope(self):
        import health_memory
        insights.enable(self.home)
        grant = dialogue._grant(self.home)[1]
        with dialogue._store(self.home,write=True) as db:
            cases = [
                ("我练了单杠，你怎么看？", "done"),
                ("我今天练了单杠。你最想了解什么？", "done"),
                ("我计划明天练单杠, 你觉得呢?", "unknown"),
                ("我没练单杠，你还想问什么？", "not_done"),
                ("我练了单杠，对不对？", None),
                ("我练了单杠，是吗？", None),
                ("我是不是练了单杠，你知道吗？", None),
                ("假如我练了单杠，你怎么看？", None),
                ("如果明天有空，我打算练单杠，你觉得呢？", None),
                ("他练了单杠，你最想了解什么？", None),
                ("朋友说，我练了单杠，你怎么看？", None),
                ("小李说我练了单杠，你怎么看？", None),
                ("我听说过练单杠，你觉得如何？", None),
                ("我没打算练单杠，你觉得呢？", None),
                ("要是我练了单杠，你觉得呢？", None),
                ("我练了单杠吗？", None),
            ]
            for text, expected in cases:
                with self.subTest(text=text):
                    key=self.add(text)
                    health_memory.record(db,self.notes[key],grant,[])
                    row=db.execute("SELECT state FROM health_links WHERE id=?", (key,)).fetchone()
                    self.assertEqual(row and row[0],expected)

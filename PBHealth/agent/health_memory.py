"""Consent-scoped index of explicit turns. No backfill from ordinary reports or health records."""
import datetime as dt
import json
import re

# The original owner statement remains with checkins. Store only links and
# controlled categories here; never infer the subject from a device or a plan.
_TOPICS = {
    "单杠": "单杠|引体向上", "双杠": "双杠|臂屈伸", "步行": "散步|步行|走路|走了|快走",
    "跑步": "跑步|慢跑|跑了", "登山": "爬山|登山", "游泳": "游泳", "骑车": "骑车|骑行",
    "睡眠": "睡觉|睡眠|入睡|早睡|上床|睡了", "午睡": "午睡|小睡",
    "饮茶": "喝茶|喝了茶|绿茶|红茶|饮茶|岩茶", "咖啡": "咖啡|拿铁",
    "饮水": "喝水|饮水|喝了水", "早餐": "早餐|早饭", "午餐": "午餐|午饭", "晚餐": "晚餐|晚饭",
}
_SCENES = ("下雨", "出差", "加班", "在家", "在办公室", "在外地", "开会", "工作日", "休息日")
_REJECT = re.compile("他|她|朋友|同事|别人|孩子|家人|据说|听说|假如|如果|建议|模型|估计|可能|[？?「」“”]|"
                     "药|医院|病历|检查报告|医生|诊断|密码|账号|密钥|身份证|能不能|吗|有没有|了没有|是否|"
                     "是不是|要是|假设|倘若|万一|只要|除非|别人说|说我|转述|我们")
_PLAN = re.compile("约定|约好|打算|计划|准备|目标|明天要|我会|我决定|想坚持|承诺")
_MISSED = re.compile("没(?:有)?(?:练|做|走|跑|去|喝|吃|睡|完成|上|参加)|未完成|没能|取消了")
_DONE = re.compile("(?:练|做|走|跑|去|喝|吃|睡|爬|骑|游|参加|完成|上)(?:了|过了|完了)|已经完成|坚持了")
_LABELS = {"unknown": "本人提过计划，是否执行未知", "done": "本人表示已做", "not_done": "本人表示未做",
           "reported": "本人自述"}
_SCHEMA = """CREATE TABLE IF NOT EXISTS health_links(
 id TEXT NOT NULL, revision INTEGER NOT NULL, grant_id TEXT NOT NULL,
 day TEXT NOT NULL, recorded TEXT NOT NULL, zone TEXT NOT NULL, source TEXT NOT NULL,
 topic TEXT NOT NULL, kind TEXT NOT NULL, state TEXT NOT NULL, scene TEXT NOT NULL,
 PRIMARY KEY(id,revision,topic,kind,state))"""


def prepare(db):
    db.execute(_SCHEMA)
    db.execute("CREATE INDEX IF NOT EXISTS link_topic ON health_links(grant_id,topic,day DESC)")
    db.execute("""CREATE TABLE IF NOT EXISTS turn_sources(
         id TEXT, revision INTEGER, source_id TEXT, source_revision INTEGER,
         PRIMARY KEY(id,revision,source_id))""")


def _topics(text):
    return [key for key, pattern in _TOPICS.items() if re.search(pattern, text)]


_PRIVATE = re.compile(
    r"病历|医院|病案|处方|化验单|检查报告|检验报告|用药|疫苗|身份证|密钥|密码|手机号码|"
    r"\d{6,}|\d+(?:[.]\d+)?\s*(?:步|毫升|毫秒|分钟|小时|千卡|公斤|千克|毫克|公里|次/分)|"
    r"(?:血糖|血压|心率|心跳|步数|体重|身高|血氧|体温).{0,6}\d")


def allowed_history(text):
    return not _PRIVATE.search(text)


_FIRST_PERSON = re.compile(
    r"^(?:(?:昨天|今天|明天|今晚|明早|早上|中午|下午|晚上|刚才|刚刚|最近|这周|下周|周末|后天|昨晚|上午)\s*){0,3}我(?!们)")
_NEW_QUESTION = re.compile(
    r"^(?:那|接下来)?(?:你|您)(?:还|最|会|又|更|接下来|能|可以|有没有|还有){0,3}"
    r"(?:想|要|觉得|怎么看|如何|建议|推荐|问|关心|好奇|认为|希望|了解|需要|在意|有什么|有啥)")


def _assertion(sentence):
    """Detach an independent invitation, never a confirmation tag or a condition."""
    sentence = sentence.strip()
    if not _FIRST_PERSON.match(sentence):
        return sentence
    for comma in re.finditer("[，,]", sentence):
        tail = sentence[comma.end():].strip()
        if _NEW_QUESTION.match(tail) and re.search(r"[?？]|什么|怎么|如何|哪|呢|吗|啥", tail):
            # Retain every earlier clause for the usual attribution and intent checks.
            return sentence[:comma.start()].strip()
    return sentence


def record(db, note, grant, facts, question=None):
    """Called inside the ready-receipt transaction. A model statement alone is not evidence."""
    for sentence in re.split(r"[。！!；;\n]", note["text"]):
        sentence = _assertion(sentence)
        if _REJECT.search(sentence):
            continue
        topics = _topics(sentence)
        if (not topics and question and re.match(r"^(?:我|今天|还)?(?:没(?:有)?练|练了|练完了|练过了)(?:[，,]|$)", sentence)):
            # A terse answer inherits the activity only from a single explicit
            # question in the immediately preceding exchange.
            names = _topics(question)
            if len(names) == 1 and names[0] in ("单杠", "双杠") and "练" in question:
                topics = names
        if len(topics) != 1:
            continue  # ambiguous scope for a single outcome
        topic = topics[0]
        scene = [s for s in _SCENES if s in sentence and not re.search("(?:没|不|没有)"+s, sentence)]
        if _PLAN.search(sentence) and not re.search("不打算|没打算|不准备|没有计划|取消", sentence):
            kind, state = "plan", "unknown"
            scene = []  # a future plan is not evidence of a situation today
        elif _MISSED.search(sentence):
            kind, state = "outcome", "not_done"
        elif _DONE.search(sentence) and not re.search("不|没|准备|明天|假设", sentence):
            kind, state = "outcome", "done"
        elif any(topic in _topics(f["summary"]) for f in facts):
            kind, state = "statement", "reported"
        else:
            continue
        db.execute("INSERT OR IGNORE INTO health_links VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                   (note["id"], note["revision"], grant, note["day"], note["recordedAt"], note["timeZone"],
                    note["source"], topic, kind, state, json.dumps(scene)))


def recall(db, home, grant, day, text, *, exclude=None):
    """Latest source-verified links for the requested topics. Local references only."""
    from checkins import latest
    topics = _topics(text)[:2]
    if not topics or not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='health_links'").fetchone():
        return []
    placeholders = ",".join("?" for _ in topics)
    rows = db.execute(f"""SELECT h.* FROM health_links h JOIN turns t USING(id,revision,grant_id)
        WHERE t.status='ready' AND h.grant_id=? AND h.topic IN ({placeholders}) AND h.day<=?
        AND h.id<>? ORDER BY h.day DESC,t.started DESC LIMIT 16""",
        (grant, *topics, day, exclude or ""))
    result = []
    for row in rows:
        note = latest(home, row["id"])
        if not note or note["revision"] != row["revision"] or note["day"] != row["day"]:
            continue
        if not _topics(note["text"]) and not supported(db, home, row["id"], row["revision"]):
            continue
        item = dict(row)
        item["context"] = json.loads(item.pop("scene"))
        result.append(item)
        if len(result) >= 4:
            break
    return result[::-1]


def valid(home, refs):
    """A late reply cannot restore superseded supporting evidence."""
    from checkins import latest
    for key, revision in refs.items():
        current = latest(home, key)
        if not current or current["revision"] != revision:
            return False
    return True


def supported(db, home, key, revision):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='turn_sources'").fetchone():
        return True  # Legacy turns have no cross-day links.
    rows = db.execute("SELECT source_id,source_revision FROM turn_sources WHERE id=? AND revision=?",
                      (key, revision))
    return valid(home, dict(rows))


def context(db, home, grant, note, refs):
    """Only coarse category, owner evidence state, elapsed days and stated surroundings leave the Hub."""
    day = dt.date.fromisoformat(note["day"])
    rows = recall(db, home, grant, note["day"], note["text"], exclude=note["id"])
    refs.update((r["id"], r["revision"]) for r in rows)
    return [{"项目": r["topic"], "记录距今几天": (day-dt.date.fromisoformat(r["day"])).days,
             "本人记录": _LABELS[r["state"]], "当时提及的场景": r["context"]} for r in rows]

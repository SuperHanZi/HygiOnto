"""Local daily evidence and a separately authorized, bounded evidence review."""
import argparse
from bisect import bisect_left, insort
from collections import defaultdict
import contextlib
import datetime as dt
import fcntl
import hashlib
import math
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
from zoneinfo import ZoneInfo

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from contract import validate
from history_store import check_private_db
from model_provider import ModelError, ModelProvider

VERSION = 2
METRICS = {
    "sleep_night_window": ("夜间窗口睡眠", "分钟"),
    "steps": ("步数", "步"),
    "walking_distance": ("步行及跑步", "公里"),
    "exercise_minutes": ("锻炼", "分钟"),
    "hrv_sdnn": ("心率变异性", "毫秒"),
    "resting_hr": ("静息心率", "次/分"),
    "dietary_water": ("饮水记录", "毫升"),
    "dietary_energy": ("膳食能量记录", "千卡"),
    "dietary_caffeine": ("咖啡因记录", "毫克"),
    "body_mass": ("体重记录", "公斤"),
}
SCHEMA = """
CREATE TABLE IF NOT EXISTS days(day TEXT PRIMARY KEY, signature TEXT, revisions TEXT, report TEXT);
CREATE TABLE IF NOT EXISTS settings(name TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS attempts(id TEXT PRIMARY KEY, started REAL, outcome TEXT, response TEXT);
"""


def _digest(obj):
    return hashlib.sha256(json.dumps(obj, sort_keys=True, allow_nan=False).encode()).hexdigest()


@contextlib.contextmanager
def _store(home, write=False):
    path = home / "insights.sqlite3"
    check_private_db(path)
    if write:
        os.close(os.open(path, os.O_NOFOLLOW | os.O_CREAT | os.O_WRONLY, 0o600))
    uri = path.absolute().as_uri() + ("?mode=rw" if write else "?mode=ro")
    with contextlib.closing(sqlite3.connect(uri, uri=True, timeout=2 if write else 0.1)) as db:
        if write:
            db.executescript(SCHEMA)
            if "focus" in {r[1] for r in db.execute("PRAGMA table_info(attempts)")}:
                # Preserve reservations from the earlier, narrower review protocol.
                db.execute("ALTER TABLE attempts RENAME COLUMN focus TO response")
        yield db


def _notes(home, day=None):
    try:
        import checkins
    except ModuleNotFoundError as e:
        if e.name != "checkins":
            raise
        return []
    return checkins.current(home, day)


def _revisions(notes):
    return _digest(sorted((n["id"], n["revision"]) for n in notes))


# Match whole clauses. An unrecognized subject, qualification, question or negation
# must not turn into a claim. Only fixed vocabulary and bounded quantities can escape.
_NUM = r"(?:[0-9]{1,4}(?:[.][0-9]{1,2})?|[一二三四五六七八九十百千两零半]{1,6})"
_AMOUNT = rf"{_NUM}(?:小碗|大碗|碗|杯|瓶|份|个|块|片|克|毫升|口|斤|根|颗|只|勺)"
_TIME = rf"{_NUM}(?:个小时|小时|分钟|分|公里|千米|步|米|圈)"
_FOOD = ("米饭|饭|面条|面包|鸡蛋|牛肉|鸡肉|鱼|蔬菜|青菜|苹果|香蕉|水果|粥|面|"
         "早饭|早餐|午饭|午餐|晚饭|晚餐|黄瓜|豆腐|酸奶|鸡胸肉|红薯|沙拉|包子|馒头")
_DRINK = "水|白水|白开水|温水|茶|绿茶|红茶|岩茶|咖啡|黑咖啡|拿铁|牛奶|豆浆|啤酒|酒|汤"
_RULES = [
    ("diet", rf"吃(?:了|过|完了)?({_AMOUNT})?({_FOOD})", "进食"),
    ("diet", rf"喝(?:了|过|完了)?({_AMOUNT})?({_DRINK})", "饮用"),
    ("activity", rf"(走路|走|散步|跑步|慢跑|跑|爬山|登山|游泳|骑车|运动|锻炼)了?({_TIME})", "活动"),
    ("activity", r"(散步|跑步|慢跑|爬山|登山|游泳|骑车|运动|锻炼)了", "活动"),
    ("sleep", rf"(午睡|睡觉|睡)了?({_TIME})", "作息"),
    ("sleep", r"(睡得很好|睡得不错|睡得不好|没睡好|失眠了)", "睡眠感受"),
    ("state", r"(?:感觉|觉得)?((?:有点儿?|很|特别|比较|太|非常)?(?:累|困|疲惫|疲劳|无聊|开心|烦躁|紧张|焦虑|没精神|精力充沛|精神好|心情好|心情不好))了?", "感受"),
]
_PREFIX = re.compile(r"^(?:我|今天|刚刚|刚才|早上|中午|下午|晚上|早饭|午饭|晚饭|早餐|午餐|晚餐){0,4}")
_BLOCK = re.compile(r"打算|准备|计划|明天|想要|希望|预计|估[计算]|可能|大概|模型|据说|他说|她说|别人|朋友|听说|说我|建议|如果|假如|[?？「」“”]|[要将会想]|没有|没吃|没喝|不要|不会|不打算")


def _facts(notes):
    facts = []
    for note in notes:
        for sentence in re.split(r"[。！!\n]", note["text"]):
            uncertain = False
            for clause in re.split("[，,；;、]", sentence):
                if re.search("他|她|家人|别人|朋友|孩子|爸爸|妈妈|同事|同学|说|估计|模型|打算|计划|明天|如果|假如|准备", clause):
                    uncertain = True
                if uncertain or _BLOCK.search(clause):
                    continue
                text = _PREFIX.sub("", clause.strip())
                for kind, pattern, label in _RULES:
                    match = re.fullmatch(pattern, text)
                    if match:
                        words = " ".join(x for x in match.groups() if x)
                        facts.append(dict(kind=kind, summary=f"本人自述{label} · {words}"))
                        break
    return facts


def _inputs(home, now, records):
    rows, invalid = {}, 0
    path = home / "history.sqlite3"
    check_private_db(path)
    if path.exists():
        try:
            with contextlib.closing(sqlite3.connect(path.absolute().as_uri() + "?mode=ro",
                                                    uri=True, timeout=2)) as db:
                data = db.execute("SELECT day,zone,payload FROM days ORDER BY day").fetchall()
        except sqlite3.DatabaseError as exc:
            # A locked store should retry, not temporarily erase valid cached history.
            code = getattr(exc, "sqlite_errorcode", 0) & 255
            if (code not in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB)
                    and "no such table" not in str(exc) and "no such column" not in str(exc)):
                raise
            data, invalid = [], 1
        for day, zone, payload in data:
            try:
                row = json.loads(payload)
                local = ZoneInfo(zone)
                date = dt.date.fromisoformat(day)
                if (date >= now.astimezone(local).date() or row["date"] != day
                        or row["partial"] is not False):
                    raise ValueError
                end = dt.datetime.combine(date, dt.time.max, local)
                validate(dict(schemaVersion="0.1", source="HealthKit", timeZone=zone,
                              generatedAt=end.isoformat(), days=[dict(row, partial=True)]))
                rows[day] = (zone, row, "history")
            except (TypeError, ValueError, LookupError, OverflowError, RecursionError):
                invalid += 1
    path = home / "snapshot.json"
    check_private_db(path)
    if path.exists():
        try:
            snap = validate(json.loads(path.read_bytes()))
            for row in snap["days"]:
                # The live bucket replaces the older one, including explicit missing values.
                rows[row["date"]] = (snap["timeZone"], row, "snapshot")
        except (TypeError, ValueError, LookupError, OverflowError, RecursionError):
            invalid += 1
    reports = defaultdict(list)
    for note in records:
        reports[note["day"]].append(note)
    dates = set(rows) | set(reports)
    if not dates:
        return {}, reports, invalid, None
    newest = max(dates)
    zone = rows[newest][0] if newest in rows else reports[newest][0]["timeZone"]
    today = now.astimezone(ZoneInfo(zone)).date().isoformat()
    for day in dates | {today}:
        if day not in rows:
            local = reports[day][0]["timeZone"] if reports.get(day) else zone
            rows[day] = (local, {"partial": day == today, "metrics": {}}, "none")
    return rows, reports, invalid, today


class _Series:
    """One zone, aggregation method and reported saving-source set per series."""
    def __init__(self):
        self.dates = []
        self.values = []
        self.ordered = []

    def add(self, day, value):
        self.dates.append(day)
        self.values.append(value)
        insort(self.ordered, value)

    def windows(self, day):
        result = {}
        for n in (7, 30, 90, "all"):
            values = self.ordered if n == "all" else sorted(self.values[bisect_left(self.dates, day-n):])
            size = len(values)
            median = None
            if size >= 7:
                mid = size // 2
                median = values[mid] if size % 2 else values[mid-1] / 2 + values[mid] / 2
            result[str(n)] = {"days": size, "median": median}
        return result


def _analyze(day, row, origin, zone, notes, current, series):
    metrics, trends = {}, []
    ordinal = dt.date.fromisoformat(day).toordinal()
    for key, (label, unit) in METRICS.items():
        if key not in current:
            continue
        group = current[key]
        item = series[group].windows(ordinal)
        item["today"] = row["metrics"].get(key, {}).get("value")
        item["savingKinds"] = list(group[3])
        metrics[key] = item
        windows = []
        for period in ("7", "30", "90", "all"):
            title = "长期" if period == "all" else period + "天"
            value = item[period]["median"]
            summary = "未知" if value is None else f"{value:.1f}"
            windows.append(f"{title} {summary}（{item[period]['days']}日）")
        trends.append(f"{label}（{unit}）" + " · ".join(windows))
    if trends:
        trends.insert(0, f"{zone} · 此日前同口径完整日中位数，括号内为有效天数。少于 7 天留未知。")
        trends.append("按可见保存来源和算法分组。来源不详时无法确认设备一致。")
    return dict(facts=_facts(notes), trends=trends, interpretation=None, mode="local",
                metrics=metrics, partial=row["partial"], zone=zone, origin=origin)


def _backfill(db, rows, notes, now):
    existing = dict(db.execute("SELECT day,signature FROM days"))
    series, latest = defaultdict(_Series), defaultdict(dict)
    prefix = hashlib.sha256(str(VERSION).encode())
    changes = []
    for day in sorted(rows):
        zone, row, origin = rows[day]
        observed = {}
        for key, item in row["metrics"].items():
            if key in METRICS and item["state"] == "observed":
                group = (key, zone, item["method"], tuple(sorted(set(item.get("sourceProductKinds") or []))),
                         tuple(sorted(set(item.get("sources") or []))))
                latest[zone][key] = group
                observed[group] = item["value"]
        rev = _revisions(notes.get(day, []))
        prefix.update(_digest([day, zone, row["partial"], sorted(observed.items())]).encode())
        signature = _digest([prefix.hexdigest(), rev, origin])
        if existing.pop(day, None) != signature:
            result = _analyze(day, row, origin, zone, notes.get(day, []), latest[zone], series)
            result["updatedAt"] = now.astimezone(dt.timezone.utc).isoformat()
            changes.append((day, signature, rev, json.dumps(result, ensure_ascii=False)))
        if not row["partial"]:
            for group, value in observed.items():
                series[group].add(dt.date.fromisoformat(day).toordinal(), value)
    with db:
        db.executemany("DELETE FROM days WHERE day=?", ((d,) for d in existing))
        db.executemany("INSERT OR REPLACE INTO days VALUES(?,?,?,?)", changes)
    return len(changes) + len(existing)


# These are display phrases only. They never enter the evidence sent to a model.
_PLAIN = {
    "sleep_night_window": ("夜间睡眠", "你夜里睡得比平时", "一晚睡", "久", "短",
                           "接下来几天，可以留意睡醒后有没有精神。"),
    "steps": ("步数", "你走得比平时", "一天走", "多", "少",
              "接下来几天，可以看看工作日和休息日的步数有多大差别。"),
    "exercise_minutes": ("锻炼时间", "你锻炼的时间比平时", "一天锻炼", "长", "短",
                         "接下来几天，可以留意锻炼后和第二天早上的感受。"),
    "walking_distance": ("步行和跑步的总距离", "你步行和跑步的总距离比平时", "一天走和跑的距离合计", "长", "短",
                         "可以看看散步和跑步分别占了多少。"),
    "dietary_water": ("记录的饮水量", "记录下来的饮水量比平时", "一天记下的饮水量", "多", "少",
                      "可以先看看哪些时段有记录。漏记也会影响结果。"),
    "dietary_energy": ("记录的食物热量", "记录下来的食物热量比平时", "一天记下的食物热量", "多", "少",
                       "可以看看各餐是否都有记录。漏记一餐也会影响结果。"),
    "dietary_caffeine": ("记录的咖啡因", "记录下来的咖啡因比平时", "一天记下的咖啡因", "多", "少",
                         "可以留意最近喝茶或咖啡的时间有没有变化。"),
    "body_mass": ("体重", "记录的体重比平时", "体重", "高", "低",
                  "下次对照时，可以先看看称重时间是否相近。"),
    "resting_hr": ("安静时的心跳", "安静时的心跳比平时", "安静时每分钟心跳", "快", "慢",
                   "可以留意接下来几天安静时的心跳是否仍有同样的变化。"),
    "hrv_sdnn": ("相邻两次心跳间隔的变化", "相邻两次心跳间隔的变化比平时", "心跳间隔的变化幅度", "大", "小",
                 "可以先看接下来几天的记录，不用凭这一个数字判断身体状况。"),
}


def _amount(key, value):
    if key == "sleep_night_window":
        hours, minutes = divmod(round(value), 60)
        return (f"{hours}小时" if hours else "") + (f"{minutes}分钟" if minutes or not hours else "")
    if key in ("body_mass", "walking_distance"):
        number = f"{value:,.2f}".rstrip("0").rstrip(".")
    else:
        number = f"{value:,.0f}"
    return number + ("次" if key == "resting_hr" else METRICS[key][1])


def _plain_language(report):
    """Derive a short owner-only explanation from an already computed report."""
    metrics = report.get("metrics", {})
    selected = (report.get("evidence") or []) if report.get("mode") == "model" else []
    ranked = sorted((key for key in _PLAIN if key in metrics), key=lambda key: key not in selected)
    source = "只比较时区、可见来源和统计方式一致的记录。换设备或漏记都可能影响结果。"
    for key in ranked:
        item = metrics[key]
        usual = item["all"]
        for period, when in (("7", "最近一周"), ("30", "前30天"), ("90", "前90天")):
            recent = item[period]
            # The long reference contains the short window. Require at least a
            # further week of observed days outside that window before comparing.
            if (recent["days"] < 7 or recent["median"] is None or usual["median"] is None
                    or usual["days"] - recent["days"] < 7):
                continue
            label, action, measure, up, down, followup = _PLAIN[key]
            now, base = _amount(key, recent["median"]), _amount(key, usual["median"])
            if now == base:
                change = label + "和平时差不多"
            else:
                change = action + (up if recent["median"] > usual["median"] else down)
            count = recent["days"]
            scope = f"这{period}天里" if count == int(period) else f"这{period}天里有记录的{count}天中"
            note = (f"只看所选日期之前已结束的日子。前{period}天有{count}天可比，"
                    f"长期共{usual['days']}天，包含这{count}天。"
                    "把每天的数值从小到大排列，取中间的数，叫作中位数。"
                    "如果正好有两个居中的数，就取两者的平均值。" + source)
            return dict(headline=f"{when}，{change}。",
                        explanation=f"{scope}，通常{measure}约{now}，平时约{base}。",
                        nextObservation=followup, methodNote=note)
    if ranked:
        key = ranked[0]
        available = metrics[key]["7"]["days"]
        total = metrics[key]["all"]["days"]
        description = (f"前7天里，有{available}天记下了{_PLAIN[key][0]}。"
                       f"算上更早的记录，共有{total}天可以比较。")
    elif report.get("facts"):
        description = "这一天有你的自述，还没有足够的设备记录来判断变化。"
    else:
        description = "这一天还没有足够的记录。没有记录的日子，实际情况仍未知。"
    return dict(headline="还看不出和平时有什么不同。", explanation=description,
                nextObservation="等有了更多可比的记录再看，不用特意补填。",
                methodNote="近期和更早的日子各需要至少7天记录。缺记录的日子不按零计算。" + source)


def read(home, day):
    """Owner-only cache lookup. Never publish an earlier revision while a new one waits."""
    home = Path(home)
    try:
        with _store(home) as db:
            row = db.execute("SELECT revisions,report FROM days WHERE day=?", (day,)).fetchone()
        if row and row[0] == _revisions(_notes(home, day)):
            report = json.loads(row[1])
            # Dialogue facts arrive asynchronously. Join on each owner read rather
            # than cache a stale copy or send them to the automatic review.
            if (home / "dialogue.sqlite3").exists():
                import dialogue
                for fact in dialogue.facts(home, day):
                    words = fact["summary"].split("·")[-1].strip().split()
                    if not any(old["kind"] == fact["kind"] and all(w in old["summary"] for w in words)
                               for old in report["facts"]):
                        report["facts"].append(fact)
            report.update(_plain_language(report))
            return report
    except (sqlite3.Error, OSError, ValueError):
        pass
    return {}


def device_context(home, day):
    """Prior comparable windows remain usable as this turn awaits note processing."""
    try:
        with _store(Path(home)) as db:
            row = db.execute("SELECT report FROM days WHERE day=?", (day,)).fetchone()
        if row:
            metrics = json.loads(row[0])["metrics"]
            return _evidence(dict(facts=[], metrics=metrics))[1]
    except (sqlite3.Error, OSError, ValueError, KeyError, TypeError):
        pass
    return []


def _binding(db):
    row = db.execute("SELECT value FROM settings WHERE name='binding'").fetchone()
    return row[0] if row else None


def enable(home):
    home = Path(home)
    value = _digest([VERSION, ModelProvider(home).text_binding()])
    with _store(home, write=True) as db, db:
        db.execute("INSERT OR REPLACE INTO settings VALUES('binding',?)", (value,))
    return {"enabled": True}


def disable(home):
    with _store(Path(home), write=True) as db, db:
        db.execute("DELETE FROM settings WHERE name='binding'")
        db.execute("INSERT OR REPLACE INTO settings VALUES('chat_epoch',?)", (os.urandom(16).hex(),))
        _reset(db)
    return {"enabled": False}


def _reset(db):
    for day, data in db.execute("SELECT day,report FROM days WHERE json_extract(report,'$.mode') != 'local'").fetchall():
        report = json.loads(data)
        report.update(mode="local", interpretation=None)
        report.pop("evidence", None)
        db.execute("UPDATE days SET report=? WHERE day=?", (json.dumps(report, ensure_ascii=False), day))


def status(home):
    home = Path(home)
    if not (home / "insights.sqlite3").exists():
        return {"enabled": False}
    with _store(home) as db:
        setting = _binding(db)
        last = db.execute("SELECT outcome FROM attempts ORDER BY started DESC LIMIT 1").fetchone()
        state = dict(enabled=bool(setting), last=last[0] if last else None,
                     days=db.execute("SELECT COUNT(*) FROM days").fetchone()[0])
        if setting:
            try:
                target = ModelProvider(home).text_binding()
                if _digest([VERSION, target]) != setting:
                    state["error"] = "configuration_changed"
            except ModelError as error:
                state["error"] = str(error)
        return state


_LABELS = dict(diet="饮食自述", state="主观感受", activity="活动自述", sleep="睡眠自述")
_LABELS.update({key: label for key, (label, _) in METRICS.items()})


def _relative(reference, period):
    """Integer percentage, omitted for insufficient, identical coverage or zero base."""
    if (not reference["median"] or period["median"] is None
            or reference["days"] <= period["days"]):
        return None
    delta = (period["median"] / reference["median"] - 1) * 100
    return round(delta) if math.isfinite(delta) and abs(delta) <= 10000 else None


def _evidence(report):
    # All model text originates in the codebook. No verbatim transcript fragments,
    # absolute measurements, dates, names, identifiers, device strings or time zones.
    rows = {}
    for fact in report["facts"]:
        key = fact["kind"]
        rows[key] = dict(label=_LABELS[key], source="self")
    for key, m in report["metrics"].items():
        today = "未知" if m["today"] is None else "已有记录，日未结束"
        rows[key] = dict(label=_LABELS[key], source="day", today=today,
                         valid=[m[p]["days"] for p in ("7", "30", "90", "all")],
                         relativePct=[_relative(m["all"], m[p]) for p in ("7", "30", "90")])
    return list(rows), list(rows.values())


def _basis(item):
    if item["source"] == "self":
        return item["label"] + "仅作本人报告"
    for period, count, change in zip((7, 30, 90), item["valid"], item["relativePct"]):
        if change is not None:
            return (f"{item['label']}前{period}天中位数较长期约{change:+d}%"
                    f"（有效{count}日与{item['valid'][-1]}日）")
    return f"{item['label']}今日{item['today']}，前7天有效{item['valid'][0]}日"


# Only neutral connective and observation vocabulary is accepted. No executable
# instructions, free-form facts, diagnoses, measurements or causal explanations.
_WORDS = set("""
， 。 、 ； ？ 的 和 与 对 同 及 或 于 在 中 看 从 这 此 两者 两项 两类 线索 资料 数据 证据 信息
来自 来源 不同 同一 一起 分开 分别 并列 并 共同 同时 有 也 能 可 可以 适合 值得 目前 现有 合并
先 再 等 待 待到 到 等到 后 时 后续 随后 下一 下次 每次 接下来 日后 以后 今天 今日 当天 当日
日 明天 近日 近期 最近 近周 本周 下周 短期 长期 较长 更长 更 更加 近 远 未来 以往 过去 一段时间
时间 时段 窗口 周期 范围 期间 同期 日期 完整日 完整 全日 全天 尚未 尚 未 结束 完成 已经 仍 还
相同 同样 类似 一致 同步 并行 同向 走向 方向 差别 差异 变化 起伏 波动 趋势 情况 表现 关系
重叠 关联 对应 放在 放到 联系 结合 对照 对比 比较 参考 参照 基线 中位数 相对 幅度 偏离 有效
天数 日数 覆盖 缺口 缺失 缺测 空白 样本 口径 记录 日汇总 汇总 自述 感受 观察 回顾 回看 复查
留意 关注 查看 看看 了解 继续 持续 出现 延续 保持 重复 是否 有无 能否 会不会 会 跨 趋向 同步
来 判断 确认 确定 说明 解释 仅 只 作为 作 补充 充足 充分 单独 直接 不能 不可 不宜 不足以 暂不
暂时 暂 不 无法 代表 当作 算作 推断 把 将 并非 足够 可靠 清楚 明确 较 少 有限 不足 更少 分布
再看 综合 放在一起 放在一起看 一并 相互 互相 适宜 多个 有效日 其 各自 之间 下一个 下一次
""".split())
_REF = re.compile(r"@([0-9]{1,2})")


def _checked_sentence(text, ids, *, follow=False):
    if not isinstance(text, str) or not 6 <= len(text) <= 64:
        raise ModelError("invalid_review")
    mentions = {int(n) for n in _REF.findall(text)}
    if follow:
        if not mentions or not mentions <= ids or not text.startswith(("观察", "回看", "留意", "对照", "比较", "关注")):
            raise ModelError("invalid_review")
    elif mentions != ids:
        raise ModelError("invalid_review")
    # Bounded word segmentation, including ambiguous prefixes. No regex backtracking.
    words = _REF.sub("线索", text).replace(" ", "")
    ends = {0}
    for end in range(1, len(words) + 1):
        if any(start in ends and words[start:end] in _WORDS for start in range(max(0, end-6), end)):
            ends.add(end)
    if len(words) not in ends:
        raise ModelError("invalid_review")


def _unique(pairs):
    if len(pairs) != len(dict(pairs)):
        raise ValueError
    return dict(pairs)


def _validate_response(raw, evidence):
    try:
        result = json.loads(raw, object_pairs_hook=_unique)
        ids = result["evidence"]
        if (set(result) != {"evidence", "insight", "followUp"} or not isinstance(ids, list)
                or not min(2, len(evidence)) <= len(ids) <= 3
                or any(type(i) is not int or not 0 <= i < len(evidence) for i in ids)
                or len(set(ids)) != len(ids)
                or {evidence[i]["source"] for i in ids} != {item["source"] for item in evidence}):
            raise ValueError
        _checked_sentence(result["insight"], set(ids))
        _checked_sentence(result["followUp"], set(ids), follow=True)
        return result
    except (ValueError, KeyError, IndexError, TypeError, RecursionError):
        raise ModelError("invalid_review") from None


def _render(review, evidence):
    def expand(text):
        return _REF.sub(lambda m: evidence[int(m[1])]["label"], text).strip("。 ")
    basis = "，".join(_basis(evidence[i]) for i in review["evidence"])
    return f"{expand(review['insight'])}。{basis}。{expand(review['followUp'])}。"


def _review(client, target, evidence):
    text = (
        "你做个人日常回顾。分析今天线索和此前同来源、同口径、同一时区的完整日，"
        "综合值得一起看的两三条证据以及接下来可观察的变化。优先考虑相对变化、缺口和自述。"
        "self仅本人自述类别，不当实测。day仅健康日汇总。valid依次为前7、30、90天及长期有效日数，"
        "relativePct为前三段中位数相对长期中位数的百分比变化，窗口重叠，null不可比。"
        "今天未结束，不比较今日与全天。禁止下结论、编造事实、解释因果、医学判断、行动指令。"
        "仅输出JSON，键为evidence数组、insight和followUp两句简体中文，各不超过55字。"
        "evidence用从0起的整数索引，选2或3条，只有一条时选它。两种来源都有时必须都引用。"
        "insight用@编号指代每个已选项目，followUp以观察或回看开头，至少引用一个已选项目。"
        "不要直接写指标名、数字或升降，本地按引用自动附上名称和变化幅度。"
        "可用词有记录、线索、近期、长期、比较、趋势、波动、变化、有效日、缺口、覆盖、完整日、"
        "结合、对照、共同、分别、是否、同步、延续、差异、观察、回看。"
        '格式示例{"evidence":[0,1],"insight":"@0与@1可以在当天结束后一起回看。",'
        '"followUp":"观察@1近期的变化是否延续。"}按本次数据重写。输入按数组下标引用。\n'
        + json.dumps(evidence, ensure_ascii=False, separators=(",", ":")))
    answer = client.invoke("text", {"version": VERSION, "text": text}, binding=target, max_tokens=1536)
    return _validate_response(answer["content"], evidence)


def probe(home):
    client = ModelProvider(home)
    _review(client, client.text_binding(), [
        dict(label="饮食自述", source="self"),
        dict(label="步数", source="day", today="已有记录，日未结束",
             valid=[7, 25, 67, 130], relativePct=[15, 8, 2])])
    return {"probe": "ok"}


def _reserve(db, key, now, config_stamp):
    # A durable reservation precedes all I/O. Never automatically replay an ambiguous
    # receipt, even if the process dies, the gateway times out or the input is replayed.
    with db:
        db.execute("BEGIN IMMEDIATE")
        old = db.execute("SELECT outcome,response FROM attempts WHERE id=?", (key,)).fetchone()
        if old and not (old[0] in ("authentication", "forbidden") and old[1] != config_stamp):
            return old
        recent = db.execute("SELECT started,outcome FROM attempts WHERE started>? ORDER BY started DESC",
                            (now - 86400,)).fetchall()
        if len(recent) >= 4:
            return "budget", None
        if recent and now - recent[0][0] < (900 if recent[0][1] == "ok" else 3600):
            return "backoff", None
        if old:
            # The gateway refused authentication and the operator replaced the
            # configuration. Keep the rejection in the budget before trying again.
            db.execute("UPDATE attempts SET id=id||':'||started WHERE id=?", (key,))
        db.execute("INSERT INTO attempts VALUES(?,?,?,NULL)", (key, now, "unconfirmed"))
        return "reserved", None


def _save(db, day, signature, report, mode, text=None, refs=None):
    if (report["mode"], report["interpretation"], report.get("evidence")) != (mode, text, refs):
        report.update(mode=mode, interpretation=text, evidence=refs)
        with db:
            db.execute("UPDATE days SET report=? WHERE day=? AND signature=?",
                       (json.dumps(report, ensure_ascii=False), day, signature))


def _paused(home):
    mode = home / "operator-mode"
    check_private_db(mode)
    return mode.exists() and mode.read_bytes() != b"running"


def _stamps(home):
    # Include WAL commits. Empty sidecars can be created by read-only SQLite opens.
    values = []
    for name in ("history.sqlite3", "history.sqlite3-wal", "snapshot.json"):
        path = home / name
        check_private_db(path)
        try:
            stat = path.lstat()
        except FileNotFoundError:
            continue
        if stat.st_size or not name.endswith("-wal"):
            values.append((name, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns))
    return _digest(values)


def _interpret(home, db, day, now, binding, stamps):
    signature, rev, raw = db.execute(
        "SELECT signature,revisions,report FROM days WHERE day=?", (day,)).fetchone()
    report = json.loads(raw)
    keys, evidence = _evidence(report)
    if not binding or not evidence:
        _save(db, day, signature, report, "local")
        return "local"
    client = ModelProvider(home)

    def valid():
        return (binding == _binding(db) and not _paused(home) and stamps == _stamps(home)
                and _revisions(_notes(home, day)) == rev)

    try:
        target = client.text_binding()
        if _digest([VERSION, target]) != binding:
            raise ModelError("configuration_changed")
    except ModelError as error:
        _save(db, day, signature, report, "error")
        return str(error)
    if not valid():
        return "superseded"
    key = _digest([VERSION, day, binding, evidence])
    file_info = client.file.lstat()
    config_stamp = _digest([file_info.st_ino, file_info.st_ctime_ns])
    outcome, response = _reserve(db, key, now.timestamp(), config_stamp)
    if outcome == "reserved":
        _save(db, day, signature, report, "pending")
        try:
            if not valid():
                raise ModelError("superseded")
            review = _review(client, target, evidence)
            response = json.dumps(review, ensure_ascii=False)
            outcome = "ok"
        except ModelError as error:
            outcome = str(error)
            if outcome in ("authentication", "forbidden"):
                response = config_stamp
        with db:
            db.execute("UPDATE attempts SET outcome=?,response=? WHERE id=?", (outcome, response, key))
    if not valid():
        return "superseded"
    if outcome == "ok":
        review = _validate_response(response, evidence)
        refs = [keys[i] for i in review["evidence"]]
        _save(db, day, signature, report, "model", _render(review, evidence), refs)
    elif outcome in ("budget", "backoff"):
        _save(db, day, signature, report, "pending")
    else:
        _save(db, day, signature, report, "error")
    return outcome


def _refresh(home, db, now):
    stamps = _stamps(home)
    records = _notes(home)
    signature = _digest([VERSION, stamps, _revisions(records)])
    row = db.execute("SELECT value FROM settings WHERE name='inputs'").fetchone()
    cached = json.loads(row[0]) if row else {}
    current = now.astimezone(ZoneInfo(cached.get("zone", "UTC"))).date().isoformat()
    changes = 0
    if (cached.get("signature") == signature and cached.get("day") == current
            and db.execute("SELECT 1 FROM days WHERE day=?", (current,)).fetchone()):
        today, count, invalid = current, cached["days"], cached["invalid"]
    else:
        rows, notes, invalid, today = _inputs(home, now, records)
        count = len(rows)
        if _stamps(home) != stamps:
            return {"result": "superseded"}
        changes = _backfill(db, rows, notes, now)
        cached = dict(signature=signature, day=today, days=count, invalid=invalid,
                      zone=rows[today][0] if today else "UTC")
        with db:
            db.execute("INSERT OR REPLACE INTO settings VALUES('inputs',?)", (json.dumps(cached),))
    binding = _binding(db)
    outcome = _interpret(home, db, today, now, binding, stamps) if today else "empty"
    return dict(enabled=bool(binding), updated=changes, days=count, invalid=invalid, result=outcome)


def refresh(home, now):
    """An exclusive worker. No SQLite write transaction spans model I/O."""
    if now.utcoffset() is None:
        raise ValueError("Aware time required")
    home = Path(home)
    if _paused(home):
        return {"result": "paused"}
    path = home / "insights.lock"
    check_private_db(path)
    with os.fdopen(os.open(path, os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o600), "wb") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {"result": "busy"}
        with _store(home, write=True) as db:
            return _refresh(home, db, now)


def main():
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("--home", type=Path, required=True)
    commands = {"enable": enable, "disable": disable, "status": status,
                "probe": probe, "refresh": lambda home: refresh(home, dt.datetime.now(dt.timezone.utc))}
    parser.add_argument("action", choices=tuple(commands))
    args = parser.parse_args()
    try:
        result = commands[args.action](args.home)
        print(json.dumps(result))
        return 0
    except ModelError as error:
        print(json.dumps({"error": str(error)}))
    except Exception:
        print('{"error":"storage_or_input"}')
    return 1


if __name__ == "__main__":
    raise SystemExit(main())

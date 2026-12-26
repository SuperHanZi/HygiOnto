"""Render one local daily.query result to offline HTML. No writes, scripts or network."""
import argparse
from contextlib import closing
import json
import datetime as dt
from html import escape
from pathlib import Path
import sqlite3
import sys
from zoneinfo import ZoneInfo

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))

import daily
from contract import timestamp, validate
from history_store import finite, check_private_db, check_ring

MEALS = {"breakfast":"早餐", "lunch":"午餐", "dinner":"晚餐", "snack":"加餐"}
REASONS = {
    "missing_ring":"缺少当天圆环", "unverified":"手表来源或覆盖待核", "zone":"时区不一致",
    "stale":"查询或手表活动记录超过 30 分钟", "conflict":"记录或安排有冲突",
    "paused":"已暂停", "refused":"本人已拒绝", "quiet":"安静时段", "answered":"已有答复",
    "disabled":"未开启提醒", "daily_limit":"当天联系机会已用", "expired":"已过约定时段",
    "discomfort":"本人反馈不适", "rest":"优先休息", "future":"未到约定日期", "closed":"当天已结束"
}

STYLE = """
*{box-sizing:border-box} body{margin:0;background:#f3f3ec;color:#183f39;
font:16px/1.6 -apple-system,BlinkMacSystemFont,"PingFang SC","Microsoft YaHei",sans-serif}
main{max-width:1060px;margin:auto;padding:4vw 3vw} header,.bar,footer{display:flex;
justify-content:space-between;align-items:center;gap:.6rem;flex-wrap:wrap}
header{border-top:5px solid;padding-top:16px} .bar{margin:16px 0 22px;color:#44655c}
h1,h2,p{margin:0}h1{font-size:clamp(1.7rem,4vw,2.6rem);letter-spacing:.03em}
h2{font-size:1.15rem} strong{display:block;font-size:1.3rem;margin:.6rem 0}
aside{background:#dcebe2;padding:6px 12px;border-radius:6px;font-size:.91rem;font-weight:bold}
.demo{background:#ffe4ab;color:#703407} .grid{display:grid;grid-template-columns:1fr 1fr;gap:16px}
section{padding:22px 24px;background:#fff;border:1px solid #d8e1da;border-radius:14px;break-inside:avoid}
section:last-child{background:#e0eee6} b{font-size:.78rem;margin-right:.7rem;letter-spacing:.08em;
font-weight:600;color:#677e75}ul{padding:0;margin:0;list-style:none}li{padding:7px 0;
border-top:1px solid #dce5de;font-size:.95rem}time{font-variant-numeric:tabular-nums;
color:#356659;margin-right:.75em;white-space:nowrap}footer{font-size:.83rem;color:#49675f;margin-top:16px}
@media(max-width:730px){.grid{grid-template-columns:1fr}section{padding:16px}main{padding:20px 14px}}
@media print{body{background:white;font-size:12px}main{padding:0}.grid{grid-template-columns:1fr 1fr}
li{font-size:12px}strong{font-size:15px}section{padding:12px}aside{border:1px solid}}
"""


def value(n, unit="分钟"):
    return f"{n:g} {unit}" if finite(n) else "未知"


def portion(meal, field, unit):
    method = {"measured":"实测 ", "estimated":"暂估 "}.get(meal.get(field+"_method"), "")
    return method + value(meal.get(field), unit)


def compact(rows, limit=5):
    if len(rows) <= limit:
        return rows
    return rows[:1] + [("", f"中间另有 {len(rows)-limit+2} 条变化")] + rows[-(limit-2):]


def water_rows(record, time, *, full=False):
    current = record["current"]
    info = current.get("@water", current.get("water", {}))
    if not info.get("basis"):
        return [("", "饮水记录未知")]
    comparison = {"match":"明细与汇总相符", "different":"明细与汇总不一致，待核",
                  "unknown":"缺少可比依据"}[info["comparison"]]
    label = "当日累计（截至快照）" if info["partial"] else "当日汇总"
    rows = [(time(info["summary_at"]) if info["summary_at"] else "",
             "饮水 · 健康库"+label+" "+value(info["summary_ml"], "毫升"))]
    details = []
    for r in info["records"]:
        flag = {True:"手工录入", False:"未标为手工录入", None:"录入方式未知"}.get(r["manual"], "来源待核")
        device = {"iPhone":"iPhone", "AppleWatch":"Apple Watch"}.get(r["device"], "健康库")
        details.append((time(r["start"]), device+" 保存 · "+flag+" "+value(r["value"], "毫升")))
    if details:
        rows.extend(details if full else compact(details, 3))
        rows.append(("", f'可见明细 {len(details)} 笔 · '+value(info["history_ml"], "毫升")+"，"+comparison))
    labels = {"measured":"实测核量", "confirmed_by_owner":"本人核量", "verified_label":"标签核量",
              "estimated":"暂估", "self_report":"本人自述"}
    notes = [(time(e["recorded"]), labels[e["evidence"]]+" "+value(e["value"],"毫升"))
             for group in ("verified", "statements", "estimates") for e in info[group]]
    rows.extend(notes if full else compact(notes, 3))
    rows.append(("", ("" if info["verified"] else "已核量未知。")+"饮水各来源分列，不相加。"))
    return rows


def meal_section(record, time, *, include_water=True):
    current = record["current"].get("meal", {}).get("meals", {})
    changed = {}
    events = []
    evidence = {(e["id"], e["version"]):e for e in record["evidence"]}
    for entry in record["timeline"]:
        if entry["topic"] != "meal":
            continue
        for key, meal in entry["meals"].items():
            old = changed.get(key, {})
            if old == meal:
                continue
            basis = [evidence[pair] for pair in meal["basis"].items() if pair in evidence]
            label = MEALS.get(key, "餐食")
            facts = []
            if meal["observed"] and not old.get("observed"):
                source = "照片" if any(e["source"] == "photo" for e in basis) else "模型观察"
                facts.append(source+"仅作观察，不能确认本人吃过")
            from_reference = False
            for field, unit, food in (("rice_g", "克", "米饭"), ("tea_ml", "毫升", "茶量")):
                if (old.get(field), old.get(field+"_method", "unknown")) == (meal[field], meal[field+"_method"]):
                    continue
                if old.get(field+"_method") == "estimated" and meal[field] is None:
                    cup_change = False
                    for e in basis:
                        prior = evidence.get((e["id"], old["basis"].get(e["id"])))
                        if prior and e["kind"] == "statement" and prior["data"].get("cup") != e["data"].get("cup"):
                            cup_change = True
                    why = "口述更正用杯，" if cup_change and field == "tea_ml" else "依据变化，"
                    facts.append(why+"撤回"+food+"暂估 "+value(old[field], unit))
                elif meal[field] is not None:
                    from_reference |= meal[field+"_method"] == "estimated"
                    facts.append(food+portion(meal, field, unit))
                else:
                    facts.append(food+"改为未知")
            if from_reference:
                label += "口述与参照"
            if meal["vegetables"] is not None and old.get("vegetables") != meal["vegetables"]:
                facts.append("本人说吃了蔬菜" if meal["vegetables"] else "本人说没吃蔬菜")
            elif meal["vegetables"] is None and old.get("vegetables") is not None:
                facts.append("是否吃过蔬菜改为未知")
            if facts:
                events.append((time(entry["checked"]), label+" · "+"，".join(facts)))
        for key in sorted(changed.keys()-entry["meals"].keys()):
            events.append((time(entry["checked"]), MEALS.get(key, "餐食")+"记录已撤回"))
        changed = entry["meals"]
    if not current:
        title = "本人餐食摄入未知"
    elif len(current) == 1:
        meal = next(iter(current.values()))
        title = "米饭"+portion(meal, "rice_g","克")+" · 茶量"+portion(meal, "tea_ml","毫升")
    else:
        title = f"有 {len(current)} 餐记录，按餐分别核对"
    events = compact(events) or [("", "缺少可核实的餐食记录，不追问。")]
    return title, events + water_rows(record, time) if include_water else events


def sleep_section(record, time):
    result = record["current"].get("sleep", {})
    rows = []
    stages = []
    for e in record["evidence"]:
        if e.get("void") or result.get("basis", {}).get(e["id"]) != e["version"]:
            continue
        d = e["data"]
        if e["kind"] == "sleep_note":
            n = d.get("awakenings_reported")
            note = "自述醒来 "+value(n, "次") if finite(n) else "本人睡眠自述"
            rows.append((time(e["recorded"]), note+"，与手表分期分开记录"))
        elif e["kind"] == "stage":
            start, end, _ = daily.night_interval(e)
            if start < end:
                stages.append((start, end, timestamp(e["received"])))
    if stages:
        starts, ends, receipts = zip(*stages)
        start = min(starts).isoformat()
        end = max(ends).isoformat()
        received = max(receipts).isoformat()
        rows.append((time(received), f"手表分期已收，记录范围 {time(start)} 至 {time(end)}"))
    for a,b in result.get("gaps", []):
        rows.append(("", f"{time(a)} 至 {time(b)} 缺少一致分期，睡眠状态未知"))
    if result.get("naps"):
        rows.append(("", "午睡另列，未叠加到夜间"))
    if result.get("summary_minutes") is not None:
        rows.append(("", "健康快照的夜间汇总为 "+value(result["summary_minutes"])+"，与分期分列"))
    title = "可核睡眠 "+value(result.get("observed_minutes")) if stages else "手表分期未见，实际睡眠未知"
    return title, compact(rows) or [("", "缺少可核对的时间段。")]


def exercise_section(record, time, *, show_source=True):
    activity = record["current"].get("activity", {})
    plans = {e["id"] for e in record["evidence"] if e["kind"] == "plan" and e["data"].get("topic") == "walk"}
    rows, last = [], {}
    for e in record["timeline"]:
        if e["topic"] not in plans:
            continue
        state = e["state"]
        signature = (state, e.get("start"), e.get("reason"))
        if last.get(e["topic"]) == signature:
            continue
        first = e["topic"] not in last
        last[e["topic"]] = signature
        if state == "planned" and first:
            what = "原定 "+time(e["start"])+" 散步"
        elif state == "rescheduled":
            what = "为避开休息，散步改到 "+time(e["start"])
        elif state == "cancelled":
            what = "当天圆环已达标，取消散步提醒"
        elif state == "silent":
            what = REASONS.get(e.get("reason"), "条件不足")+"，保持静默"
        elif state == "withdrawn":
            what = "散步安排已撤回"
        elif state == "eligible":
            what = "进入可提醒时段，尚未确认送达"
        else:
            continue
        rows.append((time(e["checked"]), what))
    if finite(activity.get("minutes")) and finite(activity.get("goal")):
        title = f'锻炼圆环 {activity["minutes"]:g} / {activity["goal"]:g} 分钟'
        source = "健康快照" if any(e["kind"] == "summary" and e["recorded"] == activity["query"]
                              for e in record["evidence"]) else "手表圆环"
        if show_source:
            rows.append((time(activity["query"]), source+" · 最近活动样本 "+time(activity["sample"])))
    else:
        title = "锻炼圆环进度未知"
        if activity.get("met") is None:
            rows.append(("", "当天是否达标仍未知"))
    if not plans:
        rows.append(("", "未见散步安排，未据此推断运动量"))
    return title, compact(rows)


def review_section(record, time):
    review = record["current"].get("review")
    if not review:
        return "等待复查", [("", "复查记录尚未到达，执行情况未知。")]
    met = {True:"圆环已达标", False:"圆环未达标", None:"圆环达标情况未知"}[review["goal_met"]]
    outcome = {True:"已按计划散步", False:"未按计划散步", None:"是否按计划散步未知"}[review["execution"]]
    meals = review["meals"]
    food = f"已核对 {len(meals)} 餐记录" if meals else "餐食摄入未知"
    return time(review["checked"])+" 已复查", [
        ("", food+" · 可核睡眠 "+value(review["sleep_minutes"])),
        ("", met+"，"+outcome),
        ("", "等待后续证据，保留未知项。")]


def report(home: Path, day: str) -> str:
    if dt.date.fromisoformat(day).isoformat() != day:
        raise ValueError("invalid date")
    record = daily.query(home, day)
    events = record["evidence"]
    synthetic = (home/"synthetic-only").exists() or any(e.get("synthetic") for e in events)
    kind = "合成回放 · 勿作个人实测" if synthetic else "本机记录 · 真实性未另核验"
    zones = {e["zone"] for e in events}
    zone = ZoneInfo(next(iter(zones)) if len(zones) == 1 else "UTC")

    def time(instant):
        if not instant:
            return "未知"
        t = timestamp(instant).astimezone(zone)
        return t.strftime("%H:%M" if t.date().isoformat() == day else "%m-%d %H:%M")

    contacts = record["contacts"]
    if contacts:
        notice = "主动联系已送达 1 次" if contacts[0]["delivery"] == "delivered" else "已预留联系机会 · 回执待核"
    else:
        notice = "主动联系 0 次" if events else "暂无当日记录"
    cards = []
    for i,(label,make) in enumerate((("吃到位",meal_section),("睡够时",sleep_section),
                                     ("练够力",exercise_section),("次日复查",review_section)),1):
        title, lines = make(record, time)
        body = "".join("<li>"+(f"<time>{escape(t)}</time>" if t else "")+escape(text)+"</li>" for t,text in lines)
        cards.append(f"<section><h2><b>0{i}</b>{label}</h2><strong>{escape(title)}</strong><ul>{body}</ul></section>")
    return f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'">
<title>三康 Hub · {day} · {kind}</title><style>{STYLE}</style></head>
<body><main><header><h1>三康 Hub · 一日回看</h1><aside class="{'demo' if synthetic else 'local'}">{kind}</aside></header>
<div class="bar"><span>{day}　{escape(zone.key)}</span><span>{notice}</span></div>
<div class="grid">{''.join(cards)}</div>
<footer><span>时间按记录或复查时刻显示，跨日标明月日。</span><span>仅限本地查看 · 含私人信息</span></footer>
</main></body></html>"""


BEIJING = ZoneInfo("Asia/Shanghai")
STAGES = {1:"asleep", 2:"awake", 3:"core", 4:"deep", 5:"rem"}
LEGEND = {"awake":"清醒", "rem":"快速眼动", "core":"核心", "deep":"深睡", "asleep":"未分期"}


def duration(minutes):
    if not finite(minutes) or minutes < 0:
        return "未知"
    if 0 < minutes < .5:
        return "不足 1 分钟"
    h, m = divmod(int(minutes+.5), 60)
    if not h:
        return f"{m} 分钟"
    return f"{h} 小时 {m} 分钟" if m else f"{h} 小时"


def _day_sources(home, day, record):
    """Read one archive row and one bounded day of samples. Do not run the worker."""
    selected = dt.date.fromisoformat(day)
    packet = home/"snapshot.json"
    row, generated, source = {}, None, ""
    zones = {e["zone"] for e in record["evidence"]}
    zone = ZoneInfo(next(iter(zones))) if len(zones) == 1 else BEIJING
    if packet.exists() or packet.is_symlink():
        check_private_db(packet)
        snapshot = validate(json.loads(packet.read_bytes()))
        candidate = next((r for r in snapshot["days"] if r["date"] == day), None)
        # A restored or retransmitted older packet must not supersede accepted daily results.
        latest = max((timestamp(e["recorded"]) for e in record["evidence"] if e["source"]=="snapshot"),
                     default=None)
        if candidate and (not latest or timestamp(snapshot["generatedAt"]) >= latest):
            check_ring(candidate)
            row, generated, source = candidate, snapshot["generatedAt"], "手机快照"
            zone = ZoneInfo(snapshot["timeZone"])
    archive = home/"history.sqlite3"
    if not archive.exists() and not archive.is_symlink():
        return row, zone, source, generated, None
    check_private_db(archive)
    with closing(sqlite3.connect(archive.resolve().as_uri()+"?mode=ro",uri=True,timeout=3)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "days" in tables and (not row or row.get("partial")):
            saved = db.execute("SELECT zone,payload FROM days WHERE day=?", (day,)).fetchone()
            if saved:
                row = json.loads(saved["payload"])
                if row["date"] != day:
                    raise ValueError("archive day mismatch")
                check_ring(row)
                zone, generated, source = ZoneInfo(saved["zone"]), None, "历史日汇总"
        if "samples" not in tables or selected in (dt.date.min, dt.date.max):
            return row, zone, source, generated, None
        # On an unmigrated large archive, show the indexed daily summary only.
        indexed = any(r["name"]=="samples_kind_removed_begin" for r in db.execute("PRAGMA index_list(samples)"))
        if not indexed and db.execute("PRAGMA page_count").fetchone()[0] > 2048:
            return row, zone, source, generated, None
        manual = "origins" in tables and any(r[1]=="origin" for r in db.execute("PRAGMA table_info(samples)"))
        sql = ("SELECT s.*,o.evidence FROM samples s LEFT JOIN origins o ON s.origin=o.id" if manual
               else "SELECT s.*,NULL AS evidence FROM samples s")
        sql += " WHERE s.kind=? AND s.removed=0 AND s.begin>=? AND s.begin<? ORDER BY s.begin LIMIT 2049"
        midnight = dt.datetime.combine(selected,dt.time(),zone)
        inputs = []
        for kind, first, last in (("sleep",midnight-dt.timedelta(hours=6),midnight+dt.timedelta(hours=12)),
                                  ("dietary_water",midnight,midnight+dt.timedelta(days=1))):
            rows = db.execute(sql,(kind,first.timestamp(),last.timestamp())).fetchall()
            if len(rows)>2048:
                return row, zone, source, generated, None
            for item in rows:
                start, end = (dt.datetime.fromtimestamp(item[k],daily.UTC) for k in ("begin","finish"))
                key = "@history/"+kind+"/"+item["uid"]
                data = dict(start=start.isoformat(),end=end.isoformat(),device=item["device"])
                if kind == "sleep":
                    if (item["device"] != "AppleWatch" or item["amount"] not in STAGES
                            or item["unit"]!="category" or end<=start):
                        continue
                    data["stage"] = STAGES[item["amount"]]
                else:
                    if item["unit"]!="ml" or item["amount"]<=0:
                        continue
                    meta = json.loads(item["evidence"]) if item["evidence"] else {}
                    data.update(manual=meta.get("manual"),value=item["amount"],cross_day=end>last)
                inputs.append(dict(id=key,version=1,day=day,zone=zone.key,source="history",data=data,
                                   kind="stage" if kind=="sleep" else "water_record"))
    return row, zone, source, generated, inputs


def _stage_chart(stages, time):
    """Draw actual time intervals. Overlap disagreements and unknown stretches stay blank."""
    spans = []
    for e in stages:
        start, end, _ = daily.night_interval(e)
        phase = e["data"]["stage"]
        if start < end and phase in LEGEND:
            spans.append((start,end,phase))
    if not spans:
        return ""
    points = sorted({v for a,b,_ in spans for v in (a,b)})
    total = (points[-1]-points[0]).total_seconds()
    pieces, seen = [], set()
    for a,b in zip(points,points[1:]):
        phases = {s for x,y,s in spans if x < b and y > a}
        if phases & {"deep","core","rem"}:
            phases.discard("asleep")
        if len(phases) != 1:
            continue
        phase = phases.pop()
        seen.add(phase)
        left = 100*(a-points[0]).total_seconds()/total
        width = 100*(b-a).total_seconds()/total
        title = f'{time(a.isoformat())}–{time(b.isoformat())} {LEGEND[phase]}'
        pieces.append(f'<i class="{phase}" style="left:{left:.4f}%;width:{width:.4f}%" title="{title}"></i>')
    if not pieces:
        return ""
    legend = "".join(f'<span><i class="{k}"></i>{v}</span>' for k,v in LEGEND.items() if k in seen)
    return (f'<figure><div class="chart" role="img" aria-label="手表睡眠分期，空白处未知">{"".join(pieces)}</div>'
            f'<div class="scale">{time(points[0].isoformat())}<span>{time(points[-1].isoformat())}</span></div>'
            f'<figcaption>{legend}<span>空白为未知或冲突</span></figcaption></figure>')


def _details(title, rows):
    body = "".join('<li>'+(f'<time>{escape(t)}</time>' if t else '')+escape(text)+'</li>' for t,text in rows)
    return f'<details><summary>{escape(title)}</summary><ul>{body}</ul></details>'


def _day_nav(day, today):
    links = []
    for target, label in ((day-dt.timedelta(days=1) if day>dt.date.min else None,"上一天"),
                          (today-dt.timedelta(days=1),"昨天"),(today,"今天"),
                          (day+dt.timedelta(days=1) if day<dt.date.max else None,"下一天")):
        if target:
            current = ' aria-current="date"' if day == target and label in ("昨天","今天") else ''
            links.append(f'<a href="/day?date={target.isoformat()}"{current}>{label}</a>')
        else:
            links.append(f"<span>{label}</span>")
    return '<nav aria-label="日期">'+"".join(links)+"</nav>"


def _diet_title(active, water, energy, caffeine):
    """Describe available records, not nutritional adequacy or the number of meals eaten."""
    meals = set()
    seen = drinks = False
    for event in active:
        kind, data = event["kind"], event["data"]
        if kind == "observation":
            seen = True
        elif kind == "measurement":
            if "actual_g" in data:
                meals.add(data["meal"])
            drinks |= "actual_ml" in data
        elif kind == "statement" and data.get("intent", "ate") == "ate":
            if "rice" in data or data.get("vegetables") is True:
                meals.add(data["meal"])
            drinks |= "tea" in data
    if meals:
        return f"已记 {len(meals)} 餐"
    if energy is not None:
        return "有能量记录"
    if seen or water["comparison"] == "different":
        return "待核实"
    if drinks or caffeine is not None:
        return "有摄入记录"
    if water["summary_ml"] is not None or any(water[k] for k in ("records","verified","estimates","statements")):
        return "仅记饮水"
    return "未知"


def _owner_review(home, day):
    """Only read the selected local day. Never run inference or render a transcript."""
    import checkins
    try:
        notes = checkins.current(home, day)
        note_status = f"已收 {len(notes)} 条" if notes else "未见本人自述"
    except (OSError, ValueError, sqlite3.Error):
        notes, note_status = [], "自述暂不可读"
    try:
        from insights import read
        report = read(home, day)
        state = "待分析" if notes else "暂无分析结果"
    except ImportError:
        report, state = {}, "分析未启用"
    except Exception:
        report, state = {}, "分析暂不可用"
    if not isinstance(report, dict):
        report = {}
    mode = report.get("mode")
    if isinstance(mode, str):
        state = {"local": "本地分析", "model": "模型解读", "pending": "本地分析 · 等待模型",
                 "error": "本地分析 · 模型不可用"}.get(mode, state)
    updated = ""
    try:
        at = timestamp(report.get("updatedAt")).astimezone(BEIJING)
        updated = at.strftime("最近分析 %Y-%m-%d %H:%M（北京时间）")
    except (ValueError, OverflowError):
        pass

    def safe(text):
        if (not isinstance(text, str) or not text.strip() or len(text) > 500
                or any(n["text"].strip() in text for n in notes)):
            return ""
        try:
            text.encode("utf-8")
        except UnicodeError:
            return ""
        return text

    def entries(key):
        value = report.get(key)
        return value if isinstance(value, list) else []

    import voice_store
    try:
        originals = voice_store.statuses(home, day) if notes else {}
    except (OSError, ValueError, sqlite3.Error):
        originals = {}
    stamps = []
    for note in notes:
        local = timestamp(note["recordedAt"]).astimezone(ZoneInfo(note["timeZone"]))
        source = "口述" if note["source"] == "voice" else "文字"
        edit = f" · 第 {note['revision']} 版" if note["revision"] > 1 else ""
        line = f"{source}{edit} · {note['timeZone']}"
        versions = originals.get(note["id"], [])
        if note["source"] == "voice" and not versions:
            line += " · 原声状态待核"
        for version, present in versions:
            detail = {True: "已存 Hub", False: "未收", None: "状态待核"}[present]
            line += f" · 第 {version} 版原声{detail}"
        stamps.append((local.strftime("%H:%M"), line))
    kinds = {"diet": "饮食", "state": "状态", "activity": "活动", "sleep": "睡眠", "other": "其他"}
    facts, diet = [], False
    if notes:
        for fact in entries("facts"):
            if not isinstance(fact, dict) or not isinstance(fact.get("kind"), str):
                continue
            kind, summary = fact["kind"], safe(fact.get("summary"))
            if kind in kinds and summary:
                diet |= kind == "diet"
                facts.append(f'<li><b>{kinds[kind]}</b>{escape(summary)}</li>')
    facts_html = '<ul>' + "".join(facts) + '</ul>' if facts else ""
    if notes and not facts:
        facts_html = '<p>暂无可提取的自述要点。</p>'
    when = _details("记录时间、方式与原声（记录地时间）", stamps) if stamps else ""
    trends = [("", safe(t)) for t in entries("trends")]
    trends = [(t, text) for t, text in trends if text]
    from operations import plain_review
    plain = plain_review(report, notes)
    heading = plain.get("headline")
    explanation = plain.get("explanation")
    observation = plain.get("nextObservation")
    if not (heading or explanation or observation):
        explanation = safe(report.get("interpretation")) if mode == "model" else ""
        if not explanation:
            explanation = ("这条记录还在整理中。" if notes and not report else
                           "可展开查看各项记录。" if trends else "这一天还没有可比较的记录。")
    lead = f'<h3>{escape(heading)}</h3>' if heading else ""
    evidence = f'<p class="basis">{escape(explanation)}</p>' if explanation else ""
    focus = f'<p class="focus">{escape(observation)}</p>' if observation else ""
    details = []
    if plain.get("methodNote"):
        details.append(("", plain["methodNote"]))
    if trends:
        terms = "有效天数是有完整、可比较记录的天数。"
        if "中位数" not in plain.get("methodNote", ""):
            terms += "把这些天的数值从小到大排列，中位数取中间的数，有两个中间数时取它们的平均值。"
        details.append(("", terms))
    details.extend(trends)
    details.append(("", " · ".join(part for part in (state, updated) if part)))
    data = _details("查看依据和计算方法", details)
    analysis = f"""<div class="journal">
<section class="trends"><h2>个人趋势与解读</h2>{lead}{evidence}{focus}{data}</section>
<section class="notes"><h2>本人自述</h2><h3>{note_status}</h3>
<p>自述要点不计入设备实测量。</p>{facts_html}{when}</section></div>"""
    return len(notes), diet, analysis


def web_report(home: Path, day: str) -> str:
    """Read-only view. Caller authenticates the owner and disables caching."""
    selected = dt.date.fromisoformat(day)
    if selected.isoformat() != day or home.is_symlink():
        raise ValueError("invalid day or home")
    today = dt.datetime.now(BEIJING).date()
    record = daily.query(home, day) if (home/"daily.sqlite3").exists() else dict(
        evidence=[],timeline=[],current={},contacts=[])
    events, current = record["evidence"], record["current"]
    row, zone, source, generated, history = _day_sources(home, day, record)
    synthetic = (home/"synthetic-only").exists() or any(e.get("synthetic") for e in events)
    active = [e for e in {e["id"]:e for e in events}.values() if not e.get("void")]
    if history is not None:
        active = [e for e in active if e["source"]!="history" or e["kind"] not in ("stage","water_record")] + history
    stages = [e for e in active if e["kind"]=="stage"]
    count, diet_note, journal = _owner_review(home, day)
    notes_only = count and not (active or row)
    has_data = bool(active or row or count)
    partial = row.get("partial", selected >= today)
    status = "暂无当日记录" if not has_data else ("部分日 · 尚未结束" if selected == today and partial
             else "部分日 · 截至快照" if partial else "已结束 · 按可见记录回看")

    def time(raw):
        if not raw:
            return "未知"
        at = timestamp(raw).astimezone(zone)
        return at.strftime("%H:%M" if at.date()==selected else "%m-%d %H:%M")

    def metric(name, unit):
        reading = row.get("metrics",{}).get(name,{})
        v = reading.get("value")
        return v if reading.get("state")=="observed" and reading.get("unit")==unit and finite(v) and v>=0 else None

    food_title, food_rows = meal_section(record,time,include_water=False)
    info = daily.water(active)
    if row and "dietary_water" in row["metrics"]:
        info.update(summary_ml=metric("dietary_water","ml"),summary_at=generated,partial=partial)
        info["basis"]["summary"] = 1
        a,b = info["summary_ml"],info["history_ml"]
        info["comparison"] = ("unknown" if a is None or b is None else "match" if abs(a-b)<1e-6 else "different")
    energy, caffeine = metric("dietary_energy", "kcal"), metric("dietary_caffeine", "mg")
    diet_title = _diet_title(active, info, energy, caffeine)
    if diet_note:
        if diet_title in ("未知", "仅记饮水"):
            diet_title = "有饮食自述"
        if food_title == "本人餐食摄入未知":
            food_title = "有饮食自述"
            food_rows = [("", "详见本人自述。实际餐食摄入量待核。")]
    for label, amount, unit in (("膳食能量", energy, "千卡"), ("咖啡因", caffeine, "毫克")):
        if amount is not None:
            food_rows.append(("", "健康库" + ("截至快照" if partial else "当日汇总") +
                              " · " + label + " " + value(amount, unit)))
    water_rows_view = water_rows({"current":{"water":info}}, time, full=True)
    amount = info["summary_ml"] if info["summary_ml"] is not None else info["history_ml"]
    water_title = value(amount,"毫升")
    water_note = {"different":"汇总与明细不一致，分列待核","match":"汇总与明细一致，只计一次"}.get(
        info["comparison"],"健康库汇总" if info["summary_ml"] is not None else "可见明细小计" if amount is not None
        else "饮水量未知")
    if info["comparison"] == "different":
        water_title = "待核对"

    summary = metric("sleep_night_window","min")
    night = daily.sleep(stages)[0] if stages else {}
    if summary is None and not row:
        summary = current.get("sleep",{}).get("summary_minutes")
    observed = night.get("observed_minutes")
    sleep_title = duration(summary if summary is not None else observed)
    sleep_note = "夜间汇总" if summary is not None else "手表可核睡眠" if observed else "睡眠时长未知"
    stage_chart = _stage_chart(stages,time)
    sleep_rows = [("", "夜间汇总 "+duration(summary)+" · 手表分期可核 "+duration(observed))]
    for e in active:
        if e["kind"]=="sleep_note":
            n = e["data"].get("awakenings_reported")
            sleep_rows.append((time(e["recorded"]), "自述醒来 "+value(n,"次") if finite(n) else "本人睡眠自述"))
    for a,b in night.get("gaps",[])[:5]:
        sleep_rows.append(("", f"{time(a)} 至 {time(b)} 分期未知"))
    sleep_rows.append(("","从前一日 18:00 至当日 12:00，午睡分列。汇总与分期不相加。"))

    activity = current.get("activity", {})
    ring = row.get("ring", {}) if row else activity
    minutes, goal = ring.get("minutes"),ring.get("goal")
    met = minutes>=goal if finite(minutes) and finite(goal) and goal>0 else None
    if not row.get("ring") and activity.get("reason")=="conflict":
        met = None
    exercise_title = duration(minutes if minutes is not None else metric("exercise_minutes","min"))
    goal_title = "圆环目标 "+duration(goal)
    steps = metric("steps","steps")
    _, plan_rows = exercise_section(record,time,show_source=False)
    if row.get("ring") and not any(e["kind"]=="plan" for e in active):
        plan_rows = [("", "未见散步安排，是否执行未知")]
    if finite(steps):
        plan_rows.append(("", f"当日步数 {steps:,.0f} 步"))
    if activity.get("sample"):
        plan_rows.append((time(activity["sample"]),"最近活动样本"))
    plan_rows.append(("", "当天达标不能证明采纳了散步安排。"))
    cancelled = any(r.get("state")=="cancelled" for r in current.values())
    headline = ("暂无当日记录" if not has_data else "圆环已达标，散步提醒已取消" if met and cancelled else
                "圆环已达标，无需再催练" if met else "饮水记录有差异，暂不合计" if info["comparison"]=="different" else
                "这一天仍有记录待核对" if met is None else "锻炼进度低于当日目标")
    if notes_only:
        status, headline, source = "仅有本人自述", f"已收到 {count} 条自述", "本人自述"
    bar = ""
    if met is not None:
        pct = min(100, 100*minutes/goal)
        bar = f'<div class="progress"><i style="width:{pct:.3f}%"></i></div>'

    contacts = record["contacts"]
    notice = ("主动联系已送达 1 次" if contacts and contacts[0]["delivery"]=="delivered" else
              "联系回执待核" if contacts else "主动联系 0 次" if events else "联系状态未知")
    review = current.get("review")
    check_rows = []
    if review:
        check_rows.append((time(review["checked"]), "已复查 · "+{True:"已按计划散步",False:"未按计划散步",
                            None:"是否按计划散步未知"}[review["execution"]]))
    else:
        check_rows.append(("", "未见复查记录，执行情况未知"))
    if generated:
        check_rows.append((time(generated),"手机生成快照，生成时间不代表最新测量时间"))
    if events:
        received = max((e["received"] for e in events),key=timestamp)
        check_rows.append((time(received),"本机最近一次接收或修订当日证据"))
    check_rows.append(("",notice+" · "+(source or ("本机事件" if events else "来源未知"))))
    mark = '<small class="demo">合成回放 · 勿作个人实测</small>' if synthetic else ""
    chart_note = "手表分期" if stage_chart else "手表分期未知"
    settings = ('<a href="/settings/model" aria-label="模型设置" title="模型设置">⚙︎</a>'
                if Path(__file__).with_name("model_settings.py").is_file() else "")
    return f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="referrer" content="no-referrer"><meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'">
<title>三康 Hub · {day} 一日回看</title><style>{WEB_STYLE}</style></head>
<body><main><header><b><i></i> 三康 Hub</b><div class="tools">{mark}{settings}</div></header>
<div class="date"><h1>{day} <span>周{'一二三四五六日'[selected.weekday()]}</span></h1><span>一日回看</span></div>
{_day_nav(selected,today)}
<div class="hero"><small>{status}</small><h2>{headline}</h2>
<div class="metrics"><div>睡眠<strong>{sleep_title}</strong></div><div>饮食<strong>{diet_title}</strong></div>
<div>锻炼<strong>{exercise_title}</strong></div></div></div>
{journal}
<div class="panels">
<section class="rest"><h2>睡够时</h2><h3>{sleep_title}</h3><p>{sleep_note} · {chart_note}</p>{stage_chart}
{_details("睡眠来源与缺口", sleep_rows)}</section>
<section class="walk"><h2>练够力</h2><h3>{exercise_title}</h3><p>{goal_title}</p>{bar}
{_details("运动来源与安排",plan_rows)}</section>
<section class="food"><h2>吃到位</h2><h3>{escape(food_title)}</h3>
{_details("餐食观察与修订",food_rows)}<hr><h2>饮水</h2><h3>{water_title}</h3><p>{water_note} · 与餐食分列</p>
{_details("饮水明细与来源",water_rows_view)}</section></div>
<section class="review">{_details("复查与接收",check_rows)}</section>
<footer>按 {escape(zone.key)} 显示 · 跨日标明月日 · 未知不计作零</footer></main></body></html>"""

WEB_STYLE = """
:root{--ink:#153f3d;--quiet:#536763;--stroke:#dce4df;--sea:#0f685b;--paper:#f5f6f1}
*{box-sizing:border-box;min-width:0}body{margin:0;background:var(--paper);color:var(--ink);
font:16px/1.55 -apple-system,BlinkMacSystemFont,"PingFang SC","Microsoft YaHei",sans-serif;
font-variant-numeric:tabular-nums;overflow-wrap:anywhere}main{width:min(100%,1000px);margin:auto;padding:24px}
header,.date,.scale,.tools{display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap}
header b{display:flex;gap:12px;align-items:center;letter-spacing:.12em;font-size:17px}
header i{height:17px;width:17px;border-radius:50% 50% 50% 2px;background:var(--sea);
box-shadow:5px -3px 0 #8bc9ac;transform:rotate(-25deg)}
.tools a{color:var(--sea);font-size:25px;width:44px;line-height:44px;border:1px solid var(--stroke)}
header small{border-radius:5px;padding:4px 9px;font-size:12px}.demo{background:#ffdf98;color:#753706}
.date{margin:22px 0 12px}.date span,footer,p{color:var(--quiet);font-size:14px}
h1,h2,h3,p,figure,ul{margin:0}h1{font-size:clamp(22px,5vw,32px);line-height:1.25;letter-spacing:-.02em}
nav{display:grid;grid-template-columns:repeat(4,1fr);padding:3px;border-radius:14px;background:#e5eae5;gap:4px}
a,nav span{display:block;text-align:center;line-height:44px;border-radius:11px;text-decoration:none;font-size:14px;
font-weight:600;color:var(--ink)}a:hover,a:focus-visible,a[aria-current]{background:white;color:var(--sea)}
.hero{margin:18px 0;padding:24px 26px 18px;background:linear-gradient(115deg,#0e4745,#155e55);color:white;
border-radius:22px}.hero small{font-size:13px;color:#c5f0df}.hero h2{font-size:clamp(22px,4vw,30px);
letter-spacing:.01em;line-height:1.35;margin:6px 0 20px}.metrics{display:grid;grid-template-columns:1.15fr 1fr 1fr;gap:10px;margin-bottom:2px}
.metrics div{font-size:13px;color:#c6e7db}.metrics strong{display:block;font-size:clamp(16px,3vw,24px);
margin-top:4px;line-height:1.25;color:white}.panels{display:grid;grid-template-columns:1.25fr 1fr;gap:14px;
align-items:start}.food{grid-column:2;grid-row:1/span 2}.rest,.walk{grid-column:1}
section{background:white;border-radius:18px;border:1px solid var(--stroke);padding:20px 22px 6px}
section h2{font-size:15px;display:flex;align-items:center;gap:8px}section h2:before{content:"";width:10px;
height:10px;border-radius:50%;background:var(--dot)}.rest{--dot:#6a6cc7}.walk{--dot:#288065}
.food{--dot:#eab15a}.food h2:nth-of-type(2){--dot:#3296bb}section h3{margin:8px 0 2px;font-size:22px;line-height:1.35}
.food h3{font-size:20px}hr{border:0;border-top:1px solid var(--stroke);margin:6px 0 18px}
details{margin-top:14px;border-top:1px solid var(--stroke)}summary{cursor:pointer;color:var(--sea);font-size:14px;
font-weight:600;line-height:46px}li{list-style:none;border-top:1px dotted var(--stroke);padding:9px 0;
font-size:14px}ul{padding:0 0 12px}time{margin-right:.7em;font-size:13px;color:var(--quiet);white-space:nowrap}
.journal{display:grid;grid-template-columns:1.25fr 1fr;gap:14px;margin-bottom:14px}
.journal section{padding-bottom:14px}.notes{--dot:#b4754e}.trends{--dot:#337e83}
.journal h3{font-size:19px}.trends .basis{font-size:15px;margin-top:9px;line-height:1.7}.journal ul{padding:0}.journal>section>ul{margin-top:12px}
.notes b{display:inline-block;font-size:12px;padding:2px 8px;margin-right:8px;color:#754321;
background:#f8ecdd;border-radius:6px}.focus{background:#e9f4ee;color:var(--ink);
margin-top:14px;padding:12px 14px;border-radius:12px}.journal details{margin-top:10px}
.review{margin-top:14px;padding:4px 20px;background:#e6f0ea}.review details{margin:0;border:0}.review summary{font-size:16px}
.progress{background:#e5eee8;border-radius:10px;height:9px;margin-top:16px}.progress i{display:block;
background:#238368;border-radius:10px;height:100%}figure{margin:18px 0 6px}
.chart{position:relative;height:84px;background:repeating-linear-gradient(#f4f6fb 0 20px,white 20px 21px)}
.chart i{position:absolute;height:18px;border-radius:4px}.deep{background:#494b9a;top:65px}
.core{background:#578ce0;top:44px}.rem{background:#54b7bf;top:23px}.awake{background:#dd8752;top:2px}
.asleep{background:#8b90ae;top:44px}.scale,figcaption{font-size:12px;color:var(--quiet);margin-top:6px}
figcaption{display:flex;gap:6px 13px;flex-wrap:wrap}figcaption i{display:inline-block;width:8px;height:8px;
border-radius:50%;margin-right:4px}footer{text-align:center;padding:20px 0;font-size:12px}
@media(max-width:720px){main{padding:18px 14px}.panels,.journal{display:flex;flex-direction:column;gap:12px}
section{padding:16px 17px 4px;width:100%}.hero{padding:18px 17px 14px;margin:14px 0}.hero h2{margin-bottom:16px}
.metrics{gap:6px}.metrics strong{font-size:clamp(14px,4vw,19px)}.date{margin-top:18px}.date span{font-size:13px}}
@media(max-width:360px){main{padding:14px 10px}.hero{padding:14px 12px}.metrics strong{font-size:13px}}
"""

def main():
    parser = argparse.ArgumentParser(description="只读生成本地三康日报")
    parser.add_argument("--home", required=True, type=Path)
    parser.add_argument("--day", required=True)
    args = parser.parse_args()
    try:
        html = report(args.home, args.day)
    except (ValueError, OSError, TypeError, KeyError, OverflowError, sqlite3.Error, AttributeError):
        parser.exit(2, "无法生成日报，请核对日期和本地只读资料库。\n")
    sys.stdout.buffer.write(html.encode("utf-8"))


if __name__ == "__main__":
    main()

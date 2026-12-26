"""Local review of voluntary, attributed observations. No physical training or HealthKit writes."""
from datetime import date, timedelta
from html import escape
import json

BARS={"horizontal":"单杠","parallel":"双杠"}
FEEL={"comfortable":"轻松","hard":"较费力","pain":"不适","unknown":"未说明"}
RECOVERY={"normal":"如常","discomfort":"不适","unknown":"未说明"}


def observations(events,as_of):
    """Owner-reported events only. Never count a plan, Watch workout, or recalled PB as a set."""
    unique={}
    for e in events:
        if e.get("evidence")!="confirmed_by_owner" or e.get("bar") not in BARS:
            raise ValueError("Unattributed movement")
        if not all(type(e.get(k)) is str and e[k].strip() for k in ("id","day","movement")):
            raise ValueError("Missing identity or movement")
        if date.fromisoformat(e["day"])>as_of: continue
        if e.get("feel") not in FEEL or e.get("recovery") not in RECOVERY:
            raise ValueError("Unknown observation state")
        for k in ("assistance","form"):
            if k in e and (type(e[k]) is not str or not e[k].strip()): raise ValueError("Invalid context")
        if ("value" in e or "unit" in e) and (type(e.get("value")) is not int or e["value"]<0
                or e.get("unit") not in ("次","秒")):
            raise ValueError("Invalid observation")
        if unique.setdefault(e["id"],e)!=e: raise ValueError("Conflicting versions")
    return sorted(unique.values(),key=lambda x:x["day"])


def review(data,day):
    if data.get("goal",{}).get("evidence")!="confirmed_by_owner": return ""
    today=date.fromisoformat(day)
    events=observations(data.get("sessions",[]),today)
    recent=[e for e in events if today-timedelta(days=14)<=date.fromisoformat(e["day"])<today]
    current=data.get("current",{})
    intro=escape(current["text"]) if current.get("evidence")=="confirmed_by_owner" else "当前能力待了解"
    lines=[]
    for key,label in BARS.items():
        series=[e for e in recent if e["bar"]==key]
        line=f"{label} · "
        if not series:
            lines.append(line+"近两周暂无具体动作记录")
            continue
        x=series[-1]
        line+=escape(x["day"]+" "+x["movement"])+" · "+escape(x.get("assistance","辅助情况未知"))
        if "value" in x: line+=f' · {x["value"]} {x["unit"]}'
        line+=" · "+FEEL[x["feel"]]+" · 练后恢复"+RECOVERY[x["recovery"]]
        keys=("movement","assistance","form","unit")
        comparable=[p for p in series if all(x.get(k) and p.get(k)==x[k] for k in keys)
                    and p["feel"]=="comfortable" and p["recovery"]=="normal"]
        if comparable and comparable[-1]==x and comparable[0]["day"]!=x["day"]:
            line+=f'。同动作、辅助和动作标准下，轻松完成 {comparable[0]["value"]} → {x["value"]} {x["unit"]}'
        else: line+="。尚缺可比记录"
        lines.append(line)
    blocked=data.get("hold") is True or any(e["feel"]=="pain" or e["recovery"]=="discomfort" for e in events)
    if blocked: message="先暂停相关动作，核实不适或运动限制。疼痛持续请咨询专业人员。"
    elif not recent: message="下次自然练习时，留意哪个熟悉动作做得轻松、用了什么辅助，以及次日感受。无需测极限。"
    else: message="每一至两周对照动作和练后恢复。条件不同分开看，不自动加量。"
    memories=[escape(m["period"]+" · "+m["movement"])+f' {m["repetitions"]} 次'
              for m in data.get("history",[]) if m.get("evidence")=="owner_recollection"
              and type(m.get("repetitions")) is int]
    past=("<p><small>本人回忆 · "+" ｜ ".join(memories)+"。仅作背景。</small></p>" if memories else "")
    return ("<details open><summary>走够里 · "+escape(data["goal"]["text"])+"</summary>"
            "<p>本人自述 · "+intro+"</p>"+"<br>".join(lines)+
            "<p>"+message+"</p><small>按已结束的 14 天复盘，单列力量表现。圆环分钟不能换算动作次数。</small>"+past+"</details>")


def strength_view(home,day):
    path=home/"history-notes.json"
    if path.is_symlink() or not path.is_file() or path.stat().st_mode & 0o077: return ""
    try: return review(json.loads(path.read_bytes()),day)
    except (OSError,ValueError,TypeError,KeyError,AttributeError):
        return "<p>力量记录待核对，暂不提供行动建议。</p>"

"""Private, local, descriptive trip comparisons. No coordinates or device IDs in the report."""
from collections import defaultdict
from contextlib import closing
import os
import sqlite3
from datetime import date, datetime, time, timedelta, timezone
from hashlib import sha256
from html import escape
import json
from statistics import median
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from contract import timestamp

DAY=timedelta(days=1)
BJT=ZoneInfo("Asia/Shanghai")

def parse_stays(items):
    if not isinstance(items,list): raise ValueError("Expected a stay list")
    intervals=[]
    for item in items:
        if item["evidence"] not in ("calendar_plan","owner_confirmed"):
            raise ValueError("Location must be independently sourced")
        if not isinstance(item["place"],str) or not item["place"].strip(): raise ValueError("Missing place")
        zone=ZoneInfo(item["zone"])
        a,b=timestamp(item["arrive"]),timestamp(item["depart"])
        start=timestamp(item.get("outbound",item["arrive"]))
        end=timestamp(item.get("returned",item["depart"]))
        if not (start<=a<b<=end): raise ValueError("Invalid interval")
        if any(start<other["end"] and end>other["start"] for other in intervals):
            raise ValueError("Conflicting places")
        intervals.append(dict(place=item["place"],evidence=item["evidence"],zone=zone,
                              start=start,end=end,arrive=a,depart=b))
    return intervals


def watch_groups(db):
    # Do not merge unrelated watches using a shared app bundle or a matching product family.
    model=db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='watch_models'").fetchone()
    col="m.product" if model else "NULL"
    join="LEFT JOIN watch_models m ON m.kind=s.kind AND m.uid=s.uid" if model else ""
    rows=db.execute(f"""SELECT s.begin,s.amount,s.source,s.device,o.evidence,{col} FROM samples s
              LEFT JOIN origins o ON s.origin=o.id {join}
              WHERE s.kind='oxygen_saturation' AND s.removed=0 AND s.unit='%' ORDER BY s.begin""")
    groups=defaultdict(list)
    excluded=0
    manual={}
    for t,v,source,device,raw,product in rows:
        if raw not in manual: manual[raw]=json.loads(raw or '{}').get("manual")
        if (device!="AppleWatch" or not raw or not source.startswith("com.apple.health.")
                or manual[raw] is True or not 0<v<=100):
            excluded+=1
            continue
        groups[(source,product or "机型未知")].append((t,v))
    return groups,excluded


# Product families from the public identifier cross-reference in the product note.
FAMILIES = {
    **{f"Watch6,{n}":"Series 6" for n in (1,2,3,4)},
    **{f"Watch6,{n}":"Series 7" for n in (6,7,8,9)},
    **{f"Watch6,{n}":"Series 8" for n in (14,15,16,17)},
    **{f"Watch7,{n}":"Series 10" for n in (8,9,10,11)},
    **{f"Watch7,{n}":"Series 11" for n in (17,18,19,20)},
    "Watch7,5":"Ultra 2", "Watch7,12":"Ultra 3",
}


def label(key):
    # Display-only alias. Matching uses the complete source plus the exact product class.
    code=sha256(key[0].encode()).hexdigest()[:8].upper()
    product=key[1]
    name=FAMILIES.get(product)
    return (name+" · " if name else "")+product+" · 表源 "+code


def summary(days):
    return dict(days=len(days),n=sum(map(len,days.values())),
                median=median(median(values) for values in days.values()) if days else None)


def comparisons(groups,stays,index):
    at=stays[index]
    z=at["zone"]
    a,b=at["arrive"],at["depart"]
    first=at["start"].astimezone(z).date()
    last=(at["end"]-timedelta(microseconds=1)).astimezone(z).date()
    # Exclude every known travel day, including transit, from both seven-day reference periods.
    def travel_day(d):
        return any(t["start"].astimezone(z).date()<=d<=(t["end"]-timedelta(microseconds=1)).astimezone(z).date() for t in stays)
    reference={d:k for i in range(1,8) for d,k in ((first-i*DAY,'before'),(last+i*DAY,'after')) if not travel_day(d)}
    results=[]
    for key,points in groups.items():
        slots=defaultdict(lambda:defaultdict(lambda:defaultdict(list)))
        for seconds,value in points:
            t=datetime.fromtimestamp(seconds,z)
            d=t.date()
            period='during' if a<=t<b else reference.get(d)
            if period: slots[t.hour//6*6][period][d].append(value)
        for hour,times in sorted(slots.items()):
            if not times["during"]: continue
            # Compare only full clock spans. A short interval is still visible as a sample count.
            full={}
            for d,values in times["during"].items():
                start=datetime.combine(d,time(hour),tzinfo=z)
                end=start+timedelta(hours=6)
                if a<=start and end<=b: full[d]=values
            stats={p:summary(times[p]) for p in ('before','during','after')}
            aligned=summary(full)
            ok=(at["evidence"]=="owner_confirmed" and aligned["n"]>=3
                and min(stats["before"]["days"],stats["after"]["days"])>=3)
            results.append(dict(source=label(key),hour=hour,comparable=ok,aligned=aligned,**stats))
    return results


def reading(group):
    if not group["n"]: return "—"
    return f'{group["median"]:g}%<br><small>{group["days"]} 天 · {group["n"]} 次</small>'


def point_coverage(db, first, last):
    # Use only actual point rows. Breaks include the leading and trailing days of the full index.
    days={datetime.fromisoformat(t).astimezone(BJT).date() for (t,) in
          db.execute("SELECT start FROM candidates WHERE kind='point'")}
    cursor=first
    longest=0
    for day in sorted(days)+[last+DAY]:
        length=(day-cursor).days
        if length>longest:
            longest=length
            gap_start,gap_end=cursor,day-DAY
        cursor=day+DAY
    gap=(f"最长连续 {longest:,} 天无轨迹点（{gap_start} 至 {gap_end}）"
         if longest else "每天都有轨迹点")
    return f"北京时间 {first} 至 {last}，有轨迹点 {len(days):,} 天。{gap}。"


def timeline_counts(counts, indexed):
    activity=f"候选行程 {counts.get('activity_candidate',0):,} 段" if indexed else "候选行程未建索引"
    return (f"轨迹点 {counts.get('point',0):,} 个，候选停留 {counts.get('visit_candidate',0):,} 段，"
            f"{activity}，去重合计 {sum(counts.values()):,} 项")


def timeline_context(home, stays, recollections, *, strict=False):
    """Check temporal overlap only. Raw coordinates do not enter the health report."""
    notes=[]
    for item in recollections if isinstance(recollections,list) else []:
        if (isinstance(item,dict) and item.get("evidence")=="owner_recollection"
                and isinstance(item.get("place"),str) and isinstance(item.get("period"),str)):
            notes.append(escape(" ".join(str(item[k]) for k in ("period","place","frequency") if k in item)))
    cues="<p>本人回忆 · 待逐次核对 · "+" ｜ ".join(notes)+"</p>" if notes else ""
    path=home/"locations.sqlite3"
    if not path.exists():
        return cues+"<p>本机尚未导入 Google 地图时间轴。回忆和日历不自动计为到访。</p>"
    try:
        info=path.lstat()
        if (path.is_symlink() or not path.is_file() or info.st_nlink!=1 or
                info.st_uid!=os.getuid() or info.st_mode&0o077):
            raise ValueError("Unsafe location store")
        with closing(sqlite3.connect(path.as_uri()+"?mode=ro",uri=True,timeout=1)) as db:
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("BEGIN")
            files=db.execute("SELECT count(*) FROM exports").fetchone()[0]
            indexed=db.execute("""SELECT 1 FROM sqlite_master
                WHERE type='table' AND name='activity_candidates'""").fetchone() is not None
            source="SELECT kind,start,end FROM candidates WHERE kind IN ('point','visit_candidate')"
            if indexed:
                source+=" UNION ALL SELECT 'activity_candidate',start,end FROM activity_candidates"
            totals=db.execute(f"SELECT kind,count(*),min(start),max(end) FROM ({source}) GROUP BY kind").fetchall()
            if not totals: return cues+"<p>时间轴中未见可核对的记录。不能据此判断未到访。</p>"
            counts={kind:n for kind,n,_,_ in totals}
            first=min(datetime.fromisoformat(row[2]).astimezone(BJT).date() for row in totals)
            last=max(datetime.fromisoformat(row[3]).astimezone(BJT).date() for row in totals)
            overview=timeline_counts(counts,indexed)
            coverage=point_coverage(db,first,last)
            rows=[]
            for item in stays:
                if item["evidence"]!="owner_confirmed": continue
                a,b=(item[k].astimezone(timezone.utc).isoformat() for k in ("arrive","depart"))
                counts=dict(db.execute(f"""SELECT kind,count(*) FROM ({source})
                      WHERE start < ? AND ((kind='point' AND start>=?)
                          OR (kind!='point' AND end>?)) GROUP BY kind""",(b,a,a)))
                date_label=item["arrive"].astimezone(item["zone"]).date()
                rows.append(f"<li>{date_label} · {escape(item['place'])} · 本人确认窗口内，"
                            f"{timeline_counts(counts,indexed)}</li>")
            windows="<ul>"+"".join(rows)+"</ul>" if rows else ""
            return (cues+f"<p>Google 地图时间轴 · {files} 份原件 · {overview}。</p><p>{coverage}</p>"
                    +windows+"<p>这里只核对时间重叠，尚未核实地点。没有线索时不能据此判断未到访。"
                    "行程端点不计为轨迹点，候选行程不代表锻炼或确认到访。</p>")
    except (OSError,sqlite3.Error,ValueError,TypeError,OverflowError):
        if strict: raise
        return cues+"<p>时间轴未能核验，地点对照仍按本人确认的记录计算。</p>"


def chart(row):
    if not row["comparable"]: return ""
    cells=[]
    for k,period in (("before","行前"),("aligned","停留"),("after","行后")):
        v=row[k]["median"]
        color="#b85626" if k=="aligned" else "#197971"
        cells.append(f'<div class="pb-line"><span>{period}</span><div class="pb-track">'
                     f'<div style="width:{v:.2f}%;background:{color}"></div></div><strong>{v:g}%</strong></div>')
    h=row["hour"]
    return (f'<section class="pb-comparison"><strong>{h:02d}–{h+6:02d} 时</strong>'
            f'<small> · {escape(row["source"])}</small>{"".join(cells)}</section>')


def render_stay(stays,index,groups):
    at=stays[index]
    a,b=(at[k].astimezone(at["zone"]) for k in ("arrive","depart"))
    status="本人确认时段" if at["evidence"]=="owner_confirmed" else "日历计划 · 未确认到访"
    rows=comparisons(groups,stays,index)
    lines=[]
    for row in rows:
        data=row["aligned"]
        n=row["during"]["n"]
        if row["comparable"]:
            delta=data["median"]-row["before"]["median"]
            change=f"{delta:+g} 个百分点"
        else:
            change="仅计划" if at["evidence"]=="calendar_plan" else "覆盖不足"
        extra=n-data["n"]
        live=reading(data)
        if extra: live+=f"<br><small>另 {extra} 次时段不完整</small>"
        t=row["hour"]
        lines.append(f"""<tr><td>{t:02d}–{t+6:02d} 时</td><td>{escape(row["source"])}</td>
            <td>{reading(row["before"])}</td><td>{live}</td><td>{reading(row["after"])}</td><td>{change}</td></tr>""")
    before=at["start"].astimezone(at["zone"]).date()
    after=(at["end"]-timedelta(microseconds=1)).astimezone(at["zone"]).date()
    n=sum(r["during"]["n"] for r in rows)
    dates=f'{a:%Y-%m-%d %H:%M} 至 {b:%Y-%m-%d %H:%M} · {escape(str(at["zone"]))}'
    table=('<div class="scroll"><table><tr><th>时段</th><th>手表来源</th><th>行前</th><th>停留窗口</th>'
           '<th>行后</th><th>相对行前</th></tr>'+"".join(lines)+'</table></div>') if lines else "<p>未见能匹配手表来源的血氧样本。</p>"
    return f"""<h3>{escape(at['place'])} · {status}</h3><p>{dates} · 窗口内 {n} 次可归源记录</p>
    <div class="pb-charts">{"".join(chart(row) for row in rows)}</div>{table}<p>行前 {before-7*DAY:%m-%d} 至 {before-DAY:%m-%d}，行后 {after+DAY:%m-%d} 至 {after+7*DAY:%m-%d}。前后所在地点未据此推定。</p>"""


def place_view(db,home,day,*,strict=False):
    path=home/"places.json"
    stays=[]
    recollections=[]
    warning=""
    try:
        if not path.is_symlink() and path.is_file() and not path.stat().st_mode&0o077:
            info=json.loads(path.read_bytes())
            stays=parse_stays(info["stays"])
            recollections=info.get("recollections",[])
    except (ValueError,KeyError,TypeError,OverflowError,OSError,ZoneInfoNotFoundError,AttributeError):
        warning="<p>行程时间或归属待核对，已暂停地点对照。</p>"
    context=warning+timeline_context(home,stays,recollections,strict=strict)
    if db.execute("SELECT complete FROM progress WHERE kind='oxygen_saturation'").fetchone()!=(1,):
        return context+"<p>等待血氧明细同步完成后再做地点对照。</p>"
    groups,excluded=watch_groups(db)
    if not groups: return context+"<p>暂无可分手表来源比较的血氧记录。</p>"
    try:
        context="".join(render_stay(stays,i,groups) for i in sorted(
            range(len(stays)),key=lambda i:stays[i]['arrive'],reverse=True))+context
    except (ValueError,KeyError,TypeError,OverflowError,OSError,AttributeError):
        context="<p>行程时间或归属待核对，已暂停地点对照。</p>"+context
    cutoff=date.fromisoformat(day)
    table=[]
    for key,points in sorted(groups.items(),key=lambda kv:-kv[1][-1][0]):
        dates=[datetime.fromtimestamp(t,BJT).date() for t,_ in points]
        recent=[d for d in dates if cutoff-29*DAY<=d<=cutoff]
        table.append(f"""<tr><td>{escape(label(key))}</td><td>{dates[0]} 至 {dates[-1]}</td>
            <td>{len(points):,}</td><td>{len(recent)} 次 · {len(set(recent))} 天</td></tr>""")
    return f"""<details open><summary>地点与血氧 · 按手表来源对照</summary>{context}
    <p>同一表源和机型，按当地时间每 6 小时分组。每天先取中位数，再对各天取中位数。行程两端不足整个时段的样本仅列次数。
    前后各取 7 天，排除已知行程及交通日。两侧各至少 3 个有记录日、停留期间至少 3 次读数才列差值。这是展示条件，不能证明医学意义。</p>
    <p>时间段不代表睡眠状态。海拔、活动、佩戴和环境都可能有影响。手表读数仅供回顾，不能诊断高原病或确定低氧原因。</p>
    <details><summary>血氧来源 · 近 30 天和全部历史</summary>
    <div class="scroll"><table><tr><th>来源及机型代号</th><th>可见日期（北京）</th>
    <th>历史条数</th><th>截至 {cutoff} 的 30 天</th></tr>{''.join(table)}</table></div>
    <p>按系统写入来源及机型代号分组，系列名由代号查表推定，重新配对可能改变来源。不同来源不一定是不同实体表。另有 {excluded:,} 条无法单独归源、手工标记或值域异常的记录，仅保留在原库。</p>
    </details></details>"""

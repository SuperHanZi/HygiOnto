"""Render one private, self-contained summary on PilotMac. No network requests."""
import json
import hashlib
import os
import stat
from verify_pilot import BEIJING,night_sleep
from pathlib import Path
from html import escape
from statistics import median
from contract import validate, timestamp
from receiver import atomic_save
from history_store import TYPES,check_private_db
from strength import strength_view
from place_review import place_view
from source_review import source_view,ACTIVITIES

METRICS = [
    ("sleep_night_window","夜间睡眠","分钟"),("hrv_sdnn","心率变异性","ms"),
    ("resting_hr","静息心率","次/分"),("steps","步数","步"),
    ("exercise_minutes","锻炼","分钟"),("walking_distance","步行与跑步","km"),
    ("dietary_caffeine","咖啡因","mg"),("dietary_water","饮水","ml"),
    ("dietary_energy","饮食能量","kcal"),("sleep_nap_window","午后睡眠","分钟")
]
def activity_review(rows,current):
    if not current:
        return "<aside><strong>今日圆环未知，等待今天的快照。</strong></aside>"
    pieces=[]
    for length in (7,14):
        history=rows[:-1][-length:]
        rings=[row["ring"] for row in history if row.get("ring")]
        met=sum(r["minutes"]>=r["goal"] for r in rings)
        if rings:
            goals=[r["goal"] for r in rings]
            span=f'{min(goals):g}–{max(goals):g}' if len(set(goals))>1 else f'{goals[0]:g}'
            pieces.append(f"前 {length} 天 · 达标 {met} / 可核 {len(rings)} 天 · 缺 {length-len(rings)} 天 · 目标 {span} 分钟")
        else: pieces.append(f"前 {length} 天 · 暂无可见圆环目标")
    today=rows[-1]
    ring=today.get("ring")
    msg="今日圆环未知，等待设备同步"
    if ring:
        decision="目标已达，今天不再催练" if ring["minutes"]>=ring["goal"] else "当日仍在记录，按自身状态安排"
        msg=f'锻炼圆环 {ring["minutes"]:g} / {ring["goal"]:g} 分钟 · {decision}'
    hike=today.get("hikingMinutes")
    if hike is not None: msg+=f'。徒步训练 {hike:.0f} 分钟，单列不累加'
    return '<aside><strong>'+msg+'</strong><p>'+'<br>'.join(pieces)+'</p>复盘时对照两周睡眠与主观恢复，讨论目标是否合适。当天不计入已结束的周期。</aside>'

def early_weights(db,home,start):
    # Source dates are displayed in Beijing time. Never infer recording time.
    path=home/"history-notes.json"
    notes={}
    if not path.is_symlink() and path.is_file() and not path.stat().st_mode & 0o077:
        try:
            data=json.loads(path.read_bytes())
            notes={r["uid"]:escape(r["text"]) for r in data["annotations"]
                   if r["kind"]=="body_mass" and r["evidence"]=="confirmed_by_owner"}
        except (OSError,KeyError,ValueError,TypeError,AttributeError):
            pass
    weights=[]
    query="""SELECT uid,datetime(begin,'unixepoch','+8 hours'),amount FROM samples
             WHERE kind='body_mass' AND removed=0 AND unit='kg'
             AND begin < CAST(strftime('%s',?,'-8 hours') AS REAL) ORDER BY begin"""
    for uid,when,value in db.execute(query,(start,)):
        note=notes.get(uid)
        extra=" · 本人说明 · "+note if note else ""
        weights.append(f"<li>{escape(when[:16])} · {value:g} kg{extra}</li>")
    if not weights: return ""
    return ("<details><summary>更早的体重记录 · "+str(len(weights))+" 条</summary>"
            "<p>按北京时间显示健康记录的日期，不推断录入时间。单独列出，不计入下方年度趋势。</p><ul>"
            +"".join(weights)+"</ul></details>")

def matched_review(db,past,cutoff):
    # Only paired calendar dates with readings in each year. Leap days have no match.
    y=int(cutoff[:4])
    years=(str(y-1),str(y))
    by_year=[{d[5:]:row for d,row in past.items() if d[:4]==yr and d[5:]<=cutoff[5:]} for yr in years]
    matched=set(by_year[0]) & set(by_year[1])
    if not matched: return ""
    lines=[]
    for key,label in (("steps","日步数中位数"),("exercise_minutes","锻炼分钟中位数"),
                      ("sleep_night_window","夜间睡眠分钟中位数"),("ring","按当日目标达标")):
        valid=[d for d in matched if all(key in group[d] for group in by_year)]
        if not valid: continue
        cells=[]
        for group in by_year:
            values=[group[d][key] for d in valid]
            if key=="ring":
                hits=sum(v["minutes"]>=v["goal"] for v in values)
                cells.append(f'{hits} 天 · {hits/len(valid):.1%}')
            else: cells.append(f'{median(values):,.1f}')
        lines.append(f"<tr><td>{label}</td><td>{cells[0]}</td><td>{cells[1]}</td><td>{len(valid)} 天</td></tr>")
    if not lines: return ""
    workout=""
    if db.execute("SELECT complete FROM progress WHERE kind='workout'").fetchone()==(1,):
        counts={}
        for yr in years:
            rows=db.execute("""SELECT activity,count(distinct date(begin,'unixepoch','+8 hours')) FROM samples
                WHERE kind='workout' AND removed=0 AND device='AppleWatch'
                AND date(begin,'unixepoch','+8 hours') BETWEEN ? AND ?
                AND strftime('%m-%d',begin,'unixepoch','+8 hours')!='02-29' GROUP BY activity""",
                (yr+'-01-01',yr+cutoff[4:]))
            counts[yr]=dict(rows)
        items=[]
        for kind,label in ACTIVITIES.items():
            pair=[counts[yr].get(kind) for yr in years]
            if all(pair): items.append((sum(pair),f"{label} {pair[0]} → {pair[1]} 天"))
        if items:
            summary=" ｜ ".join(text for _,text in sorted(items,reverse=True)[:5])
            workout=("<p>两年都有的 Apple Watch 训练类型，按北京时间统计有记录的日期，每类每天只计一次。</p>"
                     +summary+"<p>只反映保存的训练类型。不同类型可能同日出现，标签不能证明实际强度或动作次数。</p>")
    return f"""<details><summary>去年同期对照 · 1 月 1 日至 {escape(cutoff[5:])}</summary>
    <p>每项只比较两年相同月日都有记录的日期。跳过闰日和快照末日。设备更换、覆盖和训练类型均可能影响结果。</p>
    <div class="scroll"><table><tr><th>项目</th><th>{years[0]}</th><th>{years[1]}</th><th>可比天数</th></tr>
    {''.join(lines)}</table></div>{workout}</details>"""

def history_view(home,rows):
    import sqlite3
    dbpath=home/"history.sqlite3"
    check_private_db(dbpath)
    if not dbpath.exists(): return ""
    fields=["sleep_night_window","hrv_sdnn","resting_hr","steps","walking_distance","exercise_minutes"]
    db=sqlite3.connect(dbpath.as_uri()+"?mode=ro",uri=True,timeout=5)
    try:
        db.execute("BEGIN")  # All sections see one committed history, even while new pages arrive.
        past={}
        def collect(row):
            values={k:v["value"] for k,v in row["metrics"].items()
                    if k in fields and v.get("state")=="observed"}
            if row.get("ring"): values["ring"]=row["ring"]
            if values: past.setdefault(row["date"],{}).update(values)
        for (payload,) in db.execute("SELECT payload FROM days WHERE payload LIKE '%observed%' OR payload LIKE '%ring%'"):
            collect(json.loads(payload))
        for row in rows:
            if not row["partial"]: collect(row)
        progress=dict(db.execute("SELECT kind,complete FROM progress"))
        devices=place_view(db,home,rows[-1]['date'],strict=True)+source_view(db,home)
        matched=matched_review(db,past,rows[-2]['date']) if len(rows)>1 else ''
        early=early_weights(db,home,min(past)) if past else ""
    finally: db.close()
    completed=sum(progress.get(k,0) for k in TYPES)
    daily="日汇总已回溯" if progress.get("days") else "日汇总回溯中"
    state=f"<small>本地归档 · {daily} · 明细 {completed} / {len(TYPES)} 类已收到结束回执。空结果也可结束，不能据此判断授权。</small>"
    if not past: return devices+state
    years={}
    for day in sorted(past,reverse=True):
        years.setdefault(day[:4],[]).append(past[day])
    body=[]
    for year,items in years.items():
        cells=[]
        for field in fields:
            v=[r[field] for r in items if field in r]
            cells.append(f'<td>{median(v):,.1f}<br><small>{len(v)} 天</small></td>' if v else "<td>—</td>")
        rings=[r["ring"] for r in items if "ring" in r]
        hit=sum(r["minutes"]>=r["goal"] for r in rings)
        cells.append(f"<td>{hit} / {len(rings)} 天<br><small>{hit/len(rings):.1%}</small></td>" if rings else "<td>—</td>")
        body.append("<tr><td>"+escape(year)+"</td>"+"".join(cells)+"</tr>")
    return early+devices+matched+f"""<details open><summary>长期趋势 · {escape(min(past))} 至 {escape(max(past))}</summary>
    <p>数值为年度中位数和有记录天数。锻炼圆环按每天实际目标计算达标天数与可核天数之比。排除快照末日，缺失不补零。首尾年度可能不完整。</p>
    <div class="scroll"><table><tr><th>年份</th><th>夜睡 分</th><th>HRV 毫秒</th><th>静息心率</th>
    <th>步数</th><th>步行及跑步 km</th><th>锻炼 分</th><th>锻炼圆环</th></tr>{''.join(body)}</table></div>
    {state}</details>"""

def owner_notes(home,day):
    from zoneinfo import ZoneInfo
    path=home/"events.json"
    if not path.exists() or path.is_symlink() or path.stat().st_mode & 0o077: return ""
    feed=json.loads(path.read_bytes())
    notes=[]
    for r in feed.get("reports",[]):
        if r.get("day")!=day: continue
        if r.get("hike") is True: notes.append("下午登山")
        if type(r.get("napMinutes"))==int: notes.append(f'午睡 {r["napMinutes"]} 分钟，起止未知')
    for item in feed.get("intake",[]):
        if item.get("drink")!="wuyi_rock_tea" or item.get("unit")!="ml": continue
        a,b=[timestamp(item[k]).astimezone(ZoneInfo("Asia/Shanghai")) for k in ("time","end")]
        if a.date().isoformat()==day: notes.append(f'武夷岩茶 {a:%H:%M}–{b:%H:%M}，本人报告 {item["value"]:g} 毫升')
    return "<p>本人自述 · "+" ｜ ".join(notes)+"。与设备记录对照，不另加总。</p>" if notes else ""

def file_stamp(path,private=True):
    try:
        info=path.lstat()
    except FileNotFoundError:
        return None
    if private and (not stat.S_ISREG(info.st_mode) or info.st_nlink!=1
                    or info.st_mode & 0o077 or info.st_uid!=os.getuid()):
        raise ValueError("Unsafe dashboard dependency")
    if path.name.endswith("-wal") and info.st_size==0:
        return None  # Opening a read-only WAL database can create an empty WAL.
    return (info.st_ino,info.st_size,info.st_mtime_ns,info.st_ctime_ns)


def dependencies(home,snapshot,now,delivery):
    files=("events.json","history-notes.json","places.json","history.sqlite3",
           "history.sqlite3-wal","locations.sqlite3","locations.sqlite3-wal")
    stamps=[file_stamp(home/name) for name in files]
    archive=getattr(__loader__,"archive",None)
    code=[Path(archive)] if archive else [Path(__file__).with_name(name+".py") for name in
        ("local_view","place_review","source_review","strength","history_store","contract","verify_pilot")]
    # No health fields, identifiers or file names persist in the cache.
    raw=json.dumps([snapshot,night_sleep(snapshot,now),delivery,stamps,[file_stamp(p,False) for p in code]],
                   sort_keys=True,allow_nan=False,separators=(",",":"))
    return hashlib.sha256(raw.encode()).hexdigest()


def refresh_dashboard(home,snapshot,*,now=None,delivery=None):
    """Skip only rendering. Never bless a report whose inputs changed during the scan."""
    path=home/"today.html"
    marker=home/"today.cache"
    for name in ("history.sqlite3","locations.sqlite3"):
        check_private_db(home/name)
    key=dependencies(home,snapshot,now,delivery)
    output=file_stamp(path)
    def token(info):
        return hashlib.sha256(json.dumps([key,info]).encode()).hexdigest().encode()
    if file_stamp(marker) and output and marker.stat().st_size==64 and marker.read_bytes()==token(output):
        return False
    for name in ("events.json","history-notes.json","places.json"):
        source=home/name
        if file_stamp(source) and not isinstance(json.loads(source.read_bytes()),dict):
            raise ValueError("Invalid private configuration")
    html=render(snapshot,home,now=now,delivery=delivery).encode()
    if dependencies(home,snapshot,now,delivery)!=key or file_stamp(path)!=output:
        raise RuntimeError("Dashboard inputs changed during rendering")
    if not output or path.read_bytes()!=html:
        atomic_save(path,html)
    atomic_save(marker,token(file_stamp(path)))
    return True

def render(snapshot,home=None,*,now=None,delivery=None):
    rows=validate(snapshot)["days"]
    sleep=night_sleep(snapshot,now)
    when=timestamp(snapshot["generatedAt"]).astimezone(BEIJING)
    source=sleep["trigger"]
    if sleep["snapshotCurrent"]:
        freshness="今日快照"
    elif when.date().isoformat()<sleep["day"]:
        freshness="快照已跨日"
    else:
        freshness="快照时间或日期待核"
    night={"unknown":"未知","partial":"已收到部分记录","received":"已收到记录"}[sleep["watchSleep"]]
    note={"open":" · 窗口未结束","earlySnapshot":" · 快照早于中午","closed":""}[sleep["window"]]
    inbound="入站待核"
    if delivery=="protectedDataUnavailableRetry":
        inbound="受保护时重传"
    elif delivery is not None and delivery==source:
        inbound="入站相符"
    trigger={"foreground":"前台刷新","observerForeground":"前台观察","observerBackground":"后台观察",
             "protectedDataAvailable":"保护数据恢复后补读","scheduledRefresh":"系统调度补读"}.get(source,"触发未知")
    def val(row,k):
        return row["metrics"].get(k,{}).get("value")
    def display(v,k):
        if v is None: return "—"
        if k.startswith("sleep_"): return f"{round(v)//60}时{round(v)%60:02d}分"
        return f"{v:,.1f}".removesuffix(".0")
    cards=[]
    for k,name,u in METRICS:
        series=[val(row,k) for row in rows]
        scale=max([x for x in series if x is not None]+[1])
        prior=[x for x in series[:-1] if x is not None]
        ref=display(median(prior),k) if len(prior)>=7 else "资料不足"
        bars=[]
        for row,x in zip(rows,series):
            tip=escape(row["date"]+"　"+display(x,k))
            height=1 if x is None else max(3,100*x/scale)
            state="gap" if x is None else ("today" if row["partial"] else "observed")
            bars.append(f'<i title="{tip}" class="{state}" style="height:{height:.2f}%"></i>')
        cards.append(f'<section>{name} <small>{u}</small><b>{display(series[-1],k)}</b><div class="bars">{"".join(bars)}</div><small>此前 {len(prior)} 个有记录日 · 中位数 {ref}</small></section>')
    head="".join(f"<th>{name}<br>{unit}</th>" for _,name,unit in METRICS)
    table=[]
    for row in reversed(rows):
        cells="".join(f"<td>{display(val(row,k),k)}</td>" for k,_,_ in METRICS)
        ring=row.get("ring")
        cells+="<td>"+(f'{ring["minutes"]:g} / {ring["goal"]:g}' if ring else "—")+"</td>"
        table.append('<tr><td>'+escape(row["date"])+'</td>'+cells+'</tr>')
    notes=owner_notes(home,rows[-1]["date"]) if home else ""
    history=history_view(home,rows) if home else ""
    return """<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>生活三康 · 个人记录</title>
<style>
body{font:16px system-ui;color:#123b3d;background:#f1f6f4;max-width:1180px;margin:auto;padding:4vw;font-variant-numeric:tabular-nums}
h1{font-size:30px;margin:0}p,small{color:#446463}main{display:grid;grid-template-columns:repeat(auto-fit,minmax(205px,1fr));gap:14px}
section,details,aside{background:white;padding:20px;border-radius:16px}details{margin:20px 0}summary{cursor:pointer}
b{display:block;font-size:28px;margin:10px 0}.bars{display:flex;align-items:end;height:56px;gap:2px;margin:12px 0}
i{flex:1;background:#19857e;border-radius:3px 3px 0 0}.today{background:#cb6426}.gap{background:#aabdbc}
table{border-collapse:collapse;width:100%;white-space:nowrap;font-size:14px}td,th{padding:8px;border-bottom:1px solid #cee2df;text-align:right}
tr:hover{background:#e2f4ec}.scroll{overflow:auto}th:first-child,td:first-child{position:sticky;left:0;background:white}
.pb-charts{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,315px),1fr));gap:16px;margin:14px 0}
.pb-comparison{background:#f1f6f4;padding:14px}.pb-line{display:grid;grid-template-columns:40px 1fr 64px;align-items:center;gap:8px;font-size:14px;margin-top:10px}
.pb-line strong{text-align:right}.pb-track,.pb-track div{height:9px;border-radius:8px}.pb-track{background:#d9e4e2}
</style>""" + f"""<h1>生活三康 · 个人记录</h1>
<p><strong>昨晚手表睡眠 · {night}</strong>{note}（北京时间，至 {sleep["day"]} 中午）</p>
<p>PB Health · <strong>{freshness}</strong> · 北京时间 {when:%Y-%m-%d %H:%M:%S} 生成 · {trigger} · {inbound} · 仅本机，不能证明双锁屏。</p>
{activity_review(rows,sleep["snapshotCurrent"])}
<p>快照覆盖 {len(rows)} 天。卡片显示 {escape(rows[-1]["date"])} 的记录，空缺保留为未知。</p>
{notes}
{strength_view(home,rows[-1]['date']) if home else ''}
{history}
<p>绿色为历史记录，橙色为快照末日的部分记录。移到柱形上查看日期。各图分别按最大值缩放。</p>
<main>{''.join(cards)}</main>
<details open><summary>每日明细 · 最新在前</summary><div class="scroll"><table><tr><th>日期</th>{head}<th>圆环 分钟/目标</th></tr>{''.join(table)}</table></div></details>
<p>夜间从前日 18:00 至当日 12:00。手表分期仅在手机查看。摄入量取自健康已保存的数据，不能据此推断缺失时段的行为。最新数据请看手机。</p></html>"""

if __name__=="__main__":
    home=Path.home()/".pbhealth"
    src=home/"snapshot.json"
    if any(p.is_symlink() or p.stat().st_mode & 0o077 for p in [home,src]):
        raise SystemExit("Private snapshot required")
    refresh_dashboard(home,json.loads(src.read_bytes()))

"""Local verified inputs for the paired iPhone. No raw video or snapshot access."""
from pathlib import Path
import datetime as dt
import fcntl
import json
import math
import os
import sys
import uuid

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"agent"))
from receiver import atomic_save

UNITS={"caffeine":"mg","water":"ml","energy":"kcal"}
SOURCES={"measured","verified_label","confirmed_by_owner"}

def instant(raw, now):
    t=dt.datetime.fromisoformat(raw.replace("Z","+00:00"))
    if t.tzinfo is None or t.microsecond or t>now or t<now-dt.timedelta(days=30):
        raise ValueError("Timestamp must be recent, timezone-aware and in whole seconds")
    return t.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

def merge(feed,row,now):
    if row.get("ownerVerified") is not True:
        raise ValueError("Missing owner attribution")
    if row.get("kind")=="owner_day":
        day=dt.date.fromisoformat(row["day"])
        today=now.astimezone(dt.timezone(dt.timedelta(hours=8))).date()
        if day>today or day<today-dt.timedelta(days=29) or row.get("evidence")!="confirmed_by_owner":
            raise ValueError("Invalid day or attribution")
        reports=feed.setdefault("reports",[])
        old=next((r for r in reports if r["day"]==day.isoformat()),None)
        item=dict(old or {"day":day.isoformat()})
        if "napMinutes" in row:
            if type(row["napMinutes"]) is not int or not 1<=row["napMinutes"]<=360:
                raise ValueError("Invalid duration")
            item["napMinutes"]=row["napMinutes"]
        if "hike" in row:
            if row["hike"] is not True: raise ValueError("Expected an observed hike")
            item["hike"]=True
        if len(item)==1: raise ValueError("No observation")
        if old==item: return False
        if old: reports.remove(old)
        reports.append(item)
    elif row.get("kind")=="correct_water_interval":
        if row.get("evidence")!="confirmed_by_owner": raise ValueError("Expected owner correction")
        entry=next((e for e in feed["intake"] if e["kind"]=="water" and e["id"]==str(uuid.UUID(row["id"]))),None)
        if not entry or entry["evidence"]!="confirmed_by_owner": raise ValueError("Missing original")
        start,end,prev=(instant(row[k],now) for k in ("start","end","previousTime"))
        if not start<end or not start[:10]==end[:10]==prev[:10]:
            raise ValueError("Expected same-day interval")
        revised=dict(entry,time=start,end=end,previousTime=prev,version=2)
        if row.get("drink")=="wuyi_rock_tea": revised["drink"]="wuyi_rock_tea"
        if entry==revised: return False
        if entry.get("version",1)!=1 or prev!=entry["time"]: raise ValueError("Stale correction")
        if any(e is not entry and e["kind"]=="water" and e["time"]<=end and e.get("end",e["time"])>=start for e in feed["intake"]):
            raise ValueError("Overlapping drink")
        entry.update(revised)
    elif row.get("kind")=="camera":
        if row.get("evidence")!="verified_coverage":
            raise ValueError("Unverified recording coverage")
        a,b=[instant(row[k],now) for k in ("start","end")]
        turns=sorted(instant(t,now) for t in row["turns"])
        if a>=b or len(set(turns))!=len(turns) or any(t<a or t>=b for t in turns):
            raise ValueError("Invalid half-open time interval")
        if dt.datetime.fromisoformat(b.replace("Z","+00:00"))-dt.datetime.fromisoformat(a.replace("Z","+00:00"))>dt.timedelta(days=1) or len(turns)>1000:
            raise ValueError("Split by day")
        entry=dict(start=a,end=b,turns=turns)
        for other in feed["windows"]:
            if other==entry: return False
            if a<other["end"] and other["start"]<b: raise ValueError("Overlapping coverage")
        feed["windows"].append(entry)
    else:
        value=row["value"]
        kind=row["kind"]
        if kind not in UNITS or row["unit"]!=UNITS[kind] or row["evidence"] not in SOURCES:
            raise ValueError("Unverified input or wrong unit")
        if type(value) not in (int,float) or not math.isfinite(value) or value<=0:
            raise ValueError("Invalid quantity")
        entry=dict(id=str(uuid.UUID(row["id"])),kind=kind,time=instant(row["time"],now),
                   value=value,unit=UNITS[kind],evidence=row["evidence"])
        for other in feed["intake"]:
            if entry==other: return False
            if other["kind"]==kind and (entry["id"]==other["id"] or entry["time"]==other["time"]):
                raise ValueError("Conflicting duplicate")
        feed["intake"].append(entry)
    if len(feed["intake"])>500 or len(feed["windows"])>2000: raise ValueError("Queue at capacity")
    return True

def submit(home,row):
    if home.is_symlink() or home.stat().st_mode & 0o077: raise ValueError("Unsafe directory")
    path=home/"events.json"
    now=dt.datetime.now(dt.timezone.utc)
    with (home/"events.lock").open("a") as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        if path.is_symlink() or (path.exists() and path.stat().st_mode & 0o077):
            raise ValueError("Unsafe file")
        feed=json.loads(path.read_bytes()) if path.exists() else dict(intake=[],windows=[])
        cutoff=(now-dt.timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
        for key,field in [("intake","time"),("windows","end")]:
            feed[key]=[e for e in feed[key] if e[field]>=cutoff]
        if "reports" in feed:
            feed["reports"]=[v for v in feed["reports"] if v["day"]>=cutoff[:10]]
        if not merge(feed,row,now): return "already_queued"
        raw=json.dumps(feed,allow_nan=False).encode()
        if len(raw)>1048576: raise ValueError("Queue at capacity")
        atomic_save(path,raw)
        return "queued"

if __name__=="__main__":
    os.umask(0o077)
    try: print(submit(Path.home()/".pbhealth",json.load(sys.stdin)))
    except (ValueError,KeyError,TypeError,AttributeError,OverflowError,OSError):
        raise SystemExit("Input rejected or storage unavailable")

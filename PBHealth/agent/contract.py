"""PB Health v0.1 snapshot contract. No third-party packages."""
import datetime as dt
import math
import statistics
from zoneinfo import ZoneInfo

UNITS = {
 "sleep_night_window":"min","sleep_nap_window":"min","hrv_sdnn":"ms","resting_hr":"bpm",
 "heart_rate":"bpm","respiratory_rate":"breaths/min","oxygen_saturation":"%","steps":"steps",
 "active_energy":"kcal","exercise_minutes":"min","walking_distance":"km","mindful_minutes":"min",
 "dietary_caffeine":"mg","dietary_water":"ml","dietary_energy":"kcal","body_mass":"kg","vo2_max":"ml/kg/min",
}
def timestamp(s):
    if not isinstance(s,str): raise ValueError("invalid timestamp")
    d=dt.datetime.fromisoformat(s.replace("Z","+00:00"))
    if d.tzinfo is None: raise ValueError("timestamp needs timezone")
    return d
def validate(s):
    if not isinstance(s,dict) or s.get("schemaVersion")!="0.1" or s.get("source")!="HealthKit":
        raise ValueError("unsupported snapshot schema/source")
    trigger=s.get("collectionTrigger")
    if trigger is not None and trigger not in ("foreground","observerForeground","observerBackground"):
        raise ValueError("invalid collection trigger")
    if "recoveryTrigger" in s and (trigger is not None or
            s["recoveryTrigger"] not in ("protectedDataAvailable","scheduledRefresh")):
        raise ValueError("invalid or ambiguous recovery trigger")
    generated=timestamp(s["generatedAt"])
    zone=ZoneInfo(s["timeZone"])
    local_day=generated.astimezone(zone).date()
    rows=s["days"]
    if not isinstance(rows,list) or not 1<=len(rows)<=30: raise ValueError("invalid day count")
    previous=None
    for row in rows:
        if not isinstance(row,dict): raise ValueError("invalid day")
        day=dt.date.fromisoformat(row["date"])
        if previous is not None and day!=previous+dt.timedelta(days=1): raise ValueError("nonconsecutive dates")
        previous=day
        if day>local_day or row.get("partial") is not (day==local_day): raise ValueError("invalid partial flag")
        if not isinstance(row["metrics"],dict): raise ValueError("invalid metrics")
        for key, r in row["metrics"].items():
            if key not in UNITS or not isinstance(r,dict) or r.get("unit")!=UNITS[key]:
                raise ValueError("unsupported metric/unit")
            v=r.get("value")
            state=r.get("state")
            if state=="observed":
                if type(v) not in (float,int) or not math.isfinite(v) or v<0: raise ValueError("invalid value")
            elif state in ("noData","queryFailed"):
                if v is not None: raise ValueError("missing value must remain null/absent")
            else: raise ValueError("invalid state")
            if not isinstance(r.get("method"),str): raise ValueError("method missing")
            count=r.get("sampleCount")
            if count is not None and (type(count) is not int or count<1): raise ValueError("invalid sample count")
            sources=r.get("sources")
            if sources is not None and (not isinstance(sources,list) or any(not isinstance(x,str) for x in sources)):
                raise ValueError("invalid sources")
            kinds=r.get("sourceProductKinds")
            if kinds is not None and (not isinstance(kinds,list) or any(x not in ("AppleWatch","iPhone","Other","Unknown") for x in kinds)):
                raise ValueError("invalid source product kinds")
            sample_end=r.get("latestWatchSampleEnd")
            if sample_end is not None:
                if (state!="observed" or "AppleWatch" not in (kinds or [])
                        or key not in ("hrv_sdnn","sleep_night_window","sleep_nap_window")):
                    raise ValueError("invalid watch evidence")
                end=timestamp(sample_end)
                if end>generated or end.astimezone(zone).date() not in (day,day-dt.timedelta(days=1)):
                    raise ValueError("invalid watch sample time")
    if previous!=local_day: raise ValueError("latest date does not match generation time")
    return s

def report(s):
    validate(s)
    rows=s["days"]; latest=rows[-1]; history=rows[:-1][-28:]
    result={}
    for key,unit in UNITS.items():
        reading=latest["metrics"].get(key,{"state":"noData","unit":unit})
        values=[d["metrics"][key]["value"] for d in history if not d["partial"]
                and d["metrics"].get(key,{}).get("state")=="observed"]
        median=statistics.median(values) if len(values)>=7 else None
        value=reading.get("value") if reading["state"]=="observed" else None
        result[key]={"unit":unit,"state":reading["state"],"value":value,
                     "baseline_median":median,"baseline_observed_days":len(values),
                     # Do not compare partial cumulative totals with complete days.
                     "delta": (value-median if value is not None and median is not None
                               and not latest["partial"] else None)}
    return {"schemaVersion":"pb-health-report-0.1","generatedAt":s["generatedAt"],"timeZone":s["timeZone"],
            "date":latest["date"],"partial":latest["partial"],"source":s["source"],
            "metrics":result,"interpretation":"Descriptive only; no causal or diagnostic inference. Missing is not zero."}

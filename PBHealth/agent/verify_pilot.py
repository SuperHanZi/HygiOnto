"""Read-only real-device pilot evidence check (only metadata printed, no metric values).
This validates a received snapshot, not cryptographic HealthKit attestation.
Use the snapshot received from the authorized iPhone. The Watch may pair with a different
iPhone that syncs through iCloud. Check that route separately on the two phones.
"""
import argparse
import datetime as dt
import json
from pathlib import Path
from urllib.error import HTTPError
from contract import report, timestamp, UNITS
from pb_health_agent import load_snapshot

BEIJING=dt.timezone(dt.timedelta(hours=8))


def night_sleep(snapshot,now=None):
    """Check an already validated snapshot, independently of generic pilot coverage."""
    checked=(now or dt.datetime.now(dt.timezone.utc)).astimezone(BEIJING)
    day=checked.date().isoformat()
    noon=checked.replace(hour=12,minute=0,second=0,microsecond=0)
    generated=timestamp(snapshot["generatedAt"]).astimezone(BEIJING)
    row=snapshot["days"][-1]
    current=generated.date()==checked.date() and row["date"]==day and generated<=checked
    status="unknown"
    sleep=row["metrics"].get("sleep_night_window",{})
    if (current and sleep.get("state")=="observed" and "AppleWatch" in (sleep.get("sourceProductKinds") or [])
            and sleep.get("latestWatchSampleEnd")):
        end=timestamp(sleep["latestWatchSampleEnd"])
        # A sample ending exactly at 18:00 does not overlap the night.
        if noon-dt.timedelta(hours=18)<end<=min(noon,generated):
            status="partial" if generated<noon else "received"
    return dict(day=day,snapshotCurrent=current,watchSleep=status,
                window="open" if checked<noon else ("earlySnapshot" if current and generated<noon else "closed"),
                trigger=snapshot.get("collectionTrigger") or snapshot.get("recoveryTrigger"),
                generatedAt=generated.isoformat())


def audit(snapshot, now=None, after=None, background=False, max_age_minutes=120):
    report(snapshot)  # Run the Agent calculation without printing health values.
    now=now or dt.datetime.now(dt.timezone.utc)
    generated=timestamp(snapshot["generatedAt"])
    age=(now-generated).total_seconds()/60
    rows=snapshot["days"]
    coverage={k:0 for k in UNITS}
    watch=set()
    watch_ends=[]
    for day in rows:
        for key,r in day["metrics"].items():
            if r["state"]=="observed":
                coverage[key]+=1
                if "AppleWatch" in (r.get("sourceProductKinds") or []):
                    watch.add(key)
                    if r.get("latestWatchSampleEnd"):
                        watch_ends.append(timestamp(r["latestWatchSampleEnd"]))
    core=["sleep_night_window","hrv_sdnn","resting_hr","steps"]
    absent=[k for k in core if not coverage[k]]
    failed=[]
    if len(rows) != 30: failed.append("incomplete_30_day_window")
    if age < -5 or age > max_age_minutes: failed.append("snapshot_not_fresh")
    if after and generated <= after: failed.append("snapshot_not_newer_than_reference")
    if not watch.intersection({"hrv_sdnn","sleep_night_window","sleep_nap_window"}):
        failed.append("watch_source_provenance_not_confirmed")
    if absent: failed.append("core_metrics_missing_or_not_authorized")
    if background and snapshot.get("collectionTrigger")!="observerBackground":
        failed.append("background_observer_not_confirmed")
    if background and after is None:
        failed.append("initial_snapshot_time_required")
    # A foreground refresh can also repackage old history from iCloud.
    if after is not None and (not watch_ends or max(watch_ends) <= after):
        failed.append("new_watch_sample_not_confirmed")
    return {
        "validation":"PASS" if not failed else "PENDING",
        "generatedAt":snapshot["generatedAt"],
        "collectionTrigger":snapshot.get("collectionTrigger") or snapshot.get("recoveryTrigger","unknown"),
        "daysCovered":len(rows),
        "observedDaysPerMetric":coverage,
        "watchSavingSourceMetrics":sorted(watch),
        "missingCoreMetrics":absent,
        "unmetChecks":failed,
        "scope":"Schema, freshness, sample coverage, normalized saving-device source and trigger only; not cryptographic device attestation."
    }

def main():
    p=argparse.ArgumentParser(description=__doc__)
    source=p.add_mutually_exclusive_group(required=True)
    source.add_argument("--file",type=Path)
    source.add_argument("--url",help="Read through the PB Agent with its read-only credential")
    p.add_argument("--after",help="Require both a snapshot and a completed Watch sample newer than this ISO-8601 time")
    p.add_argument("--require-background",action="store_true")
    p.add_argument("--max-age-minutes",type=int,default=120)
    a=p.parse_args()
    if a.max_age_minutes <= 0: p.error("max-age-minutes must be positive")
    try:
        packet=load_snapshot(file=a.file,url=a.url)
        result=audit(packet, after=timestamp(a.after) if a.after else None,
                     background=a.require_background,max_age_minutes=a.max_age_minutes)
        result["input"]="agentHTTPS" if a.url else "localFile"
    except HTTPError as exc:
        with exc:
            if exc.code == 404 and exc.read(128) == b'{"error":"no_snapshot"}':
                print(json.dumps({"validation":"PENDING","input":"agentHTTPS","unmetChecks":["no_snapshot"]}))
                return 2
            print(json.dumps({"validation":"ERROR","error":"HTTPError","status":exc.code}))
            return 1
    except (OSError,ValueError,KeyError,TypeError,OverflowError) as exc:
        print(json.dumps({"validation":"ERROR","error":type(exc).__name__}))
        return 1
    print(json.dumps(result,indent=2,ensure_ascii=False))
    return 0 if result["validation"]=="PASS" else 2

if __name__=="__main__": raise SystemExit(main())

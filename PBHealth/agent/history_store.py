"""Paired-device history store. All paths remain under the owner's private directory."""
import contextlib
import datetime as dt
import json
import math
import re
import os
from pathlib import Path
import sqlite3
import stat
import uuid
from zoneinfo import ZoneInfo

from contract import UNITS, validate, timestamp

TYPES={k:v for k,v in UNITS.items() if not k.startswith("sleep_")}
TYPES.update(sleep="category",mindful_minutes="category",workout="s")
SCHEMA="""
CREATE TABLE IF NOT EXISTS watch_models(
 kind TEXT NOT NULL, uid TEXT NOT NULL, product TEXT NOT NULL, PRIMARY KEY(kind,uid));
CREATE TABLE IF NOT EXISTS origins(id INTEGER PRIMARY KEY, evidence TEXT NOT NULL UNIQUE);
CREATE TABLE IF NOT EXISTS provenance_progress(kind TEXT PRIMARY KEY, complete INTEGER);
CREATE TABLE IF NOT EXISTS samples(
 kind TEXT NOT NULL, uid TEXT NOT NULL, begin REAL NOT NULL, finish REAL NOT NULL,
 amount REAL NOT NULL, unit TEXT NOT NULL, source TEXT NOT NULL, device TEXT NOT NULL,
 zone TEXT, activity INTEGER, removed INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(kind,uid));
CREATE TABLE IF NOT EXISTS deletions(kind TEXT,uid TEXT,PRIMARY KEY(kind,uid));
CREATE TABLE IF NOT EXISTS days(day TEXT PRIMARY KEY, zone TEXT NOT NULL, payload TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS progress(kind TEXT PRIMARY KEY, refreshed TEXT, complete INTEGER);
"""

def check_private_db(path):
    folder=path.parent
    if folder.is_symlink() or folder.stat().st_uid!=os.getuid() or folder.stat().st_mode & 0o077:
        raise ValueError("Unsafe storage")
    for suffix in ("","-wal","-shm","-journal"):
        try:
            info=path.with_name(path.name+suffix).lstat()
        except FileNotFoundError:
            continue  # SQLite creates and removes sidecars as connections come and go.
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink!=1 or
                info.st_uid!=os.getuid() or info.st_mode & 0o077):
            raise ValueError("Unsafe SQLite file")


def configure_journal(db):
    db.execute("PRAGMA synchronous=FULL")
    # Only opt in on runtimes with SQLite's WAL-reset fix. Never force a live WAL back to DELETE.
    v=sqlite3.sqlite_version_info
    if v<(3,51,3) and v not in ((3,44,6),(3,50,7)):
        return
    if db.execute("PRAGMA journal_mode").fetchone()==("wal",):
        return
    db.execute("PRAGMA busy_timeout=250")
    try:
        db.execute("PRAGMA journal_mode=WAL").fetchone()
    except sqlite3.OperationalError:
        # E.g. a legacy read transaction prevented the transition. Keep the existing durable mode.
        if db.execute("PRAGMA journal_mode").fetchone() not in (("delete",),("truncate",),("persist",),("wal",)):
            raise
    finally:
        db.execute("PRAGMA busy_timeout=15000")


@contextlib.contextmanager
def database(folder):
    path=folder/"history.sqlite3"
    check_private_db(path)
    if not path.exists():
        try:
            with path.open("xb") as f: os.fchmod(f.fileno(),0o600)
        except FileExistsError:
            check_private_db(path)
    with contextlib.closing(sqlite3.connect(path,timeout=15)) as db:
        configure_journal(db)
        db.executescript(SCHEMA)
        if "origin" not in {r[1] for r in db.execute("PRAGMA table_info(samples)")}:
            db.execute("ALTER TABLE samples ADD COLUMN origin INTEGER")
        with db: yield db

def finite(n):
    return type(n) in (int,float) and math.isfinite(n)

def check_ring(row):
    if "ring" in row:
        r=row["ring"]
        if (not isinstance(r,dict) or set(r)!={"minutes","goal","date"} or r['date']!=row['date']
            or not finite(r["minutes"]) or not finite(r["goal"]) or r["minutes"]<0 or r["goal"]<=0):
            raise ValueError("Invalid daily ring")
    if "hikingMinutes" in row and (not finite(row["hikingMinutes"]) or row["hikingMinutes"]<0):
        raise ValueError("Invalid hike duration")

def accept(folder, page):
    if not isinstance(page,dict): raise ValueError("Invalid page")
    kind=page["kind"]
    now=dt.datetime.now(dt.timezone.utc)
    if type(page["complete"])!=bool: raise ValueError("Missing progress")
    if kind=="days":
        import copy
        rows=copy.deepcopy(page["days"])
        if not isinstance(rows,list) or len(rows)>180: raise ValueError("Invalid history range")
        zone=ZoneInfo(page["zone"])
        previous=None
        for row in rows:
            if not isinstance(row,dict) or row.get("partial") is not False: raise ValueError("Expected complete days")
            day=dt.date.fromisoformat(row["date"])
            if day>=now.astimezone(zone).date() or (previous and (day-previous).days!=1):
                raise ValueError("Invalid history day")
            previous=day
            check_ring(row)
            last=dt.datetime.combine(day,dt.time.max,zone)
            # An old interval can cross midnight. Keep anomalous provenance apart
            # from freshness evidence; never relax the live snapshot contract.
            if set(row)-{"date","partial","metrics","ring","hikingMinutes"}:
                raise ValueError("Unexpected daily fields")
            for k,r in row["metrics"].items():
                if "latestWatchSampleEnd" not in r: continue
                end=timestamp(r["latestWatchSampleEnd"])
                if (end>now+dt.timedelta(minutes=10) or r.get("state")!="observed" or
                    "AppleWatch" not in (r.get("sourceProductKinds") or []) or
                    k not in ("hrv_sdnn","sleep_night_window","sleep_nap_window")):
                    raise ValueError("Invalid historical provenance")
                if end.astimezone(zone).date() not in (day,day-dt.timedelta(days=1)):
                    row.setdefault("unmatchedWatchEnds",{})[k]=r.pop("latestWatchSampleEnd")
            validate(dict(schemaVersion="0.1",source="HealthKit",timeZone=page["zone"],
                          generatedAt=last.isoformat(),days=[dict(row,partial=True)]))
        with database(folder) as db:
            before = db.total_changes
            for row in rows:
                # Never overwrite prior evidence with a locked-device query error.
                if any(v["state"]=="queryFailed" for v in row["metrics"].values()):
                    raise ValueError("Incomplete queries")
                db.execute("""INSERT INTO days VALUES(?,?,?) ON CONFLICT(day)
                           DO UPDATE SET zone=excluded.zone, payload=excluded.payload
                           WHERE days.zone!=excluded.zone OR days.payload!=excluded.payload""",
                           (row["date"],page["zone"],json.dumps(row,ensure_ascii=False,allow_nan=False)))
            changed = db.total_changes != before
            progress(db,kind,page,now)
        return changed, now.isoformat()
    if kind not in TYPES: raise ValueError("Unsupported history type")
    items=page["samples"]
    removed=page["deleted"]
    if not isinstance(items,list) or not isinstance(removed,list) or len(items)+len(removed)>4000:
        raise ValueError("Invalid batch")
    enhanced="provenance" in page
    if enhanced and (type(page["provenance"]) is not int or page["provenance"]!=1):
        raise ValueError("Invalid provenance version")
    values=[]
    origins={}
    watches=[]
    for x in items:
        if not isinstance(x,dict): raise ValueError("Invalid object")
        uid=str(uuid.UUID(x["id"]))
        a,b,v=x["start"],x["end"],x["value"]
        if (not all(finite(n) for n in (a,b,v)) or b<a or x["unit"]!=TYPES[kind] or
            not isinstance(x["source"],str) or len(x["source"])>512 or
            x["device"] not in ("AppleWatch","iPhone","Other","Unknown") or
            ("zone" in x and (not isinstance(x["zone"],str) or len(x["zone"])>96)) or
            ("activity" in x and type(x["activity"])!=int)):
            raise ValueError("Invalid sample")
        dt.datetime.fromtimestamp(a,dt.timezone.utc)
        dt.datetime.fromtimestamp(b,dt.timezone.utc)
        if "watchModel" in x:
            model=x["watchModel"]
            if (not enhanced or x["device"]!="AppleWatch" or not isinstance(model,str)
                    or not re.fullmatch(r"Watch[0-9]{1,3},[0-9]{1,3}",model)):
                raise ValueError("Invalid Watch product type")
            watches.append((model,kind,uid,x["source"]))
        origin=None
        if enhanced:
            evidence={k:x[k] for k in ("manufacturer","model","writer","manual","indoor") if k in x}
            for key,value in evidence.items():
                if key in ("manual","indoor"):
                    if type(value) is not bool: raise ValueError("Expected boolean flag")
                elif not isinstance(value,str) or not value.strip() or len(value.encode())>256:
                    raise ValueError("Invalid device label")
            evidence.update(kind=kind,source=x["source"],device=x["device"])
            origin=json.dumps(evidence,sort_keys=True,ensure_ascii=False)
            origins[origin]=None
        values.append((kind,uid,a,b,v,x["unit"],x["source"],x["device"],x.get("zone"),x.get("activity"),origin))
    deleted=[(kind,str(uuid.UUID(uid))) for uid in removed]
    with database(folder) as db:
        before = db.total_changes
        db.executemany("INSERT OR IGNORE INTO deletions VALUES(?,?)",deleted)
        db.executemany("UPDATE samples SET removed=1 WHERE kind=? AND uid=? AND removed=0",deleted)
        for key in origins:
            db.execute("INSERT OR IGNORE INTO origins(evidence) VALUES(?)",(key,))
            origins[key]=db.execute("SELECT id FROM origins WHERE evidence=?",(key,)).fetchone()[0]
        db.executemany("""INSERT INTO samples(kind,uid,begin,finish,amount,unit,source,device,zone,activity,removed,origin)
            SELECT ?,?,?,?,?,?,?,?,?,?,0,? WHERE NOT EXISTS(SELECT 1 FROM deletions WHERE kind=? AND uid=?)
            ON CONFLICT(kind,uid) DO UPDATE SET origin=excluded.origin
            WHERE samples.removed=0 AND samples.origin IS NULL AND excluded.origin IS NOT NULL
            AND samples.source=excluded.source AND samples.device=excluded.device""",
            ((*v[:-1],origins.get(v[-1]),v[0],v[1]) for v in values))
        # Only attach a product family to a live matching sample. Replay cannot change it.
        db.executemany("""INSERT OR IGNORE INTO watch_models(kind,uid,product)
            SELECT kind,uid,? FROM samples WHERE kind=? AND uid=? AND source=?
            AND device='AppleWatch' AND removed=0""",watches)
        changed = db.total_changes != before
        if enhanced:
            db.execute("INSERT OR REPLACE INTO provenance_progress VALUES(?,?)",(kind,int(page["complete"])))
        progress(db,kind,page,now)
    return changed, now.isoformat()

def progress(db,kind,page,now):
    db.execute("INSERT OR REPLACE INTO progress VALUES(?,?,?)",(kind,now.isoformat(),int(page["complete"])))

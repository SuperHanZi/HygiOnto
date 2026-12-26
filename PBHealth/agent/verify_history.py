"""Audit local archive continuity, source linkage and receipts. No sample values or IDs in output."""
import contextlib
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
import sys

from history_store import TYPES

def audit(home):
    path=home/'history.sqlite3'
    if any(p.is_symlink() or p.stat().st_mode & 0o077 for p in (home,path)):
        raise ValueError("Private archive required")
    with contextlib.closing(sqlite3.connect(path.as_uri()+'?mode=ro',uri=True,timeout=15)) as db:
        db.execute("BEGIN")
        progress=dict(db.execute("SELECT kind,complete FROM progress"))
        sources=dict(db.execute("SELECT kind,complete FROM provenance_progress"))
        missing=[key for key in TYPES if not (progress.get(key)==1 and sources.get(key)==1)]
        days,span=db.execute("SELECT count(*),coalesce(julianday(max(day))-julianday(min(day))+1,0) FROM days").fetchone()
        latest=db.execute("SELECT max(refreshed) FROM progress").fetchone()[0]
        errors=[]
        if missing: errors.append("streams_pending")
        if not days or not progress.get("days"): errors.append("days_pending")
        if days!=span: errors.append("nonconsecutive_days")
        stats=db.execute("""SELECT count(*),count(origin)
            FROM samples WHERE removed=0""").fetchone()
        if stats[0]!=stats[1]: errors.append("metadata_pending")
        if not stats[0]: errors.append("empty_archive")
        if not errors:
            if db.execute("PRAGMA quick_check").fetchall()!=[("ok",)]: errors.append("sqlite")
            if db.execute("""SELECT 1 FROM samples s LEFT JOIN origins o ON s.origin=o.id
                          WHERE s.removed=0 AND o.id IS NULL LIMIT 1""").fetchone():
                errors.append("orphaned_source")
            if db.execute("""SELECT 1 FROM deletions d JOIN samples s USING(kind,uid)
                          WHERE s.removed=0 LIMIT 1""").fetchone():
                errors.append("live_tombstone")
        return dict(checked=datetime.now(timezone.utc).isoformat(),latestPage=latest,
                    status="PENDING" if errors else "PASS",unmet=errors,
                    slots=days,activeRows=stats[0],withSourceReview=stats[1],pending=missing,
                    complete=len(TYPES)-len(missing),streams=len(TYPES))

if __name__=="__main__":
    status=audit(Path.home()/".pbhealth")
    print(json.dumps(status,indent=2))
    sys.exit(0 if status["status"]=="PASS" else 2)

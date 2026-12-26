"""Read-only receipt evidence for Python 3.12. Copy this file alone to the authorized host.

Run python3.12 -IB receipt_audit.py --home DIR --after-seq N. Keep N fixed during
an observation window: the worker may add readbackAt to an existing row later.
Exit 0 means the journal could be inspected. It is not a device acceptance verdict.
"""
import argparse
from contextlib import closing
import datetime as dt
import json
from pathlib import Path
import sqlite3
import sys

RETRY = "protectedDataUnavailableRetry"
FOREGROUND = {"foreground", "observerForeground"}
DIRECT = {"observerBackground", "scheduledRefresh", "protectedDataAvailable"}
COLUMNS = ("seq,route,receivedAt,trigger,delivery,generatedAt,state,"
           "hasChanges,watchAdvanced,readbackAt")


def instant(text):
    if not isinstance(text, str) or len(text) > 40:
        raise ValueError
    stamp = dt.datetime.fromisoformat(text)
    if stamp.utcoffset() is None:
        raise ValueError
    return stamp.astimezone(dt.timezone.utc)


def load(home, after):
    path = home.absolute() / "receipts.sqlite3"
    if path.is_symlink() or not path.is_file():
        raise OSError
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", timeout=2, uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("BEGIN")
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='receipts' AND type='table'").fetchone():
            raise ValueError
        latest = db.execute("SELECT COALESCE(MAX(seq),0) FROM receipts").fetchone()[0]
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='sqlite_sequence' AND type='table'").fetchone():
            allocated = db.execute("SELECT seq FROM sqlite_sequence WHERE name='receipts'").fetchone()
            if allocated:
                latest = max(latest, allocated[0])
        anchor = db.execute("SELECT receivedAt FROM receipts WHERE seq=?", (after,)).fetchone()
        baseline = instant(anchor[0]) if anchor else None
        prior = db.execute("SELECT generatedAt FROM receipts WHERE seq<=? AND route='snapshot' "
                           "ORDER BY seq DESC LIMIT 1", (after,)).fetchone()
        previous = instant(prior[0]) if prior else None
        rows = db.execute("SELECT " + COLUMNS + " FROM receipts WHERE seq>? ORDER BY seq", (after,)).fetchall()
    if type(latest) is not int or latest < 0:
        raise ValueError
    return latest, baseline, previous, rows


def event(row):
    """Validate every output value. Never copy arbitrary columns, strings or exception details."""
    received = instant(row["receivedAt"])
    read = instant(row["readbackAt"]) if row["readbackAt"] is not None else None
    if (read is not None and read < received) or row["hasChanges"] not in (0, 1):
        raise ValueError
    route, trigger, delivery, state = (row[k] for k in ("route", "trigger", "delivery", "state"))
    changed = bool(row["hasChanges"])
    proof = dict(seq=row["seq"], receivedAt=received.isoformat(), route=route, delivery=delivery,
                 state=state, hasChanges=changed, readbackAt=read.isoformat() if read else None)
    generated = None
    if route == "snapshot":
        if (trigger not in DIRECT | FOREGROUND | {None} or delivery not in (trigger or "snapshot", RETRY)
                or state not in ("first", "newer", "replay", "same_generation")
                or row["watchAdvanced"] not in (None, 0, 1)
                or (state == "replay" and changed)):
            raise ValueError
        generated = instant(row["generatedAt"])
        proof["generatedAt"] = generated.isoformat()
        proof["watchAdvanced"] = None if row["watchAdvanced"] is None else bool(row["watchAdvanced"])
        if delivery == RETRY:
            proof["sourceTrigger"] = trigger
    elif route == "history":
        if (delivery not in ("backgroundDelta", "history") or trigger is not None
                or row["watchAdvanced"] is not None or row["generatedAt"] is not None
                or state not in ("changed", "replay", "empty") or changed != (state == "changed")):
            raise ValueError
    else:
        raise ValueError
    return proof, received, generated


def audit(home, after):
    latest, baseline, previous, rows = load(home, after)
    counts = dict.fromkeys(("newSnapshots", "newSnapshotsReadBack",
                            "changedSnapshots", "changedSnapshotsReadBack", "protectedRetries",
                            "observerBackground", "protectedDataAvailable", "scheduledRefresh",
                            "foreground", "backgroundDelta", "changedDeltasReadBack",
                            "watchAdvanced", "observerCandidates", "invalid"), 0)
    events, gaps, candidates = [], [], []
    expected = after + 1
    last_received = baseline
    for row in rows:
        seq = row["seq"]
        if type(seq) is not int or seq < expected:
            raise ValueError
        if seq > expected:
            gaps.append([expected, seq - 1])
        expected = seq + 1
        try:
            entry, received, generated = event(row)
            if last_received and received < last_received:
                raise ValueError
        except (ValueError, TypeError, OverflowError):
            counts["invalid"] += 1
            events.append(dict(seq=seq, invalid=True))
            continue
        events.append(entry)
        last_received = received
        delivery = entry["delivery"]
        read = entry["readbackAt"] is not None
        if delivery == "backgroundDelta":
            counts["backgroundDelta"] += 1
            counts["changedDeltasReadBack"] += int(entry["hasChanges"] and read)
        if entry["route"] != "snapshot":
            continue
        if delivery == RETRY:
            counts["protectedRetries"] += 1
        elif delivery in FOREGROUND:
            counts["foreground"] += 1
        elif delivery in DIRECT:
            counts[delivery] += 1
        advancing = previous is None or generated > previous
        new_snapshot = entry["state"] in ("first", "newer") and advancing
        counts["newSnapshots"] += int(new_snapshot)
        counts["newSnapshotsReadBack"] += int(new_snapshot and read)
        changed = new_snapshot and entry["hasChanges"]
        counts["changedSnapshots"] += int(changed)
        counts["changedSnapshotsReadBack"] += int(changed and read)
        counts["watchAdvanced"] += int(changed and entry["watchAdvanced"] is True)
        # Receipt timestamps can bound generation, never the device lock or app state.
        if (delivery == "observerBackground" and entry["state"] == "newer" and changed
                and read and entry["watchAdvanced"] is True and previous is not None
                and (baseline is None or generated > baseline) and generated <= received):
            candidates.append(entry)
        if advancing:
            previous = generated

    if expected <= latest:
        gaps.append([expected, latest])
    if after > latest:
        coverage = "cursorAhead"
    elif gaps or counts["invalid"] or (after and baseline is None):
        coverage = "incomplete"
    else:
        coverage = "complete" if events else "empty"
    if coverage == "complete" and counts["foreground"] == 0:
        for entry in candidates:
            entry["observerCandidate"] = True
        counts["observerCandidates"] = len(candidates)
    return dict(afterSeq=after, latestSeq=latest, coverage=coverage, gaps=gaps, counts=counts,
                events=events, pureBackground=None, deviceLocked=None, deviceUnlocked=None)


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError


def main():
    parser = Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--home", required=True, type=Path)
    parser.add_argument("--after-seq", type=int, required=True)
    try:
        args = parser.parse_args()
        if not 0 <= args.after_seq < 2**63:
            raise ValueError
    except ValueError:
        print('{"error":"invalid_arguments"}')
        return 2
    try:
        report = audit(args.home, args.after_seq)
    except (OSError, sqlite3.Error, ValueError, TypeError, OverflowError):
        print('{"error":"receipts_unavailable"}')
        return 1
    print(json.dumps(report, separators=(",", ":"), allow_nan=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())

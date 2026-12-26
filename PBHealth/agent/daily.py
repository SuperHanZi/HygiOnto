"""One local owner's daily evidence, re-evaluation and synthetic acceptance CLI."""
import argparse
from contextlib import closing
import datetime as dt
import json
import math
from pathlib import Path
import sqlite3
import sys
from zoneinfo import ZoneInfo

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))

import evidence as ev
from contract import timestamp, validate
from history_store import check_private_db, check_ring

UTC = dt.timezone.utc
RULE = "daily-1"
STALE = dt.timedelta(minutes=30)


def refs(items):
    return {e["id"]: e["version"] for e in items}


def single(items, field):
    values = {e["data"][field] for e in items if field in e["data"]}
    return next(iter(values)) if len(values) == 1 else None


def meals(events):
    grouped = {}
    for e in events:
        if e["kind"] in ("observation", "statement", "measurement", "reference"):
            grouped.setdefault(e["data"]["meal"], []).append(e)
    result = {}
    for key, items in grouped.items():
        if all(e["kind"] == "reference" for e in items):
            continue
        said = [e for e in items if e["kind"] == "statement" and e["data"].get("intent", "ate") == "ate"]
        measures = [e for e in items if e["kind"] == "measurement"]
        meal = dict(basis=refs(items), vegetables=single(said, "vegetables"),
                    observed=[e["id"] for e in items if e["kind"] == "observation"],
                    caffeine_mg=None, writeback=False)
        for name, vessel, unit in (("rice", "bowl", "g"), ("tea", "cup", "ml")):
            values = []
            for e in said:
                d = e["data"]
                if name not in d:
                    continue
                matching = [r for r in items if r["kind"] == "reference" and
                            all(d.get(k) and d[k] == r["data"].get(k) for k in (vessel, "scene"))]
                amount = d.get("compare_"+unit, single(matching, "usual_"+unit))
                values.append(amount * d[name] if amount else None)
            actual = "actual_"+unit
            field = name+"_"+unit
            if any(actual in e["data"] for e in measures):
                value, method = single(measures, actual), "measured"
            else:
                value = values[0] if len(set(values)) == 1 else None
                method = "estimated"
            meal[field] = value
            meal[field+"_method"] = method if value is not None else "unknown"
        result[key] = meal
    return result


def water(events):
    """Compare independent views, never add snapshot, meal, assertion and sample together."""
    inputs = [e for e in events if e["kind"] in ("water", "water_summary", "water_record")]
    summaries = [e for e in inputs if e["kind"] == "water_summary"]
    summary = max(summaries, key=lambda e: timestamp(e["recorded"]), default=None)
    rows = sorted((e for e in inputs if e["kind"] == "water_record"), key=lambda e: e["data"]["start"])
    records = [dict(id=e["id"], **e["data"]) for e in rows]
    # Replayed identifiers are already unique. Coincident entries may represent a duplicate
    # from a different writer. Leave the subtotal unknown if their attribution is ambiguous.
    times = {(r["start"], r["end"]) for r in records}
    comparable = (len(times) == len(records) and not any(r["cross_day"] for r in records)
                  and len({e["zone"] for e in rows}) <= 1)
    total = math.fsum(r["value"] for r in records) if records and comparable else None
    reported = summary["data"].get("value") if summary else None
    comparison = "unknown"
    if total is not None and reported is not None and summary["zone"] == rows[0]["zone"]:
        comparison = "match" if math.isclose(total, reported, rel_tol=0, abs_tol=1e-6) else "different"
    result = dict(basis=refs(inputs), summary_ml=reported, history_ml=total, comparison=comparison,
                  summary_at=summary["recorded"] if summary else None,
                  partial=summary["data"]["partial"] if summary else None,
                  records=records, verified=[], estimates=[], statements=[])
    for e in inputs:
        if e["kind"] != "water":
            continue
        d = e["data"]
        group = {"estimated":"estimates", "self_report":"statements"}.get(d["evidence"], "verified")
        result[group].append(dict(id=e["id"], value=d["value"], evidence=d["evidence"], recorded=e["recorded"]))
    return result


def night_interval(e):
    """Return the clipped interval and whether this stage also crosses into the nap window."""
    start, end = timestamp(e["data"]["start"]), timestamp(e["data"]["end"])
    noon = dt.datetime.combine(dt.date.fromisoformat(e["day"]), dt.time(12), ZoneInfo(e["zone"])).astimezone(UTC)
    return start, min(end, noon), end > noon


def sleep(events):
    """Use the union of observed intervals. Exclude disagreements, never bridge gaps."""
    evidence = [e for e in events if e["kind"] in ("stage", "sleep_note")]
    intervals, naps, rest = [], [], []
    for e in evidence:
        d = e["data"]
        if e["kind"] == "sleep_note":
            if d.get("rest"):
                rest.append(tuple(map(timestamp, d["rest"])))
            if "nap_minutes" in d:
                naps.append(e["id"])
            continue
        start, end, nap = night_interval(e)
        if nap:
            naps.append(e["id"])
        if start < end:
            intervals.append((start, end, d["stage"]))
    times = sorted({t for a, b, _ in intervals for t in (a, b)})
    minutes = 0
    gaps = []
    for a, b in zip(times, times[1:]):
        stages = {s for x, y, s in intervals if x < b and a < y} - {"inBed"}
        if stages & {"core", "deep", "rem"}:
            stages.discard("asleep")
        if len(stages) != 1:
            gaps.append([a.isoformat(), b.isoformat()])
        elif "awake" not in stages:
            minutes += (b-a).total_seconds()/60
            rest.append((a, b))
    reported = [e for e in events if e["kind"] == "summary" and "sleep_night_window" in e["data"]]
    return dict(basis=refs(evidence+reported), naps=naps, observed_minutes=minutes or None,
                summary_minutes=single([dict(data=e["data"]["sleep_night_window"]) for e in reported], "value"),
                coverage="partial" if intervals else "unknown", gaps=gaps,
                notes=[e["id"] for e in evidence if e["kind"] == "sleep_note"]), rest


def activity(events, now):
    candidates = [e for e in events if e["kind"] in ("ring", "summary")]
    unknown = dict(basis=refs(candidates), goal=None, minutes=None, met=None, fresh=False,
                   sample=None, query=None, reason="missing_ring")
    if not candidates:
        return unknown
    newest = max(timestamp(e["recorded"]) for e in candidates)
    last = [e for e in candidates if timestamp(e["recorded"]) == newest]
    if len(last) != 1:
        return dict(unknown, reason="conflict")
    e = last[0]
    data = e["data"]
    ring = data if e["kind"] == "ring" else data.get("ring")
    if not ring:
        return unknown
    result = dict(unknown, minutes=ring["minutes"], goal=ring["goal"], query=e["recorded"],
                  zone=e["zone"], sample=data.get("sample"), reason="unverified")
    if data.get("conflict") or data.get("switched"):
        return dict(result, reason="conflict")
    # A day summary can cancel a walk. It cannot establish current watch association.
    if ring["minutes"] >= ring["goal"]:
        return dict(result, met=True, reason="goal_met")
    if e["kind"] == "summary":
        samples = [s for s in events if s["kind"] == "activity" and s["zone"] == e["zone"]]
        if samples:
            sample = max(samples, key=lambda s: timestamp(s["data"]["end"]))
            result.update(sample=sample["data"]["end"], basis=result["basis"] | refs([sample]))
        return result
    if not (data.get("verified") is True and data.get("complete") is True
            and data.get("watch") and data.get("sample")):
        return result
    if ev.local_day(newest, e["zone"]) > e["day"]:
        return dict(result, met=False, reason="closed")
    if not all(dt.timedelta() <= now-t <= STALE for t in (newest, timestamp(data["sample"]))):
        return dict(result, reason="stale")
    return dict(result, fresh=True, reason="open")


def decision(plan, ring, sleep_result, rest, limits, contact, now):
    d = plan["data"]
    basis = refs([plan]+limits)
    if d["topic"] == "walk":
        basis.update(ring["basis"])
    basis.update(sleep_result["basis"])

    def state(status, reason, **fields):
        return dict(state=status, reason=reason, basis=basis, **fields)

    if contact and contact["action"] == plan["id"]:
        return state("reserved", contact["delivery"])
    if d["topic"] == "walk" and ring["met"] is True and ring["zone"] == plan["zone"]:
        return state("cancelled", "goal_met")
    if contact:
        return state("silent", "daily_limit")
    local = ev.local_day(now, plan["zone"])
    if local != plan["day"]:
        return state("silent", "expired" if local > plan["day"] else "future")
    for key in ("paused", "discomfort", "refused", "quiet", "conflict", "answered"):
        if any(e["data"].get(key) for e in limits):
            return state("silent", key)
    if d.get("enabled") is not True:
        return state("silent", "disabled")
    collided = False
    for start, end in d["windows"]:
        a, b = timestamp(start), timestamp(end)
        if any(a < y and x < b for x, y in rest):
            collided = True
            continue
        if now >= b:
            continue
        if now < a:
            return state("rescheduled" if collided else "planned", "rest" if collided else "waiting",
                         start=start, end=end)
        if d["topic"] == "walk":
            if not ring["fresh"]:
                return state("silent", ring["reason"])
            if ring["zone"] != plan["zone"]:
                return state("silent", "zone")
        return state("eligible", "opportunity", start=start, end=end)
    return state("silent", "rest" if collided else "expired")


def confirm(db, e, now):
    data = e["data"]
    proposal = ev.latest(db, data["proposal"])
    latest = db.execute("SELECT MAX(version),MAX(starts) FROM goals").fetchone()
    if (not proposal or proposal.get("void") or proposal["kind"] != "proposal"
            or data.get("accepted") is not True or data.get("expected") != (latest[0] or 0)
            or proposal["version"] != data["version"] or proposal["zone"] != e["zone"]
            or timestamp(e["recorded"]) < timestamp(proposal["recorded"])):
        return
    option = proposal["data"]
    starts = dt.date.fromisoformat(option["starts"]).isoformat()
    if (starts <= max(latest[1] or "", ev.local_day(now, e["zone"]))
            or now >= timestamp(option["expires"])):
        return
    db.execute("INSERT OR IGNORE INTO goals VALUES(?,?,?,?,?)",
               (data["expected"]+1, proposal["id"], starts, option["target"], now.isoformat()))


def local_contact(db, day, zone, now):
    # A change of time zone must not release another slot on either local day.
    near = dt.date.fromisoformat(day)
    radius = dt.timedelta(days=2)
    for row in db.execute("SELECT * FROM contacts WHERE day BETWEEN ? AND ?",
                          ((near-radius).isoformat(), (near+radius).isoformat())):
        previous = ev.latest(db, row["action"])
        if (row["day"] == day or ev.local_day(timestamp(row["reserved"]), zone) == day
                or ev.local_day(now, previous["zone"]) == row["day"]):
            return row
    return None


def evaluate(db, day, now):
    heads = {e["id"]: e for e in ev.versions(db, day)}
    items = [e for e in heads.values() if not e.get("void")]
    limits = [e for e in items if e["kind"] == "limits"]
    goal = db.execute("SELECT version FROM goals WHERE starts<=? ORDER BY version DESC LIMIT 1", (day,)).fetchone()
    ring = activity(items, now)
    night, rest = sleep(items)
    food = meals(items)
    results = dict(goal=dict(effective=goal[0] if goal else None), activity=ring, sleep=night, meal=dict(meals=food))
    # Early releases allowed arbitrary action IDs, including "water".
    water_key = "@water" if "water" in heads and heads["water"]["kind"] == "plan" else "water"
    # A withdrawal must clear a previous amount, but absence alone is not a new decision.
    if any(e["kind"] in ("water", "water_summary", "water_record") for e in heads.values()):
        results[water_key] = water(items)
    for e in items:
        if e["kind"] == "plan":
            contact = local_contact(db, day, e["zone"], now)
            results[e["id"]] = decision(e, ring, night, rest, limits, contact, now)
    if heads and all(ev.local_day(now, e["zone"]) > day for e in heads.values()):
        results["review"] = dict(basis=refs(heads.values()), goal_met=ring["met"], execution=None,
                                 sleep_minutes=night["observed_minutes"], meals=food,
                                 follow_up="await_evidence", goal_version=results["goal"]["effective"])
        if water_key in results:
            results["review"]["water"] = results[water_key]
    for topic, result in results.items():
        ev.record(db, day, topic, now, dict(result, rule=RULE))
    return results


def check_clock(now):
    if now.utcoffset() != dt.timedelta():
        raise ValueError("expected UTC")


def apply(home, event, now):
    check_clock(now)
    with ev.store(home) as db:
        receipt = ev.append(db, event, now)
        if receipt["status"] == "accepted":
            if event["kind"] == "plan" and event.get("void"):
                ev.record(db, event["day"], event["id"], now, dict(state="withdrawn", rule=RULE, basis=refs([event])))
            if event["kind"] == "confirmation":
                confirm(db, event, now)
            evaluate(db, event["day"], now)
        return receipt


def query(home, day):
    with ev.store(home, read=True) as db:
        history = ev.timeline(db, day)
        return dict(day=day, evidence=ev.versions(db, day), timeline=history,
                    current={r["topic"]: r for r in history},
                    contacts=[dict(r) for r in db.execute("SELECT * FROM contacts WHERE day=?", (day,))],
                    goals=[dict(r) for r in db.execute("SELECT * FROM goals ORDER BY version")])


def reserve(home, day, action, channel, now):
    """Consume the shared slot before any transport. An unknown receipt blocks retries."""
    check_clock(now)
    with ev.store(home) as db:
        _, changed = collect(home, db, now)
        for affected in changed - {day}:
            evaluate(db, affected, now)
        result = evaluate(db, day, now).get(action, {})
        if result.get("state") != "eligible":
            return False
        db.execute("INSERT INTO contacts VALUES(?,?,?,?,?)", (day, action, channel, now.isoformat(), "unknown"))
        evaluate(db, day, now)
        return True


def delivered(home, day, action, now):
    check_clock(now)
    with ev.store(home) as db:
        changed = db.execute("UPDATE contacts SET delivery='delivered' WHERE day=? AND action=? AND delivery='unknown'",
                             (day, action)).rowcount
        if changed:
            evaluate(db, day, now)
        return bool(changed)


def collect_water(reader, db, now, zone, days, save):
    """Read only authorized snapshot days or the recent window for a standalone history file."""
    # Older history databases have no provenance join. Never infer measurement from device type.
    origins = "origin" in {r[1] for r in reader.execute("PRAGMA table_info(samples)")}
    if origins and reader.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='origins'").fetchone():
        sql = "SELECT s.*,o.evidence FROM samples s LEFT JOIN origins o ON s.origin=o.id"
    else:
        sql = "SELECT s.*,NULL AS evidence FROM samples s"
    lower = (now-dt.timedelta(days=3)).timestamp()
    if days:
        lower = dt.datetime.combine(dt.date.fromisoformat(min(days)), dt.time(), ZoneInfo(zone)).timestamp()
        lower -= 2*86400  # Include samples with a different recorded offset, filter by local day below.
    # Keep both branches sargable on (kind,removed,begin), including old withdrawals.
    sql = (sql + " WHERE s.kind='dietary_water' AND s.removed=0 AND s.begin BETWEEN ?1 AND ?2 AND s.finish BETWEEN ?1 AND ?2"
           + " UNION ALL " + sql + " WHERE s.kind='dietary_water' AND s.removed=1")
    for row in reader.execute(sql, (lower, now.timestamp())):
        key = "@history/dietary_water/"+row["uid"]
        old = ev.latest(db, key)
        if row["removed"]:
            if old and not old.get("void"):
                save(key, old["day"], old["zone"], "history", "water_record", now, {}, True)
            continue
        tz = old["zone"] if old else (row["zone"] or zone)
        if not tz or row["unit"] != "ml" or row["amount"] <= 0:
            continue
        start, end = (dt.datetime.fromtimestamp(row[k], UTC) for k in ("begin", "finish"))
        day = ev.local_day(start, tz)
        if days and day not in days:
            continue
        meta = json.loads(row["evidence"]) if row["evidence"] else {}
        data = dict(start=start.isoformat(), end=end.isoformat(), app=row["source"], device=row["device"],
                    manual=meta.get("manual"), writer=meta.get("writer"), metric="dietary_water",
                    zone_origin="sample" if row["zone"] else "snapshot", value=row["amount"], unit="ml",
                    cross_day=ev.local_day(end, tz) != day)
        save(key, day, tz, "history", "water_record", end, data)


def collect(home, db, now):
    """Read the paired files without changing either. No synthetic fallback in the worker."""
    changed = set()
    count = 0

    def save(key, day, zone, source, kind, recorded, data, void=False):
        nonlocal count
        old = ev.latest(db, key)
        if old:
            if (old.get("void") or timestamp(old["recorded"]) > recorded
                    or (not void and old["data"] == data)):
                return
            if kind in ("summary", "water_summary") and timestamp(old["recorded"]) == recorded:
                raise ValueError("conflicting snapshot")
        elif void:
            return
        e = dict(id=key, day=day, zone=zone, source=source, person="owner", kind=kind,
                 recorded=recorded.isoformat(), data=data, void=void, version=1 if not old else old["version"]+1)
        if ev.append(db, e, now, internal=True)["status"] != "accepted":
            raise ValueError("local evidence conflict")
        count += int(bool(data) and (kind != "water_summary" or data.get("state") == "observed"))
        changed.add(day)

    snapshot = home / "snapshot.json"
    zone = None
    water_days = set()
    if snapshot.exists() or snapshot.is_symlink():
        check_private_db(snapshot)
        packet = validate(json.loads(snapshot.read_bytes()))
        generated = timestamp(packet["generatedAt"])
        zone = packet["timeZone"]
        if generated > now:
            raise ValueError("future snapshot")
        # Packet order and sample freshness are separate. Even a no-change packet
        # prevents an older payload from rolling back the next decision.
        db.execute("CREATE TABLE IF NOT EXISTS snapshot_clock (id INTEGER PRIMARY KEY, generated TEXT)")
        prior = db.execute("SELECT generated FROM snapshot_clock WHERE id=1").fetchone()
        if prior and generated < timestamp(prior[0]):
            zone = None
        elif not prior or generated > timestamp(prior[0]):
            db.execute("INSERT OR REPLACE INTO snapshot_clock VALUES(1,?)", (generated.isoformat(),))
        for row in (packet["days"] if zone else []):
            check_ring(row)
            day = row["date"]
            water_days.add(day)
            # A separate key allows a same-timestamp .2 packet to fill in water on upgrade.
            key = "@water-summary/"+zone+"/"+day
            reading = row["metrics"].get("dietary_water", {})
            if reading.get("state") == "observed" or ev.latest(db, key):
                save(key, day, zone, "snapshot", "water_summary", generated,
                     dict(reading, partial=row["partial"]))
            key = "@snapshot/"+zone+"/"+day
            data = {k: row[k] for k in ("ring", "hikingMinutes") if k in row}
            for k in ("sleep_night_window", "sleep_nap_window", "exercise_minutes"):
                if row["metrics"].get(k, {}).get("state") == "observed":
                    data[k] = row["metrics"][k]
            if data or ev.latest(db, key):
                save(key, day, zone, "snapshot", "summary", generated, data)

    history = home / "history.sqlite3"
    if history.exists() or history.is_symlink():
        check_private_db(history)
        stage_names = {0:"inBed", 1:"asleep", 2:"awake", 3:"core", 4:"deep", 5:"rem"}
        cutoff = (now-dt.timedelta(days=3)).timestamp()
        with closing(sqlite3.connect(history.resolve().as_uri()+"?mode=ro", uri=True, timeout=15)) as reader:
            reader.row_factory = sqlite3.Row
            reader.execute("BEGIN")
            if zone or not snapshot.exists():
                collect_water(reader, db, now, zone, water_days, save)
            rows = reader.execute("""SELECT * FROM samples WHERE device='AppleWatch'
                                   AND kind IN ('sleep','exercise_minutes','workout','active_energy')
                                   AND finish BETWEEN ? AND ?""", (cutoff, now.timestamp()))
            for row in rows:
                key = "@history/"+row["kind"]+"/"+row["uid"]
                old = ev.latest(db, key)
                if row["removed"]:
                    if old and not old.get("void"):
                        save(key, old["day"], old["zone"], "history", old["kind"], now, {}, True)
                    continue
                if old or not row["source"].strip():
                    continue
                tz = row["zone"] or zone
                if not tz:
                    continue
                start, end = (dt.datetime.fromtimestamp(row[k], UTC) for k in ("begin", "finish"))
                data = dict(start=start.isoformat(), end=end.isoformat(), app=row["source"],
                            device=row["device"], metric=row["kind"], zone_origin="sample" if row["zone"] else "snapshot")
                if row["kind"] == "sleep":
                    if start >= end or row["amount"] not in stage_names or row["unit"] != "category":
                        continue
                    data["stage"] = stage_names[row["amount"]]
                    save(key, ev.local_day(start, tz, night=True), tz, "history", "stage", end, data)
                elif row["amount"] > 0:
                    save(key, ev.local_day(end, tz), tz, "history", "activity", end, data)
    return count, changed


def tick(home: Path, now: dt.datetime) -> dict:
    check_clock(now)
    with ev.store(home) as db:
        ingested, changed = collect(home, db, now)
        # Also revisit missed midnights after downtime. Reviewed days sleep until a correction arrives.
        days = db.execute("""SELECT DISTINCT day FROM evidence
                           EXCEPT SELECT day FROM decisions WHERE topic='review'""")
        pending = 0
        for day in sorted(changed | {r[0] for r in days}):
            result = evaluate(db, day, now)
            pending += sum(r.get("state") in ("eligible", "planned", "rescheduled") for r in result.values())
        return dict(pending=pending, ingested=ingested)


def replay(home: Path) -> dict:
    """Exercise the same event and read paths in an explicitly empty private directory."""
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    if home.is_symlink() or any(home.iterdir()):
        raise ValueError("replay requires an empty private directory")
    check_private_db(home/"daily.sqlite3")
    (home/"synthetic-only").touch(mode=0o600, exist_ok=False)
    day = "2026-01-03"
    def at(time):
        return timestamp(day+"T"+time+"Z")

    def emit(time, kind, key, data, source="owner", version=1):
        now = at(time)
        e = dict(day=day, zone="UTC", id=key, version=version, kind=kind, source=source,
                 person="owner", recorded=now.isoformat(), data=data, synthetic=True)
        if apply(home, e, now)["status"] != "accepted":
            raise RuntimeError("unexpected fixture conflict")
        return query(home, day)["current"]

    emit("07:00", "plan", "walk", dict(topic="walk", enabled=True, windows=[
        [at("07:15").isoformat(), at("07:45").isoformat()],
        [at("18:00").isoformat(), at("18:30").isoformat()]]))
    before = emit("07:01", "sleep_note", "wake", dict(awakenings_reported=1))
    emit("07:48", "stage", "first", dict(stage="deep", start="2026-01-02T23:00Z", end="2026-01-03T00:30Z"), "watch")
    late = emit("07:49", "stage", "second", dict(stage="core", start=at("06:30").isoformat(),
                                                end=at("07:30").isoformat()), "watch")
    observed = emit("12:00", "observation", "photo", dict(meal="lunch", seen=["vegetables", "rice"]), "photo")
    emit("12:02", "reference", "home", dict(meal="lunch", scene="home", bowl="b", cup="mug",
                                              usual_ml=200, capacity_ml=250, usual_g=180))
    said = dict(meal="lunch", scene="home", bowl="b", cup="mug", tea=.5, rice=.5, vegetables=True)
    estimate = emit("14:00", "statement", "lunch-note", said)
    revised = emit("14:30", "statement", "lunch-note", dict(said, cup="other"), version=2)
    for version, time, minutes in ((1, "17:40", 32), (2, "17:58", 40)):
        emit(time, "ring", "watch-ring", dict(goal=40, minutes=minutes, watch="synthetic",
             verified=True, complete=True, sample=at(time).isoformat(), hikingMinutes=20), "watch", version)
    reserved = reserve(home, day, "walk", "phone", at("18:00"))
    tick(home, timestamp("2026-01-04T08:00Z"))
    saved = query(home, day)
    final = saved["current"]
    checks = dict(
        missing_before=before["sleep"]["observed_minutes"] is None,
        late_sleep=late["sleep"]["observed_minutes"] == 150 and len(late["sleep"]["gaps"]) == 1,
        rest=late["walk"]["state"] == "rescheduled",
        observation=observed["meal"]["meals"]["lunch"]["vegetables"] is None,
        portion=estimate["meal"]["meals"]["lunch"]["tea_ml"] == 100,
        correction=revised["meal"]["meals"]["lunch"]["tea_ml"] is None
                   and revised["meal"]["meals"]["lunch"]["rice_g"] == 90,
        cancellation=final["walk"]["state"] == "cancelled" and not reserved and not saved["contacts"],
        reviewed=final["review"]["goal_met"] is True and final["review"]["execution"] is None
                 and final["review"]["sleep_minutes"] == 150 and len(final["review"]["meals"]) == 1)
    if not all(checks.values()):
        raise RuntimeError("synthetic acceptance failed")
    return dict(passed=True, synthetic=True, day=day, checks=checks, sent=len(saved["contacts"]))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("tick", "apply", "query", "reserve", "delivered", "replay"))
    parser.add_argument("--home", required=True, type=Path)
    parser.add_argument("--day")
    parser.add_argument("--now", type=timestamp)
    parser.add_argument("--action")
    parser.add_argument("--channel")
    args = parser.parse_args()
    now = args.now or dt.datetime.now(UTC)
    home, op = args.home, args.operation
    if op in ("query", "reserve", "delivered") and not args.day:
        parser.error("--day required")
    if op in ("reserve", "delivered") and not args.action:
        parser.error("--action required")
    if op == "reserve" and not args.channel:
        parser.error("--channel required")
    operations = dict(tick=lambda: tick(home, now), apply=lambda: apply(home, json.load(sys.stdin), now),
                      query=lambda: query(home, args.day), replay=lambda: replay(home),
                      reserve=lambda: reserve(home, args.day, args.action, args.channel, now),
                      delivered=lambda: delivered(home, args.day, args.action, now))
    try:
        result = operations[op]()
    except (ValueError, KeyError, TypeError, OSError, sqlite3.Error, RuntimeError) as error:
        parser.exit(2, "daily operation failed ("+type(error).__name__+")\n")
    print(ev.encode(result))


if __name__ == "__main__":
    main()

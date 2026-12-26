"""Run old → new → old → new binaries over one temporary synthetic store, without root."""
import argparse
import contextlib
import datetime as dt
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "packaging/release"))
from verify import verify, require

PYTHON = [sys.executable, "-I", "-B"]


def seed(app, home):
    def daily(action, *args, payload=None):
        result = subprocess.check_output(PYTHON + [app / "daily.py", action, "--home", home, *args],
                                         input=json.dumps(payload).encode(), timeout=10)
        return json.loads(result)

    require(daily("replay")["passed"], "Replay failed")
    # Stay far from local midnight regardless of the operator's time zone.
    now = dt.datetime.now(dt.timezone.utc)
    zone = "UTC" if now.hour < 12 else "Etc/GMT+12"
    local = now.astimezone(ZoneInfo(zone)).date()

    def apply(when, name, kind, data):
        event = dict(synthetic=True, person="owner", zone=zone, source="owner", kind=kind, data=data,
                     day=when.astimezone(ZoneInfo(zone)).date().isoformat(), recorded=when.isoformat(),
                     id=name, version=1)
        require(daily("apply", "--now", when.isoformat(), payload=event)["status"] == "accepted",
                "Synthetic event did not commit")

    def plan(when, name, start, end):
        apply(when, name, "plan", dict(topic="question", enabled=True,
              windows=[[(when + dt.timedelta(minutes=m)).isoformat() for m in (start, end)]]))

    previous = now - dt.timedelta(days=4)
    previous_day = (local - dt.timedelta(days=4)).isoformat()
    plan(previous, "reserved-slot", 0, 60)
    require(daily("reserve", "--day", previous_day, "--action", "reserved-slot", "--channel", "synthetic",
                  "--now", previous.isoformat()), "Missing outstanding receipt")
    apply(now, "future-goal", "proposal", dict(starts=(local + dt.timedelta(days=1)).isoformat(),
          target="synthetic", expires=(now + dt.timedelta(minutes=30)).isoformat()))
    apply(now, "confirm-goal", "confirmation", dict(proposal="future-goal", accepted=True, expected=0, version=1))
    plan(now, "later", 180, 240)


def run_once(app, home, version):
    proc = subprocess.Popen(PYTHON + [app / "runtime.py", "--drill", "--home", home, "--port", "0"],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    with proc:
        try:
            require(version.encode() in proc.stdout.readline(), "Version mismatch")
            for _ in range(50):
                status = json.loads(subprocess.check_output(
                    PYTHON + [app / "runtime.py", "--home", home, "--action", "status"], timeout=5))
                if status.get("version") == version and status.get("mode") == "running":
                    break
                time.sleep(.1)
            else:
                raise ValueError("Worker did not complete")
            require(status["pending"] == 1, "Pending task mismatch")
        finally:
            proc.terminate()
            proc.wait(timeout=10)
        require(proc.returncode == 0 and not proc.stderr.read(), "Unexpected service exit")


def offline_once(app, home, version):
    """Verify the data path alone on a machine without permission to bind sockets."""
    code = """
import datetime as dt
import json
from pathlib import Path
import sys

def offline(event, args):
    if event.startswith("socket."):
        raise RuntimeError("Offline checks cannot access sockets")

sys.addaudithook(offline)
app = Path(sys.argv[1])
sys.path.insert(0, str(app))
import daily
import runtime
if json.loads((app / "release.json").read_bytes())["version"] != sys.argv[3]:
    raise ValueError("Version mismatch")
home = runtime.open_home(Path(sys.argv[2]), "Asia/Shanghai")
if daily.tick(home, dt.datetime.now(dt.timezone.utc))["pending"] != 1:
    raise ValueError("Pending task mismatch")
"""
    subprocess.run(PYTHON + ["-c", code, app, home, version], check=True, timeout=30)


def seed_checkins(app, home):
    """One synthetic report and a correction must survive old binaries ignoring the file."""
    code = """
from pathlib import Path
import sys
from uuid import uuid4
sys.path.insert(0, sys.argv[1])
import checkins
home = Path(sys.argv[2])
item = dict(id=str(uuid4()), revision=1, source="voice", timeZone="Asia/Shanghai",
            recordedAt="2026-01-03T02:00:00Z", text="合成记录")
checkins.store(home, item)
checkins.store(home, dict(item, revision=2, source="text", text="合成更正"))
if [note["revision"] for note in checkins.current(home)] != [2]:
    raise ValueError("Missing latest version")
"""
    subprocess.run(PYTHON + ["-c", code, app, home], check=True, timeout=10)


def records(home):
    result = {}
    stores = [("daily", ("goals", "contacts", "evidence", "decisions")),
              ("history", ("progress", "samples"))]
    if (home / "checkins.sqlite3").exists():
        stores.append(("checkins", ("checkins",)))
    for base, names in stores:
        uri = (home / (base + ".sqlite3")).as_uri() + "?mode=ro"
        with contextlib.closing(sqlite3.connect(uri, uri=True)) as db:
            require(db.execute("PRAGMA quick_check").fetchone() == ("ok",), "SQLite check failed")
            for name in names:
                result[name] = db.execute("SELECT * FROM " + name + " ORDER BY rowid").fetchall()
    require(len(result["goals"]) == 1 and result["goals"][0][0] == 1, "Goal missing")
    require(len(result["contacts"]) == 1 and result["contacts"][0][-1] == "unknown", "Receipt changed")
    require(len(result["samples"]) == 1, "History missing")
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("old", type=Path)
    parser.add_argument("old_sha256")
    parser.add_argument("new", type=Path)
    parser.add_argument("new_sha256")
    parser.add_argument("--offline", action="store_true", help="Exercise storage and daily work only")
    args = parser.parse_args()
    run = offline_once if args.offline else run_once
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        home = root / "synthetic"
        versions = []
        for label, path, sha in (("old", args.old, args.old_sha256), ("new", args.new, args.new_sha256)):
            metadata = verify(path, sha, root / label)
            require(metadata["profile"] == "daily", "Daily package required")
            versions.append((root / label / "usr/lib/hygionto", metadata["version"]))
        old, new = versions
        require(old[1] != new[1], "Expected two different versions")
        seed(old[0], home)
        run(old[0], home, old[1])
        with contextlib.closing(sqlite3.connect(home / "history.sqlite3")) as db, db:
            db.execute("INSERT INTO samples(kind,uid,begin,finish,amount,unit,source,device)"
                       " VALUES('steps','synthetic',1000,1200,1,'steps','synthetic','Unknown')")
            db.execute("INSERT INTO progress VALUES('steps','synthetic',1)")
        reference = records(home)
        for step, (app, version) in enumerate((new, old, new)):
            run(app, home, version)
            require(records(home) == reference, "Unexpected data change")
            if step == 0 and (app / "checkins.py").is_file():
                seed_checkins(app, home)
                reference["checkins"] = records(home)["checkins"]
                require(len(reference["checkins"]) == 2, "Missing report revision")
        print(json.dumps(dict(versions=[item[1] for item in (old, new, old, new)], pending=1,
                              offline=args.offline, synthetic=True, preserved={k: len(v) for k, v in reference.items()})))


if __name__ == "__main__":
    main()

"""Single-owner Ubuntu service. Only the three coarse probes and status page use HTTP."""
import argparse
import contextlib
import datetime as dt
import fcntl
from http.server import ThreadingHTTPServer
import json
import os
from pathlib import Path
import signal
import sqlite3
import sys
import threading
from zoneinfo import ZoneInfo

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))

import history_store
import receipts
from operations import pause_requested, private_receiver, read_status, set_paused
from probes import check_home, handler, ready, State
from receiver import LOCK, atomic_save

DEFAULT_HOME = Path("/var/lib/hygionto")


def open_home(home, zone):
    ZoneInfo(zone)
    home.mkdir(mode=0o700, exist_ok=True)
    check_home(home)
    marker = home / "history.initialized"
    if marker.exists() and not (home / "history.sqlite3").is_file():
        raise ValueError("Expected existing history store")
    with history_store.database(home) as db:
        db.execute("SELECT origin FROM samples LIMIT 0")
        db.execute("CREATE INDEX IF NOT EXISTS samples_kind_finish ON samples(kind,finish)")
        db.execute("CREATE INDEX IF NOT EXISTS samples_kind_removed_begin ON samples(kind,removed,begin)")
    if not marker.exists():
        atomic_save(marker, b"1")
    return home


def sample_check(home, now):
    """Development sample only. Exercise the real database, without generating evidence."""
    path = home / "history.sqlite3"
    with contextlib.closing(sqlite3.connect(path.absolute().as_uri() + "?mode=ro",
                                            uri=True, timeout=1)) as db:
        db.execute("SELECT complete FROM progress LIMIT 1").fetchone()
    return {"pending": 0}


class Service:
    def __init__(self, home, port, tick, version, *, interval=30, drill=False, require_daily=False,
                 receiver=False, analysis=False, analysis_interval=120):
        self.home = home
        self.tick = tick
        self.version = version
        self.interval = interval
        self.drill = drill
        self.require_daily = require_daily
        self.receiver = receiver
        self.daily_initialized = (home / "daily.initialized").exists()
        self.state = State()
        self.stop = threading.Event()
        self.server = ThreadingHTTPServer(("127.0.0.1", port),
                                          handler(home, self.state, version, require_daily))
        self.port = self.server.server_port
        self.server_thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.worker = threading.Thread(target=self.run, daemon=True)
        self.analysis_interval = analysis_interval
        self.analysis_worker = (threading.Thread(target=self.run_analysis, daemon=True, name="analysis")
                                if analysis and not drill else None)

    def __enter__(self):
        self.server_thread.start()
        self.worker.start()
        if self.analysis_worker:
            self.analysis_worker.start()
        return self

    def __exit__(self, *_):
        self.stop.set()
        self.server.shutdown()
        self.server.server_close()
        self.server_thread.join()
        self.worker.join(timeout=15)
        if self.analysis_worker:
            self.analysis_worker.join(timeout=1)

    def run_analysis(self):
        # Optional, single-flight job. Never acquire the receipt lock, delay startup,
        # expose provider errors or promote model activity to a device heartbeat.
        while not self.stop.is_set():
            try:
                check_home(self.home)
                if not pause_requested(self.home):
                    from insights import refresh
                    refresh(self.home, dt.datetime.now(dt.timezone.utc))
            except Exception:
                pass  # Read-only views retain the timestamp of the last usable analysis.
            self.stop.wait(self.analysis_interval)

    def cycle(self):
        if self.drill and (self.home / "drill.stall").exists():
            return
        error = None
        try:
            if not ready(self.home, self.require_daily and self.daily_initialized):
                raise RuntimeError("Storage unavailable")
            paused = pause_requested(self.home)
            if paused:
                pending = None
            else:
                result = self.tick(self.home, dt.datetime.now(dt.timezone.utc))
                pending = result["pending"]
                if type(pending) is not int or pending < 0:
                    raise ValueError("Invalid task count")
                if self.receiver:
                    with LOCK:
                        receipts.reconcile(self.home)
                if self.require_daily and not self.daily_initialized:
                    if not ready(self.home, True):
                        raise RuntimeError("Daily store unavailable")
                    atomic_save(self.home / "daily.initialized", b"1")
                    self.daily_initialized = True
            self.state.success(pending, paused)
        except Exception:
            # Retry on the next cycle. Never copy an exception, data value or credential to a log.
            self.state.failure()
            error = "task" if ready(self.home, self.require_daily) else "storage"
        proof = dict(version=self.version, mode=self.state.mode, pending=self.state.pending,
                     lastCompleted=self.state.completed, error=error,
                     checkedAt=dt.datetime.now(dt.timezone.utc).isoformat(), receiver=self.receiver)
        try:
            atomic_save(self.home / "operations.json", json.dumps(proof).encode())
        except OSError:
            self.state.failure()

    def run(self):
        while not self.stop.is_set():
            self.cycle()
            self.stop.wait(self.interval)


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser()
    parser.add_argument("--home", type=Path, default=DEFAULT_HOME)
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--zone", default="Asia/Shanghai")
    parser.add_argument("--drill", action="store_true", help="Use only with a new synthetic home")
    parser.add_argument("--receiver", action="store_true", help="Enable preconfigured HTTPS receiver")
    parser.add_argument("--action", choices=["status", "pause", "resume", "receipts"])
    parser.add_argument("--limit", type=int, default=20, help="Most recent receipts, 1 to 500")
    args = parser.parse_args()
    home = args.home.absolute()
    if args.action == "receipts":
        check_home(home)
        print(json.dumps(receipts.recent(home, args.limit), sort_keys=True))
        return
    if args.action:
        proof = read_status(home) if args.action == "status" else set_paused(home, args.action == "pause")
        print(json.dumps(proof, sort_keys=True))
        return
    if args.drill:
        if args.receiver:
            parser.error("No phone receiver in a synthetic drill")
        if home.resolve() == DEFAULT_HOME or (home.exists() and any(home.iterdir())
                and not any((home / name).is_file() for name in ("drill.enabled", "synthetic-only"))):
            parser.error("Choose a new, empty drill directory")
    if not args.drill and any((home / name).exists() for name in ("drill.enabled", "synthetic-only")):
        parser.error("Drill directory cannot be used for normal operation")
    manifest = json.loads(Path(__file__).with_name("release.json").read_bytes())
    if manifest.get("profile") not in ("daily", "sample"):
        raise ValueError("Unknown package profile")
    full = manifest["profile"] == "daily"
    if full:
        from daily import tick
    else:
        tick = sample_check
    home.mkdir(mode=0o700, exist_ok=True)
    check_home(home)
    descriptor = os.open(home / "service.lock", os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        open_home(home, args.zone)
        if args.drill:
            (home / "drill.enabled").touch(mode=0o600)
        service = Service(home, args.port, tick, manifest["version"], drill=args.drill,
                          interval=1 if args.drill else 30, require_daily=full, receiver=args.receiver,
                          analysis=full and "insights" in manifest.get("features", []))
        signal.signal(signal.SIGTERM, lambda *_: service.stop.set())
        signal.signal(signal.SIGINT, lambda *_: service.stop.set())
        transport = private_receiver(home, args.zone) if args.receiver else contextlib.nullcontext()
        with transport, service:
            print(f'HygiOnto {service.version} {manifest["profile"]} 127.0.0.1:{service.port}', flush=True)
            service.stop.wait()


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        sys.exit("HygiOnto startup failed: " + type(exc).__name__)

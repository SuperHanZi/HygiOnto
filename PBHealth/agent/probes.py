"""Read-only loopback probes. A request never advances the worker clock."""
import contextlib
import datetime as dt
import html
from http.server import BaseHTTPRequestHandler
import os
import sqlite3
import threading
import time

from history_store import check_private_db


def check_home(home):
    if home.is_symlink() or not home.is_dir():
        raise ValueError("Invalid service directory")
    info = home.stat()
    if info.st_uid != os.getuid() or info.st_mode & 0o777 != 0o700:
        raise ValueError("Service directory must be owned by this user and mode 0700")


def ready(home, daily=False):
    try:
        check_home(home)
        for name, query in [("history.sqlite3", "SELECT origin FROM samples LIMIT 0"),
                            ("daily.sqlite3", "SELECT id,version FROM evidence LIMIT 0")]:
            if name == "daily.sqlite3" and not daily:
                continue
            path = home / name
            check_private_db(path)
            if path.stat().st_mode & 0o600 != 0o600 or not os.access(path, os.R_OK | os.W_OK):
                return False
            with contextlib.closing(sqlite3.connect(path.absolute().as_uri() + "?mode=ro",
                                                    timeout=.5, uri=True)) as db:
                db.execute(query).fetchone()
                if name == "daily.sqlite3" and db.execute("PRAGMA user_version").fetchone() != (1,):
                    return False
        return True
    except (OSError, ValueError, sqlite3.Error):
        return False


class State:
    def __init__(self):
        self.lock = threading.Lock()
        self.heartbeat = None
        self.completed = None
        self.pending = None
        self.mode = "starting"

    def success(self, pending, paused):
        with self.lock:
            self.heartbeat = time.monotonic()
            self.mode = "paused" if paused else "running"
            if not paused:
                self.pending = pending
                self.completed = dt.datetime.now(dt.timezone.utc).isoformat()

    def failure(self):
        with self.lock:
            self.mode = "failed"

    def working(self):
        with self.lock:
            return (self.mode in ("running", "paused") and self.heartbeat is not None
                    and 0 <= time.monotonic() - self.heartbeat <= 90)


def handler(home, state, version, require_daily):
    class Probe(BaseHTTPRequestHandler):
        server_version = "HygiOnto"
        sys_version = ""

        def log_message(self, *args):
            pass

        def setup(self):
            super().setup()
            self.connection.settimeout(5)

        def reply(self, code, body, mime="text/plain"):
            self.send_response(code)
            self.send_header("Content-Type", mime + "; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Security-Policy", "default-src 'none'; frame-ancestors 'none'")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            self.reply(405, b"GET only\n")

        do_DELETE = do_PUT = do_PATCH = do_POST

        def do_GET(self):
            if self.path == "/":
                database = "就绪" if ready(home, require_daily) else "不可用"
                worker = state.mode if state.working() else "unavailable"
                page = (f'<!doctype html><html lang="zh"><meta charset=utf-8>'
                        f'<meta name=viewport content="width=device-width,initial-scale=1">'
                        f'<title>三康 Hub · 运行状态</title><h1>三康 Hub · {html.escape(version)}</h1>'
                        f'<p>服务在线　数据库{database}　任务 {worker}</p>'
                        '<p>仅显示主机状态。手机数据覆盖须另行核对。</p></html>')
                return self.reply(200, page.encode(), "text/html")
            if self.path == "/healthz":
                ok = True
            elif self.path == "/readyz":
                ok = ready(home, require_daily)
            elif self.path == "/workerz":
                ok = state.working()
            else:
                return self.reply(404, b"not found\n")
            self.reply(200 if ok else 503, b"ok\n" if ok else b"unavailable\n")
    return Probe

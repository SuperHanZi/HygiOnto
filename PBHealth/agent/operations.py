"""Owner-only operation controls and an explicitly configured private TLS receiver."""
import base64
import contextlib
import datetime as dt
import hmac
import ipaddress
from http.server import ThreadingHTTPServer
import json
import math
import os
import re
import ssl
import stat
import threading
import time
from zoneinfo import ZoneInfo

import checkins
import voice_store
from contract import timestamp, validate
from probes import check_home
from receiver import atomic_save, make_handler
from receipts import journal, record


def private_file(path):
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
            or info.st_nlink != 1 or info.st_mode & 0o077):
        raise ValueError("Expected a private regular file")
    return path


def set_paused(home, flag):
    check_home(home)
    if type(flag) is not bool:
        raise ValueError("Expected a boolean")
    # A durable desired state is distinct from the running worker's acknowledgment.
    atomic_save(home / "operator-mode", b"paused" if flag else b"running")
    return {"requested": "paused" if flag else "running"}


def pause_requested(home):
    path = home / "operator-mode"
    if not path.exists() and not path.is_symlink():
        return False
    mode = private_file(path).read_bytes()
    if mode not in (b"paused", b"running"):
        raise ValueError("Unknown operator mode")
    return mode == b"paused"


def record_inbound(home):
    atomic_save(home / "last-received", dt.datetime.now(dt.timezone.utc).isoformat().encode())


def read_status(home):
    check_home(home)
    result = dict(requested="paused" if pause_requested(home) else "running",
                  lastReceived=None, lastWatchSample=None, coverage="awaiting_snapshot")
    path = home / "operations.json"
    if path.exists():
        proof = json.loads(private_file(path).read_bytes())
        result.update({key: proof.get(key) for key in (
            "version", "mode", "pending", "lastCompleted", "checkedAt", "error", "receiver")})
    receipt = home / "last-received"
    snapshot = home / "snapshot.json"
    if receipt.exists():
        result["lastReceived"] = timestamp(private_file(receipt).read_text()).isoformat()
    if snapshot.exists():
        body = validate(json.loads(private_file(snapshot).read_bytes()))
        now = dt.datetime.now(dt.timezone.utc)
        ends = [timestamp(metric["latestWatchSampleEnd"]) for day in body["days"]
                for metric in day["metrics"].values() if metric.get("latestWatchSampleEnd")]
        latest = max((end for end in ends if end <= now), default=None)
        result.update(lastWatchSample=latest.isoformat() if latest else None,
                      coverage="snapshot_watch_time" if latest else "awaiting_watch_sample")
    return result


def address(bind, network):
    host = ipaddress.IPv4Address(bind)
    net = ipaddress.IPv4Network(network)
    allowed = ("127.0.0.0/8", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
    if host not in net or not any(net.subnet_of(ipaddress.IPv4Network(block)) for block in allowed):
        raise ValueError("Only one private network containing the bind address is allowed")
    return net


def dialogue_body(result, key, revision):
    """Publish only this turn's answer and short structured facts, never provider metadata."""
    status = result["status"]
    if (result["id"] != key or type(result["revision"]) is not int or result["revision"] != revision
            or status not in ("pending", "ready", "busy", "disabled", "error")):
        raise ValueError("Unexpected dialogue result")
    payload = dict(id=key, revision=revision, status=status)
    if status == "ready":
        answer = result["answer"]
        if (not isinstance(answer, str) or not answer.strip() or len(answer) > 1000
                or not re.search(r"[一-鿿]", answer)):
            raise ValueError("Invalid dialogue answer")
        payload["answer"] = answer
        facts = result.get("facts")
        if isinstance(facts, list):
            payload["facts"] = [dict(kind=item["kind"], summary=item["summary"]) for item in facts[:32]
                                if isinstance(item, dict) and item.get("kind") in
                                ("diet", "state", "activity", "sleep", "other")
                                and isinstance(item.get("summary"), str) and 0 < len(item["summary"]) <= 500]
    return json.dumps(payload, ensure_ascii=False, allow_nan=False).encode()


def plain_review(report, notes):
    """Shared phone/web projection of bounded, locally composed Chinese text."""
    output = {}
    for field in ("headline", "explanation", "nextObservation", "methodNote"):
        value = report.get(field)
        if not isinstance(value, str) or not 0 < len(value) <= 500:
            continue
        text = value.strip()
        if (not re.search("[一-鿿]", text)
                or re.search(r"[a-zA-Z@<>/\x00-\x1f\ud800-\udfff]|[0-9]{12,}|(?:[0-9]{1,3}\.){3}[0-9]{1,3}", text)
                or any(n["text"].strip() in text for n in notes)):
            continue
        output[field] = text
    return output


def mobile_insights(home, day, today, default_zone):
    """Project only the approved daily review and prior comparable windows."""
    import insights
    report = insights.read(home, day)
    result = dict(day=day, zone=default_zone, mode="unknown", updatedAt=None,
                  interpretation=None, partial=day == today, metrics=[])
    if not report:
        if checkins.current(home, day):
            result["mode"] = "pending"
        return result
    mode = report.get("mode")
    if mode not in ("model", "local", "pending", "error", "unknown"):
        raise ValueError("Invalid review mode")
    result["mode"] = mode
    if type(report.get("partial")) is bool:
        result["partial"] = report["partial"]
    if report.get("zone"):
        result["zone"] = ZoneInfo(report["zone"]).key
    if report.get("updatedAt"):
        result["updatedAt"] = timestamp(report["updatedAt"]).astimezone(dt.timezone.utc).isoformat()

    # Only the constrained daily summary belongs here. No chat, notes, trends text,
    # current readings, hardware details or arbitrary provider/cache fields.
    notes = checkins.current(home, day)
    result.update(plain_review(report, notes))
    if mode == "model" and report.get("interpretation"):
        text = report["interpretation"]
        if not isinstance(text, str) or len(text) > 2000:
            raise ValueError("Invalid review text")
        if (not re.search(r"[a-zA-Z@<>/]|[0-9]{12,}|(?:[0-9]{1,3}\.){3}[0-9]{1,3}", text)
                and not any(note["text"].strip() in text for note in notes)):
            result["interpretation"] = text

    source = report.get("metrics", {})
    for key, (label, unit) in insights.METRICS.items():
        if key not in source:
            continue
        windows = []
        for period in ("7", "30", "90", "all"):
            window = source[key][period]
            count = window["days"]
            maximum = dt.date.max.toordinal() if period == "all" else int(period)
            if type(count) is not int or not 0 <= count <= maximum:
                raise ValueError("Invalid comparable day count")
            median = window.get("median")
            if count < 7 or type(median) not in (int, float) or not math.isfinite(median) or median < 0:
                median = None
            windows.append(dict(period=period, days=count, median=median))
        result["metrics"].append(dict(key=key, label=label, unit=unit, windows=windows))
    return result


def paired_handler(home, bind, port, write, read, events, web=None, render=None, zone="Asia/Shanghai", *,
                   closing=None):
    shutdown = closing if closing is not None else threading.Event()
    waiters = threading.BoundedSemaphore(8)
    credentials = [write, read, events] + ([] if web is None else [web])
    if len(set(credentials)) != len(credentials) or any(
            not 32 <= len(value) <= 256 or not all(33 <= ord(c) <= 126 for c in value)
            for value in credentials):
        raise ValueError("Expected distinct credentials")
    expected = None if web is None else b"Basic " + base64.b64encode(("owner:" + web).encode("ascii"))
    host = f"{bind}:{port}"
    tz = ZoneInfo(zone)

    def grant_stamp(name, original):
        try:
            path = private_file(home / name)
            with path.open("r", encoding="ascii") as stream:
                live = stream.read().rstrip("\n")
                info = os.fstat(stream.fileno())
        except (ValueError, OSError):
            return None
        if hmac.compare_digest(original, live):
            return info.st_dev, info.st_ino, info.st_ctime_ns, info.st_mtime_ns
        return None

    def committed(**fields):
        try:
            record(home, **fields)
        finally:
            record_inbound(home)

    base = make_handler(home / "snapshot.json", write, read, reader_address=bind,
                        event_token=events, audit=committed)

    class Paired(base):
        server_version = "HygiOnto"
        sys_version = ""

        def web_reply(self, code, body=b""):
            self.send_response(code)
            if code == 401:
                self.send_header("WWW-Authenticate", 'Basic realm="HygiOnto"')
            if code == 405:
                self.send_header("Allow", "GET")
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "private, no-store, max-age=0")
            self.send_header("Pragma", "no-cache")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Cross-Origin-Resource-Policy", "same-origin")
            self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; "
                             "script-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
            self.end_headers()
            self.wfile.write(body)

        def owner_status(self):
            if expected is None:
                return 404
            origins = self.headers.get_all("Origin", [])
            sites = self.headers.get_all("Sec-Fetch-Site", [])
            # A settings POST requires an explicit HTTPS Origin. The form handler
            # separately checks its one-purpose anti-CSRF token before making changes.
            if (self.headers.get_all("Host") != [host]
                    or (origins or self.command == "POST") and origins != ["https://" + host]
                    or sites and sites != ["same-origin"] and not (self.command == "GET" and sites == ["none"])):
                return 403
            auth = self.headers.get_all("Authorization", [])
            if (len(auth) != 1 or not hmac.compare_digest(auth[0].encode(), expected)
                    or not grant_stamp("web.token", web)):
                return 401
            return None

        def model_settings(self):
            denied = self.owner_status()
            if denied:
                return self.web_reply(denied)
            try:
                import model_settings
                return model_settings.handle(self, home)
            except Exception:
                return self.web_reply(503)

        def get_insights(self):
            auth = self.headers.get_all("Authorization", [])
            pair = self.headers.get_all("X-PB-Pair-Write", [])
            if len(auth) != 1 or len(pair) != 1:
                return self.reply(401)
            valid_events = hmac.compare_digest(auth[0].encode(), ("Bearer " + events).encode())
            valid_write = hmac.compare_digest(pair[0].encode(), write.encode())
            if not (valid_events and valid_write):
                return self.reply(401)

            def stamps():
                return grant_stamp("events.token", events), grant_stamp("write.token", write)

            before = stamps()
            if None in before:
                return self.reply(401)
            today = dt.datetime.now(tz).date().isoformat()
            day = today
            if self.path != "/v1/insights":
                match = re.fullmatch(r"/v1/insights\?date=([0-9]{4}-[0-9]{2}-[0-9]{2})", self.path)
                if not match:
                    return self.reply(400)
                try:
                    day = dt.date.fromisoformat(match[1]).isoformat()
                except ValueError:
                    return self.reply(400)
            try:
                report = mobile_insights(home, day, today, tz.key)
                body = json.dumps(report, ensure_ascii=False, allow_nan=False).encode()
            except Exception:
                body = None
            if stamps() != before:
                return self.reply(401)
            if not body or len(body) > 65536:
                return self.reply(503)
            return self.reply(200, body)

        def do_GET(self):
            if self.path.partition("?")[0] == "/v1/insights":
                return self.get_insights()
            if self.path.startswith("/v1/"):
                return super().do_GET()
            if self.path == "/settings/model":
                return self.model_settings()
            if self.path.partition("?")[0] not in ("/", "/day"):
                return self.web_reply(404)
            denied = self.owner_status()
            if denied:
                return self.web_reply(denied)
            if self.path == "/":
                day = dt.datetime.now(tz).date().isoformat()
            else:
                match = re.fullmatch(r"/day\?date=([0-9]{4}-[0-9]{2}-[0-9]{2})", self.path)
                if not match:
                    return self.web_reply(400)
                try:
                    day = dt.date.fromisoformat(match[1]).isoformat()
                except ValueError:
                    return self.web_reply(400)
            try:
                content = render(home, day).encode("utf-8")
            except Exception:
                return self.web_reply(503)
            return self.web_reply(200, content)

        def conversation(self, key, revision, stamp):
            live = self.path == "/v1/live"
            deadline = time.monotonic() + 3.75
            disabled = dict(id=key, revision=revision, status="disabled")

            def check_turn():
                current = checkins.latest(home, key)
                if grant_stamp("events.token", events) != stamp:
                    return 401
                if not current or current["revision"] != revision:
                    return 409
                return None

            denied = check_turn()
            if denied:
                return denied, b""
            try:
                import dialogue
            except ModuleNotFoundError as exc:
                if exc.name != "dialogue":
                    raise
                dialogue = None
            if dialogue is None or shutdown.is_set() or pause_requested(home):
                result = disabled
            elif not live:
                result = dialogue.request(home, key, revision)
            else:
                result = dialogue.request(home, key, revision, live=True)
                # Only the first call can reserve a turn. Hold no service, receipt
                # or database lock while waiting. Extra waiters get pending now.
                if result["status"] == "pending" and waiters.acquire(blocking=False):
                    try:
                        while result["status"] == "pending":
                            remaining = deadline - time.monotonic()
                            if remaining <= 0 or shutdown.wait(min(.15, remaining)):
                                break
                            denied = check_turn()
                            if denied:
                                return denied, b""
                            if pause_requested(home) or time.monotonic() >= deadline:
                                break
                            result = dialogue.poll(home, key, revision)
                    finally:
                        waiters.release()

            if shutdown.is_set() or pause_requested(home):
                result = disabled
            body = dialogue_body(result, key, revision)
            denied = check_turn()
            return (denied, b"") if denied else (200, body)

        def reject_upload(self, status):
            # Reply immediately. On TLS a close with unread request data may reset
            # the socket before the status arrives. Discard only a bounded prefix,
            # never interpret the rejected body or wait for a slow sender.
            self.close_connection = True
            self.reply(status)
            sizes = self.headers.get_all("Content-Length", [])
            if ("Transfer-Encoding" in self.headers or len(sizes) != 1
                    or not re.fullmatch(r"[0-9]{1,10}", sizes[0])):
                return
            remaining = min(int(sizes[0]), 256 * 1024)
            end = time.monotonic() + .05
            try:
                while remaining:
                    timeout = end - time.monotonic()
                    if timeout <= 0:
                        break
                    self.connection.settimeout(timeout)
                    data = self.rfile.read1(min(remaining, 16384))
                    if not data:
                        break
                    remaining -= len(data)
            except OSError:
                pass  # A peer may already have received the rejection and closed.

        def receive_report(self):
            chat = self.path in ("/v1/dialogue", "/v1/live")
            audio = self.path == "/v1/checkins/audio"
            # The receipt-only role can never initiate a model request.
            credential, name, limit = ((events, "events.token", 1024) if chat
                                       else (write, "write.token", voice_store.LIMIT if audio else checkins.LIMIT))

            # Reject with Content-Length: 0. Closing TLS while the request body is
            # still in flight can otherwise truncate a separate error payload.
            if len(self.headers.get_all("Authorization", [])) != 1 or not self.allowed(credential):
                return self.reject_upload(401)
            if (self.headers.get("Transfer-Encoding") is not None
                    or self.headers.get("Content-Encoding") is not None
                    or self.headers.get("X-PB-Compression") is not None):
                return self.reject_upload(400)
            types = self.headers.get_all("Content-Type", [])
            mime = (r"audio/mp4" if audio else
                    r'application/json(?:[ \t]*;[ \t]*charset=(?:utf-8|"utf-8"))?[ \t]*')
            if len(types) != 1 or not re.fullmatch(mime, types[0], re.IGNORECASE | re.ASCII):
                return self.reject_upload(415)
            sizes = self.headers.get_all("Content-Length", [])
            if len(sizes) != 1 or not re.fullmatch(r"[0-9]{1,10}", sizes[0]):
                return self.reject_upload(400)
            size = int(sizes[0])
            if not 0 < size <= limit:
                return self.reject_upload(413)
            if audio:
                stamp = grant_stamp(name, credential)
                if stamp is None:
                    return self.reject_upload(401)
                keys = self.headers.get_all("X-PB-Checkin-ID", [])
                revisions = self.headers.get_all("X-PB-Revision", [])
                if (len(keys) != 1 or keys[0] != keys[0].lower() or len(revisions) != 1
                        or not re.fullmatch("[1-9][0-9]{0,9}", revisions[0])):
                    return self.reject_upload(400)
                try:
                    key, rev = checkins.reference(dict(id=keys[0], revision=int(revisions[0])))
                    ack = voice_store.store(home, key, rev, self.rfile, size,
                                            lambda: grant_stamp(name, credential) == stamp)
                except voice_store.Revoked:
                    return self.reply(401)
                except checkins.Invalid:
                    return self.reply(400)
                except checkins.Conflict:
                    return self.reject_upload(409)
                except Exception:
                    return self.reply(503)
                return self.reply(200, json.dumps(ack).encode())
            raw = self.rfile.read(size)
            if len(raw) != size:
                return self.reply(400)
            stamp = grant_stamp(name, credential)
            if stamp is None:
                return self.reply(401)
            try:
                packet = checkins.decode(raw)
                if chat:
                    key, revision = checkins.reference(packet)
                    code, body = self.conversation(key, revision, stamp)
                else:
                    code, body = 200, json.dumps(checkins.store(home, packet)).encode()
            except checkins.Invalid:
                return self.reply(400)
            except checkins.Conflict:
                return self.reply(409)
            except Exception:
                return self.reply(503)
            return self.reply(code, body)

        def do_POST(self):
            if self.path == "/settings/model":
                return self.model_settings()
            if self.path in ("/v1/checkins", "/v1/dialogue", "/v1/live", "/v1/checkins/audio"):
                return self.receive_report()
            if not self.path.startswith("/v1/"):
                return self.web_reply(405 if expected is not None else 404)
            return super().do_POST()

        def do_PUT(self):
            self.web_reply(405)

        do_DELETE = do_PATCH = do_PUT

    return Paired


@contextlib.contextmanager
def private_receiver(home, zone="Asia/Shanghai"):
    """Keep probing separate from HealthKit transport. Never fall back to plain HTTP."""
    check_home(home)
    config = json.loads(private_file(home / "receiver.json").read_bytes())
    bind, port = config["bind"], config["port"]
    network = address(bind, config["network"])
    if type(port) is not int or not 1024 <= port <= 65535:
        raise ValueError("Select an unprivileged port")
    credentials = [private_file(home / name).read_text("ascii").rstrip("\n")
                   for name in ("write.token", "read.token", "events.token")]
    web_path = home / "web.token"
    web = render = None
    if web_path.exists() or web_path.is_symlink():
        from day_report import web_report
        web = private_file(web_path).read_text("ascii").rstrip("\n")
        render = web_report
    closing = threading.Event()
    Paired = paired_handler(home, bind, port, *credentials, web, render, zone, closing=closing)
    with journal(home, write=True):
        pass
    for name in ("snapshot.json", "events.json"):
        path = home / name
        if path.exists() or path.is_symlink():
            private_file(path)
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.minimum_version = ssl.TLSVersion.TLSv1_2
    tls.load_cert_chain(private_file(home / "server.pem"), private_file(home / "server.key"),
                        password=lambda: b"")

    class PrivateServer(ThreadingHTTPServer):
        def verify_request(self, request, client):
            return ipaddress.IPv4Address(client[0]) in network

        def finish_request(self, request, client):
            request.settimeout(10)
            with tls.wrap_socket(request, server_side=True) as secure:
                super().finish_request(secure, client)

        def handle_error(self, request, client):
            pass  # Never log request data or untrusted peer metadata.

    with PrivateServer((bind, port), Paired) as server:
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            yield
        finally:
            closing.set()
            server.shutdown()
            worker.join()

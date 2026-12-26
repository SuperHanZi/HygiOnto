"""Paired, in-memory HTTP requests and temporary synthetic stores only."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import datetime as dt
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "agent"))
from operations import paired_handler
from receiver import atomic_save
from test_private_web import MemoryRequest, WRITE, READ, EVENTS, WEB, basic


def sample(**fields):
    synthetic = dict(id=str(uuid4()).upper(), revision=1, recordedAt="2026-01-02T16:05:00Z",
                     timeZone="Asia/Shanghai", source="voice", text="合成口述原文仅在手机可见🍵")
    return {**synthetic, **fields}


class CheckinTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.token = self.home / "write.token"
        atomic_save(self.token, WRITE.encode())
        self.database = self.home / "checkins.sqlite3"
        self.item = sample()
        self.handler = paired_handler(self.home, "127.0.0.1", 8443, WRITE, READ, EVENTS, WEB)

    def request(self, item, *, auth="Bearer " + WRITE, path="/v1/checkins", method="POST",
                mime="application/json", headers="", size=None):
        body = item if isinstance(item, bytes) else json.dumps(item, ensure_ascii=False).encode()
        length = len(body) if size is None else size
        head = (f"{method} {path} HTTP/1.1\r\nHost: 127.0.0.1:8443\r\nAuthorization: {auth}\r\n"
                f"Content-Type: {mime}\r\nContent-Length: {length}\r\n{headers}\r\n")
        req = MemoryRequest(head.encode() + body)
        self.handler(req, ("127.0.0.1", 50000), object())
        response, _, data = req.response.getvalue().partition(b"\r\n\r\n")
        self.assertIn(b"no-store", response)
        self.assertNotIn(self.item["text"].encode(), data)
        self.assertNotIn(WRITE.encode(), data)
        return int(response.split()[1]), data

    def test_accept_keep_revisions_and_acknowledge_late_identical_retry(self):
        status, body = self.request(self.item)
        self.assertEqual(status, 200)
        import checkins
        key = self.item["id"].lower()
        self.assertEqual(json.loads(body), dict(status="stored", id=key, revision=1))
        initial, = checkins.current(self.home)
        self.assertEqual(initial, dict(self.item, id=key, day="2026-01-03", receivedAt=initial["receivedAt"]))
        self.assertEqual(dt.datetime.fromisoformat(initial["receivedAt"]).utcoffset(), dt.timedelta())
        self.assertEqual(self.request(dict(self.item, id=key)), (status, body))
        self.assertEqual(checkins.current(self.home), [initial])
        edit = dict(self.item, id=key, revision=2, source="text", text="合成修订")
        self.assertEqual(json.loads(self.request(edit)[1]), dict(status="stored", id=key, revision=2))
        self.assertEqual(self.request(self.item), (status, body))
        latest, = checkins.current(str(self.home), "2026-01-03")
        self.assertEqual(latest, dict(edit, day="2026-01-03", receivedAt=latest["receivedAt"]))
        self.assertEqual(checkins.current(self.home, "2026-01-02"), [])
        self.assertEqual(self.database.stat().st_mode & 0o777, 0o600)
        with closing(sqlite3.connect(self.database)) as db:
            self.assertEqual(db.execute("SELECT text FROM checkins ORDER BY revision").fetchall(),
                             [(self.item["text"],), (edit["text"],)])
        self.assertEqual(set(self.home.iterdir()), {self.database, self.token})

    def test_conflicts_do_not_mutate_the_latest(self):
        self.assertEqual(self.request(dict(self.item, revision=2)), (409, b""))
        self.assertEqual(self.request(self.item)[0], 200)
        for update in (dict(revision=3), dict(text="other"), dict(source="text"),
                       dict(revision=2, timeZone="UTC"), dict(revision=2, recordedAt="2026-01-03T10:00:00Z")):
            self.assertEqual(self.request(dict(self.item, **update)), (409, b""))
        import checkins
        self.assertEqual(checkins.current(self.home)[0]["revision"], 1)

    def test_concurrent_corrections_cannot_overwrite_each_other(self):
        self.assertEqual(self.request(self.item)[0], 200)
        edits = [dict(self.item, text=f"edit-{n}", revision=2) for n in range(8)]
        with ThreadPoolExecutor(8) as executor:
            results = list(executor.map(self.request, edits))
        self.assertEqual(sorted(code for code, _ in results), [200] + [409] * 7)
        import checkins
        winner = next(item for item, result in zip(edits, results) if result[0] == 200)
        self.assertEqual(checkins.current(self.home)[0]["text"], winner["text"])

    def test_role_isolation_and_live_revocation(self):
        for value in ("", basic(), "Bearer " + READ, "Bearer " + EVENTS, "Bearer " + WEB):
            self.assertEqual(self.request(self.item, auth=value), (401, b""))
        self.assertEqual(self.request(self.item, headers="Authorization: Bearer " + READ + "\r\n")[0], 401)
        for path in ("/v1/checkins?dump", "/v1/checkins/"):
            self.assertEqual(self.request(self.item, path=path)[0], 404)
        self.assertFalse(self.database.exists())
        self.assertEqual(self.request(self.item)[0], 200)
        for value in (basic(), "Bearer " + READ, "Bearer " + WRITE, "Bearer " + EVENTS):
            self.assertEqual(self.request(b"", method="GET", auth=value), (404, b""))
        self.assertEqual(self.request(b"", method="GET", path="/v1/snapshot", auth="Bearer " + READ)[0], 404)
        self.assertEqual(json.loads(self.request(b"", method="GET", path="/v1/events",
                                                auth="Bearer " + EVENTS)[1]), {"intake": [], "windows": []})
        atomic_save(self.token, b"x" * 64)
        self.assertEqual(self.request(sample())[0], 401)
        self.token.unlink()
        self.assertEqual(self.request(sample())[0], 401)
        import checkins
        self.assertEqual(len(checkins.current(self.home)), 1)

    def test_packet_schema_not_audio_and_unicode_scalar_limit(self):
        for invalid in (None, [], {}, dict(self.item, audio="no"), dict(self.item, source="healthkit"),
                        dict(self.item, id=str(uuid4()).replace("-", "")), dict(self.item, text=" \t\n"),
                        dict(self.item, text=123), dict(self.item, text="🍵" * 2001),
                        dict(self.item, timeZone="Nowhere"), dict(self.item, recordedAt="2026-01-02T13:00:00"),
                        dict(self.item, recordedAt="2026-01-02T13:00:00+05:99"),
                        dict(self.item, recordedAt="2026-02-30T12:00:00Z"),
                        *(dict(self.item, revision=rev) for rev in (0, -1, True, 1.0, 2147483648)),
                        b'{"text":"\xff"}', json.dumps(dict(self.item, text="\ud800")).encode(),
                        b"[" * 1500 + b"]" * 1500,
                        b'{"revision":1,' + json.dumps(self.item).encode()[1:]):
            with self.subTest(invalid=type(invalid)):
                self.assertEqual(self.request(invalid), (400, b""))
        self.assertFalse(self.database.exists())
        self.assertEqual(self.request(dict(self.item, text="🍵" * 2000))[0], 200)

    def test_exact_utf8_body_limit_and_strict_framing(self):
        raw = json.dumps(self.item).encode().ljust(32768)
        self.assertEqual(self.request(raw + b" ")[0], 413)
        self.assertEqual(self.request(raw[:-1], size=32768)[0], 400)
        for mime in ("text/plain", "application/json; charset=utf-16"):
            self.assertEqual(self.request(raw, mime=mime)[0], 415)
        for header in ("Content-Length: 2", "Transfer-Encoding: chunked", "Content-Encoding: gzip",
                       "Content-Type: text/plain", "X-PB-Compression: deflate"):
            self.assertGreaterEqual(self.request(raw, headers=header + "\r\n")[0], 400)
        self.assertFalse(self.database.exists())
        self.assertEqual(self.request(raw, mime="application/json; charset=UTF-8")[0], 200)

    def test_read_only_missing_store_and_newest_recorded_time_first(self):
        import checkins
        self.assertEqual(checkins.current(self.home), [])
        self.assertFalse(self.database.exists())
        later = sample(recordedAt="2026-01-02T18:10:00.100Z")
        earlier = sample(recordedAt="2026-01-03T00:00:00+08:00")
        other = sample(recordedAt="2026-01-02T07:00:00Z")
        for row in (later, self.item, earlier, other):
            self.assertEqual(self.request(row)[0], 200)
        self.assertEqual([r["id"] for r in checkins.current(self.home, "2026-01-03")],
                         [r["id"].lower() for r in (later, self.item, earlier)])
        self.assertEqual(len(checkins.current(self.home)), 4)

    def test_unsafe_database_does_not_leak_or_touch_target(self):
        self.database.symlink_to(self.token)
        self.assertEqual(self.request(self.item), (503, b""))
        self.assertEqual(self.token.read_bytes(), WRITE.encode())
        self.database.unlink()
        self.database.touch()
        self.database.chmod(0o644)
        self.assertEqual(self.request(self.item), (503, b""))
        import checkins
        with self.assertRaises(ValueError):
            checkins.current(self.home)

    def poll(self, packet=None, **opts):
        if packet is None:
            packet = dict(id=self.item["id"], revision=1)
        opts.setdefault("auth", "Bearer " + EVENTS)
        return self.request(packet, path="/v1/dialogue", **opts)

    def test_explicit_dialogue_only_after_receipt_with_own_role(self):
        events = self.home / "events.token"
        atomic_save(events, EVENTS.encode())
        calls = []
        def request(home, key, revision):
            calls.append((home, key, revision))
            return dict(status="pending", id=key, revision=revision, text=self.item["text"])

        with patch.dict(sys.modules, dialogue=SimpleNamespace(request=request)):
            self.assertEqual(self.poll()[0], 409)
            self.assertEqual(self.request(self.item)[0], 200)
            self.assertEqual(self.request(self.item)[0], 200)
            self.assertEqual(self.poll(method="GET")[0], 404)
            for role in ("", "Bearer " + WRITE, "Bearer " + READ, basic()):
                self.assertEqual(self.poll(auth=role)[0], 401)
            self.assertEqual(self.poll(headers="Authorization: Bearer " + EVENTS + "\r\n")[0], 401)
            self.assertEqual(self.poll(dict(id=self.item["id"], revision=2))[0], 409)
            self.assertEqual(calls, [])
            code, raw = self.poll()
            self.assertEqual(code, 200)
            key = self.item["id"].lower()
            self.assertEqual(calls, [(self.home, key, 1)])
            self.assertEqual(json.loads(raw), dict(status="pending", id=key, revision=1))
            self.assertEqual(self.request(dict(self.item, revision=2))[0], 200)
            self.assertEqual(self.poll()[0], 409)
            import checkins
            self.assertEqual(checkins.latest(self.home, key)["revision"], 2)
            self.assertIsNone(checkins.latest(self.home, str(uuid4())))
            events.unlink()
            self.assertEqual(self.poll()[0], 401)
            self.assertEqual(len(calls), 1)

    def test_dialogue_rejection_has_no_body_even_if_client_is_still_uploading(self):
        atomic_save(self.home / "events.token", EVENTS.encode())
        self.assertEqual(self.poll(auth="Bearer " + WRITE), (401, b""))
        self.assertEqual(self.poll(mime="text/plain"), (415, b""))
        self.assertEqual(self.poll(size=1025), (413, b""))
        self.assertEqual(self.poll({}), (400, b""))
        self.assertEqual(self.poll(), (409, b""))

    def test_dialogue_framing_and_reference_only(self):
        atomic_save(self.home / "events.token", EVENTS.encode())
        self.assertEqual(self.request(self.item)[0], 200)
        for packet in (self.item, [], {}, dict(id="bad", revision=1),
                       *(dict(id=self.item["id"], revision=r) for r in (0, -1, True, 1.0, 2147483648)),
                       dict(id=self.item["id"], revision=1, text="no"), b'{"id":0,"id":0}', b'\xff'):
            self.assertEqual(self.poll(packet)[0], 400)
        self.assertEqual(self.poll(b" " * 1025)[0], 413)
        self.assertEqual(self.poll(mime="text/plain")[0], 415)
        self.assertEqual(self.poll(headers="Transfer-Encoding: chunked\r\n")[0], 400)

    def test_dialogue_filtered_answers_and_safe_provider_failures(self):
        atomic_save(self.home / "events.token", EVENTS.encode())
        self.assertEqual(self.request(self.item)[0], 200)
        key = self.item["id"].lower()
        result = dict(id=key, revision=1, text=self.item["text"])
        def request(home, key, revision):
            if not result:
                raise ValueError(self.item["text"])
            return result
        with patch.dict(sys.modules, dialogue=SimpleNamespace(request=request)):
            for state in ("pending", "error", "disabled", "busy"):
                result.update(status=state, answer="未核")
                code, body = self.poll()
                self.assertEqual(code, 200)
                self.assertEqual(json.loads(body), dict(status=state, id=key, revision=1))
            result.update(status="ready", answer="收到这条合成记录。", facts=[
                dict(kind="diet", summary="合成要点", text=self.item["text"])])
            code, body = self.poll()
            self.assertEqual(code, 200)
            self.assertEqual(json.loads(body), dict(status="ready", id=key, revision=1,
                answer=result["answer"], facts=[dict(kind="diet", summary="合成要点")]))
            for field, invalid in (("id", str(uuid4())), ("revision", True), ("status", "unknown"),
                                   ("answer", ""), ("answer", "啊" * 1001)):
                with patch.dict(result, {field: invalid}):
                    self.assertEqual(self.poll()[0], 503)
            result.clear()
            self.assertEqual(self.poll()[0], 503)

    def test_dialogue_revoked_or_edited_before_answer(self):
        events = self.home / "events.token"
        atomic_save(events, EVENTS.encode())
        self.assertEqual(self.request(self.item)[0], 200)
        def response(home, key, revision):
            if mode == "revoke":
                atomic_save(events, EVENTS.encode())
            else:
                import checkins
                checkins.store(home, dict(self.item, revision=2))
            return dict(id=key, revision=revision, status="ready", answer="旧答复")
        with patch.dict(sys.modules, dialogue=SimpleNamespace(request=response)):
            for mode, expected in (("revoke", 401), ("edit", 409)):
                code, data = self.poll()
                self.assertEqual(code, expected)
                self.assertNotIn("旧答复".encode(), data)

    def live(self, item=None, **opts):
        if item is None:
            item = dict(id=self.item["id"], revision=1)
        opts.setdefault("auth", "Bearer " + EVENTS)
        return self.request(item, path="/v1/live", **opts)

    def test_live_waits_for_ready_with_one_submission_and_read_only_polls(self):
        atomic_save(self.home / "events.token", EVENTS.encode())
        self.assertEqual(self.request(self.item)[0], 200)
        submitted, polled = [], []
        def submit(home, key, revision, *, live=False):
            submitted.append((key, revision, live))
            return dict(id=key, revision=revision, status="pending")
        def poll(home, key, revision):
            polled.append(key)
            if len(polled) < 2:
                return dict(id=key, revision=revision, status="pending")
            return dict(id=key, revision=revision, status="ready", answer="可以从刚才的计划接着聊。")
        with patch.dict(sys.modules, dialogue=SimpleNamespace(request=submit, poll=poll)):
            code, body = self.live()
            self.assertEqual(code, 200)
            key = self.item["id"].lower()
            self.assertEqual(json.loads(body), dict(id=key, revision=1, status="ready",
                                                   answer="可以从刚才的计划接着聊。"))
            self.assertEqual(submitted, [(key, 1, True)])
            self.assertEqual(polled, [key, key])
            self.assertEqual(json.loads(self.poll()[1])["status"], "pending")
            self.assertEqual(submitted[-1], (key, 1, False))
            self.assertEqual(len(polled), 2)

    def test_live_rejects_wrong_role_unstored_turns_and_prompts(self):
        atomic_save(self.home / "events.token", EVENTS.encode())
        self.assertEqual(self.live()[0], 409)
        self.assertEqual(self.request(self.item)[0], 200)
        for role in ("Bearer " + WRITE, "Bearer " + READ, basic()):
            self.assertEqual(self.live(auth=role), (401, b""))
        self.assertEqual(self.live(self.item), (400, b""))
        self.assertEqual(self.live(headers="Authorization: Bearer " + EVENTS + "\r\n"), (401, b""))
        self.assertEqual(self.live(size=1025), (413, b""))
        self.assertEqual(self.live(method="GET"), (404, b""))
        self.assertEqual(self.live(dict(id=self.item["id"], revision=2)), (409, b""))
        with patch.dict(sys.modules, dialogue=None):
            self.assertEqual(json.loads(self.live()[1])["status"], "disabled")

    def test_live_wakes_for_revocation_pause_edit_or_service_shutdown(self):
        import checkins
        from operations import set_paused
        events = self.home / "events.token"
        for transition in ("revoke", "pause", "shutdown", "edit"):
            with self.subTest(transition=transition):
                self.item = sample()
                atomic_save(events, EVENTS.encode())
                set_paused(self.home, False)
                shutdown = threading.Event()
                self.handler = paired_handler(self.home, "127.0.0.1", 8443, WRITE, READ, EVENTS, WEB,
                                              closing=shutdown)
                self.assertEqual(self.request(self.item)[0], 200)
                def submit(home, key, revision, *, live):
                    if transition == "revoke":
                        events.unlink()
                    elif transition == "pause":
                        set_paused(home, True)
                    elif transition == "shutdown":
                        shutdown.set()
                    else:
                        checkins.store(home, dict(self.item, revision=2))
                    return dict(id=key, revision=revision, status="pending")
                with patch.dict(sys.modules, dialogue=SimpleNamespace(request=submit)):
                    code, body = self.live()
                if transition in ("pause", "shutdown"):
                    self.assertEqual(code, 200)
                    self.assertEqual(json.loads(body)["status"], "disabled")
                else:
                    self.assertEqual(code, 401 if transition == "revoke" else 409)
                    self.assertFalse(body)

    def test_live_deadline_does_not_block_a_new_turn_or_audio(self):
        atomic_save(self.home / "events.token", EVENTS.encode())
        self.assertEqual(self.request(self.item)[0], 200)
        waiting = threading.Event()
        calls = []
        def submit(home, key, revision, *, live):
            calls.append(key)
            if key == self.item["id"].lower():
                waiting.set()
                return dict(id=key, revision=revision, status="pending")
            return dict(id=key, revision=revision, status="ready", answer="收到下一句。")
        def poll(home, key, revision):
            return dict(id=key, revision=revision, status="pending")
        with patch.dict(sys.modules, dialogue=SimpleNamespace(request=submit, poll=poll)):
            with ThreadPoolExecutor(1) as executor:
                start = time.monotonic()
                old = executor.submit(self.live)
                self.assertTrue(waiting.wait(1))
                self.assertEqual(self.audio(m4a())[0], 200)
                new = sample()
                self.assertEqual(self.request(new)[0], 200)
                reply = self.live(dict(id=new["id"], revision=1))
                self.assertEqual(json.loads(reply[1])["answer"], "收到下一句。")
                self.assertFalse(old.done())
                self.assertEqual(json.loads(old.result(timeout=5)[1])["status"], "pending")
                self.assertLess(time.monotonic() - start, 4.3)
                self.assertEqual(len(calls), 2)

    def test_live_dropped_response_has_no_effect_on_stored_turn(self):
        import checkins
        atomic_save(self.home / "events.token", EVENTS.encode())
        self.assertEqual(self.request(self.item)[0], 200)
        def ready(home, key, revision, *, live):
            return dict(id=key, revision=revision, status="ready", answer="再听一遍。")
        with patch.dict(sys.modules, dialogue=SimpleNamespace(request=ready)):
            with patch.object(MemoryRequest, "sendall", side_effect=BrokenPipeError()):
                with self.assertRaises(BrokenPipeError):
                    self.live()
            self.assertEqual(json.loads(self.live()[1])["answer"], "再听一遍。")
        self.assertEqual(len(checkins.current(self.home)), 1)

    def audio(self, body, *, key=None, revision="1", extra="", **kwargs):
        key = self.item["id"].lower() if key is None else key
        kwargs.setdefault("mime", "audio/mp4")
        headers = f"X-PB-Checkin-ID: {key}\r\nX-PB-Revision: {revision}\r\n{extra}"
        return self.request(body, path="/v1/checkins/audio", headers=headers, **kwargs)

    def test_voice_audio_exact_revision_retry_and_conflict(self):
        raw = m4a()
        self.assertEqual(self.audio(raw)[0], 409)
        self.assertEqual(self.request(self.item)[0], 200)
        self.assertEqual(self.request(dict(self.item, revision=2, source="text"))[0], 200)
        self.assertEqual(self.audio(raw, revision="2")[0], 409)
        key = self.item["id"].lower()
        with ThreadPoolExecutor(4) as executor:
            outcomes = list(executor.map(self.audio, [raw] * 4))
        for code, data in outcomes:
            self.assertEqual(code, 200)
            self.assertEqual(json.loads(data), dict(id=key, revision=1, status="stored"))
        self.assertEqual(self.audio(m4a(b"other"))[0], 409)
        self.assertEqual(self.audio(raw, method="GET")[0], 404)
        folder = self.home / "checkin-audio"
        saved, = folder.iterdir()
        self.assertEqual(folder.stat().st_mode & 0o777, 0o700)
        self.assertEqual(saved.stat().st_mode & 0o777, 0o600)
        self.assertEqual(saved.read_bytes(), raw)
        import voice_store
        self.assertEqual(voice_store.statuses(self.home, "2026-01-03"), {key: [(1, True)]})

    def test_audio_reject_bad_role_content_or_interruption(self):
        self.assertEqual(self.request(self.item)[0], 200)
        raw = m4a()
        for role in (READ, WEB, EVENTS):
            self.assertEqual(self.audio(raw, auth="Bearer " + role)[0], 401)
        self.assertEqual(self.audio(raw, mime="application/json")[0], 415)
        self.assertEqual(self.audio(raw, size=24 * 1024 * 1024 + 1)[0], 413)
        for options in (dict(key="bad"), dict(revision="01"), dict(revision="0"), dict(revision="2147483648"),
                        dict(extra="X-PB-Revision: 1\r\n"), dict(extra="Transfer-Encoding: chunked\r\n"),
                        dict(size=len(raw) + 1)):
            self.assertEqual(self.audio(raw, **options)[0], 400)
        for invalid in (b"fake", raw[:-1], raw.replace(b"mp4a", b"alac"), raw.replace(b"soun", b"vide"),
                        raw.replace(b"moov", b"junk"), raw.replace(b"mdat", b"free"), raw + raw):
            self.assertEqual(self.audio(invalid)[0], 400)
        self.token.unlink()
        self.assertEqual(self.audio(raw)[0], 401)
        self.assertFalse(list((self.home / "checkin-audio").glob("*")))

    def test_rejected_upload_closes_cleanly_without_parsing_or_storing(self):
        # On a real TLS connection an unread upload can reset the connection
        # before a client receives 401. Drain a bounded amount, never the whole file.
        class Stream(MemoryRequest):
            def makefile(self, *args):
                self.request.close = lambda: None
                return self.request

            def sendall(self, data):
                if self.response.tell() == 0:
                    self.unread_at_response = len(self.request.read())
                    self.request.seek(-self.unread_at_response, 2)
                super().sendall(data)

        for size in (50582, 1024 * 1024):
            packet = (f"POST /v1/checkins/audio HTTP/1.1\r\nHost: 127.0.0.1:8443\r\n"
                      f"Authorization: Bearer {READ}\r\nContent-Type: audio/mp4\r\n"
                      f"Content-Length: {size}\r\n\r\n").encode()
            stream = Stream(packet + b"x" * size)
            self.handler(stream, ("127.0.0.1", 50000), object())
            self.assertEqual(stream.unread_at_response, size)
            self.assertIn(b"401 Unauthorized", stream.response.getvalue())
            self.assertIn(b"Content-Length: 0", stream.response.getvalue())
            remaining = len(stream.request.read())
            if size < 65536:
                self.assertEqual(remaining, 0)
            else:
                self.assertGreaterEqual(remaining, size - 262144)
            self.assertFalse((self.home / "checkin-audio").exists())

    def test_audio_private_paths_and_revoke_during_stream(self):
        import voice_store
        self.assertEqual(self.request(self.item)[0], 200)
        key = self.item["id"].lower()
        folder = self.home / "checkin-audio"
        folder.symlink_to(self.home)
        self.assertEqual(self.audio(m4a())[0], 503)
        folder.unlink()
        raw = m4a()
        from io import BytesIO
        with self.assertRaises(voice_store.Revoked):
            voice_store.store(self.home, key, 1, BytesIO(raw), len(raw), lambda: False)
        self.assertFalse(list(folder.iterdir()))
        self.assertEqual(voice_store.statuses(self.home, "2026-01-03"), {key: [(1, False)]})
        self.assertEqual(self.audio(raw)[0], 200)
        path, = folder.iterdir()
        path.chmod(0o644)
        self.assertEqual(self.audio(raw)[0], 503)
        self.assertEqual(voice_store.statuses(self.home, "2026-01-03"), {key: [(1, None)]})


def m4a(payload=b"sample"):
    """Minimal synthetic container, without an actual recording."""
    def box(kind, body):
        return (len(body)+8).to_bytes(4, "big") + kind + body
    audio = box(b"mp4a", bytes(28) + box(b"esds", bytes(4) + b"\x03\x07\x00\x00\x00\x04\x02\x40\x15"))
    stsd = box(b"stsd", bytes(7) + b"\x01" + audio)
    media = box(b"hdlr", bytes(8) + b"soun") + box(b"minf", box(b"stbl", stsd))
    return (box(b"ftyp", b"M4A " + bytes(4) + b"isom") + box(b"moov", box(b"trak", box(b"mdia", media)))
            + b"\x00\x00\x00\x01mdat" + (len(payload) + 16).to_bytes(8, "big") + payload)

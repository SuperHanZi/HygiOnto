"""Single-user HTTPS snapshot receiver. Run behind your own private network.
Paired LAN history uses SQLite. No health samples in diagnostics. Separate write/read tokens.
"""
import zlib
import argparse, datetime as dt, hmac, json, os, ssl, tempfile, threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from contract import validate, timestamp
from history_store import accept,check_ring

LIMIT=1024*1024
LOCK=threading.Lock()

def history_body(raw,codec):
    if codec is None: return raw
    if codec!="deflate": raise ValueError("Unknown codec")
    # Foundation compression may use raw or wrapped DEFLATE. Bound expansion before parsing.
    for bits in (-15,15):
        try:
            stream=zlib.decompressobj(bits)
            output=stream.decompress(raw,4*LIMIT+1)
        except zlib.error:
            continue
        if stream.eof and not stream.unused_data and not stream.unconsumed_tail and len(output)<=4*LIMIT:
            return output
    raise ValueError("Invalid compressed page")

def atomic_save(path,data):
    fd,tmp=tempfile.mkstemp(dir=path.parent,prefix=".snapshot-")
    try:
        with os.fdopen(fd,"wb") as f:
            f.write(data); f.flush(); os.fsync(f.fileno())
        os.replace(tmp,path)
    finally:
        if os.path.exists(tmp): os.unlink(tmp)

def latest_watch(packet, now):
    ends = (timestamp(metric["latestWatchSampleEnd"]) for day in packet["days"]
            for metric in day["metrics"].values() if metric.get("latestWatchSampleEnd"))
    return max((end for end in ends if end <= now), default=None)


def make_handler(path,write_token,read_token,*,reader_address=None,event_token=None,inbound=None,audit=None):
    if event_token is not None and (len(event_token)!=64 or event_token in (write_token,read_token)):
        raise ValueError("Use a dedicated event credential")
    class Handler(BaseHTTPRequestHandler):
        protocol_version="HTTP/1.0"
        def log_message(self,*args): pass # health traffic and tokens are not logged
        def setup(self):
            super().setup(); self.connection.settimeout(20)
        def reply(self,status,data=b""):
            self.send_response(status)
            self.send_header("Content-Type","application/json")
            self.send_header("Cache-Control","no-store")
            self.send_header("Content-Length",str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        def allowed(self,token):
            return hmac.compare_digest(self.headers.get("Authorization","").encode(),("Bearer "+token).encode())
        def do_GET(self):
            if self.path=="/v1/events" and event_token is not None:
                if not self.allowed(event_token): return self.reply(401)
                feed=path.with_name("events.json")
                if feed.is_symlink(): return self.reply(403)
                if not feed.exists(): return self.reply(200,b'{"intake":[],"windows":[]}')
                if not feed.is_file() or feed.stat().st_mode & 0o077 or feed.stat().st_size>LIMIT:
                    return self.reply(403)
                return self.reply(200,feed.read_bytes())
            if self.path!="/v1/snapshot": return self.reply(404)
            if reader_address and self.client_address[0] != reader_address: return self.reply(403)
            if not self.allowed(read_token): return self.reply(401)
            with LOCK:
                if not path.exists(): return self.reply(404,b'{"error":"no_snapshot"}')
                return self.reply(200,path.read_bytes())
        def invalid_archive(self,reason):
            atomic_save(path.with_name("history-status.json"),json.dumps(dict(error=reason,when=dt.datetime.now(dt.timezone.utc).isoformat())).encode())
            return self.reply(400,b'{"error":"invalid_page"}')
        def receipt(self,filename,delivery,**fields):
            # The authenticated client reports its own state. This is not a device lock attestation.
            proof=dict(receivedAt=dt.datetime.now(dt.timezone.utc).isoformat(),delivery=delivery,**fields)
            try:
                atomic_save(path.with_name(filename),json.dumps(proof).encode())
            except OSError:
                pass  # An optional diagnostic cannot undo a successful database/file commit.

        def committed(self,body,delivery,*,trigger=None,generated=None,changes=None):
            received=dt.datetime.now(dt.timezone.utc).isoformat()
            try:
                self.reply(200,body)
            finally:
                # Only the paired service opts in. Never hand the observer raw data or headers.
                if inbound is not None and event_token is not None:
                    try:
                        inbound(dict(receivedAt=received,delivery=delivery,trigger=trigger,
                                     generatedAt=generated,hasChanges=changes))
                    except Exception:
                        pass  # Client receipt and storage are independent of diagnostics.

        def audit_commit(self, **fields):
            if audit is not None:
                try:
                    audit(**fields)
                except Exception:
                    pass  # Storage was already committed. Missing evidence must remain unknown.

        def do_POST(self):
            if self.path=="/v1/history" and event_token:
                if not self.allowed(write_token): return self.reply(401)
                feed=path.with_name("events.json")
                try:
                    if (feed.is_symlink() or not feed.is_file() or feed.stat().st_mode & 0o077
                        or feed.stat().st_size>LIMIT or json.loads(feed.read_bytes()).get("archive") is not True):
                        return self.reply(403)
                except (OSError,ValueError,AttributeError):
                    return self.reply(403)
                if self.headers.get("Transfer-Encoding") or self.headers.get_content_type()!="application/json":
                    return self.invalid_archive("headers")
                try:
                    n=int(self.headers.get("Content-Length","0"))
                    if not 0<n<=4*LIMIT: return self.reply(413)
                    raw=self.rfile.read(n)
                    if len(raw)!=n: return self.invalid_archive("length")
                    page=json.loads(history_body(raw,self.headers.get("X-PB-Compression")))
                    changed,progress=accept(path.parent,page)
                    changes=bool(page["days"] if page["kind"]=="days" else page["samples"] or page["deleted"])
                    delta=page["kind"]!="days" and self.headers.get("X-PB-Delivery")=="backgroundDelta"
                    self.audit_commit(route="history", delivery="backgroundDelta" if delta else "history",
                                      progress=progress, changed=changed,
                                      state="changed" if changed else ("replay" if changes else "empty"))
                    if delta:
                        self.receipt("sync-delta-latest.json","backgroundDelta",hasChanges=changes)
                        return self.committed(b'{"stored":true}',"backgroundDelta",changes=changes)
                    return self.reply(200,b'{"stored":true}')
                except (KeyError,TypeError,ValueError,UnicodeError,AttributeError,OverflowError) as exc:
                    import traceback
                    trace=traceback.extract_tb(exc.__traceback__)
                    reason=type(exc).__name__+" "+" ".join(Path(x.filename).name+":"+str(x.lineno) for x in trace)
                    return self.invalid_archive(reason)
                except Exception:
                    return self.reply(500,b'{"error":"storage"}')
            if self.path!="/v1/snapshot": return self.reply(404)
            if not self.allowed(write_token): return self.reply(401)
            if self.headers.get_content_type()!="application/json": return self.reply(415)
            if self.headers.get("Transfer-Encoding"): return self.reply(400)
            try:
                n=int(self.headers.get("Content-Length","0"))
                if not 0<n<=LIMIT: return self.reply(413)
                raw=self.rfile.read(n)
                if len(raw)!=n: return self.reply(400)
                packet=validate(json.loads(raw))
                for day in packet["days"]: check_ring(day)
                states={r["state"] for day in packet["days"] for r in day["metrics"].values()}
                if "queryFailed" in states or "observed" not in states:
                    return self.reply(422,b'{"error":"incomplete_snapshot"}')
                now=dt.datetime.now(dt.timezone.utc)
                if timestamp(packet["generatedAt"])>now+dt.timedelta(minutes=10):
                    return self.reply(422,b'{"error":"future_timestamp"}')
                trigger=packet.get("collectionTrigger") or packet.get("recoveryTrigger")
                retry=self.headers.get("X-PB-Delivery")=="protectedDataUnavailableRetry"
                delivery="protectedDataUnavailableRetry" if retry else (trigger or "snapshot")
                with LOCK:
                    old=None
                    if path.exists():
                        old=validate(json.loads(path.read_bytes()))
                        if timestamp(packet["generatedAt"])<timestamp(old["generatedAt"]):
                            return self.reply(409,b'{"error":"stale_snapshot"}')
                    atomic_save(path,json.dumps(packet,allow_nan=False,ensure_ascii=False).encode())
                    if self.headers.get("X-PB-Delivery")=="protectedDataUnavailableRetry":
                        self.receipt("sync-retry-latest.json","protectedDataUnavailableRetry",
                                     generatedAt=packet["generatedAt"])
                    if audit is not None:
                        current=timestamp(packet["generatedAt"])
                        changed=old is None or (packet["days"],packet["timeZone"]) != (old["days"],old["timeZone"])
                        state="first" if old is None else "newer"
                        if old and timestamp(old["generatedAt"])==current:
                            state="same_generation" if changed else "replay"
                        prior=latest_watch(old,now) if old else None
                        latest=latest_watch(packet,now)
                        advanced=latest > prior if prior is not None and latest is not None else None
                        self.audit_commit(route="snapshot", delivery=delivery, generated=current.isoformat(),
                                          trigger=trigger, changed=changed, state=state, watch_advanced=advanced)
                return self.committed(b'{"status":"stored"}',delivery,trigger=trigger,
                                      generated=timestamp(packet["generatedAt"]).isoformat())
            except (KeyError,TypeError,ValueError,UnicodeError):
                return self.reply(400,b'{"error":"invalid_snapshot"}')
            except OSError:
                return self.reply(500,b'{"error":"storage_or_io"}')
    return Handler

def main():
    p=argparse.ArgumentParser()
    p.add_argument("--bind",default="127.0.0.1",help="Private interface only; default loopback")
    p.add_argument("--port",type=int,default=8443)
    p.add_argument("--cert",required=True); p.add_argument("--key",required=True)
    p.add_argument("--data",default="~/.pbhealth")
    a=p.parse_args()
    w=os.environ.get("PB_HEALTH_WRITE_TOKEN",""); r=os.environ.get("PB_HEALTH_READ_TOKEN","")
    if w==r or any(len(t)<32 or not all(33<=ord(c)<=126 for c in t) for t in (w,r)):
        p.error("Set distinct PB_HEALTH_WRITE_TOKEN and PB_HEALTH_READ_TOKEN (>=32 printable ASCII characters)")
    folder=Path(a.data).expanduser()
    folder.mkdir(mode=0o700,parents=True,exist_ok=True)
    if folder.is_symlink(): p.error("data directory must not be a symlink")
    os.chmod(folder,0o700)
    path=folder/"snapshot.json"
    if path.exists():
        if path.is_symlink(): p.error("snapshot must not be a symlink")
        os.chmod(path,0o600)
    tls=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.minimum_version=ssl.TLSVersion.TLSv1_2
    tls.load_cert_chain(a.cert,a.key)
    server=ThreadingHTTPServer((a.bind,a.port),make_handler(path,w,r))
    server.socket=tls.wrap_socket(server.socket,server_side=True)
    print(f"PB Health private HTTPS receiver listening on {a.bind}:{a.port}",flush=True)
    try: server.serve_forever()
    except KeyboardInterrupt: pass
    finally: server.server_close()
if __name__=="__main__": main()

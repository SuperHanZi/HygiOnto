import os, shutil
import datetime as dt, http.client, json, pathlib, ssl, subprocess, sys, tempfile, threading, unittest
from http.server import ThreadingHTTPServer
sys.path.insert(0,str(pathlib.Path(__file__).resolve().parents[1]/"agent"))
from receiver import make_handler
from test_contract import fixture

class ReceiverTest(unittest.TestCase):
    @unittest.skipUnless(shutil.which("swiftc"),"Swift compiler required for cross-language test")
    def test_swift_snapshot_to_agent(self):
        root=pathlib.Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as tmp:
            binary=pathlib.Path(tmp)/"fixture"
            subprocess.run(["swiftc",root/"ios/PBHealth/Models.swift",root/"Tests/SyntheticSnapshot.swift",
                            "-o",binary],check=True)
            raw=subprocess.check_output([binary])
            self.roundtrip(raw)

    def test_https_roundtrip(self):
        self.roundtrip()

    def roundtrip(self,swift_raw=None):
        with tempfile.TemporaryDirectory() as folder:
            p=pathlib.Path(folder)
            subprocess.run(["openssl","req","-x509","-newkey","rsa:2048","-nodes",
               "-keyout",str(p/"key"),"-out",str(p/"cert"),"-days","1","-subj","/CN=localhost",
               "-addext","subjectAltName=DNS:localhost"],check=True,capture_output=True)
            write="A"*48; read="B"*48
            server=ThreadingHTTPServer(("127.0.0.1",0),make_handler(p/"snapshot.json",write,read))
            tls=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER);tls.load_cert_chain(p/"cert",p/"key")
            server.socket=tls.wrap_socket(server.socket,server_side=True)
            t=threading.Thread(target=server.serve_forever,daemon=True);t.start()
            client_tls=ssl.create_default_context(cafile=str(p/"cert"))
            def request(method,token,body=None,delivery=None):
                c=http.client.HTTPSConnection("localhost",server.server_port,context=client_tls,timeout=5)
                try:
                    headers={"Authorization":"Bearer "+token,"Content-Type":"application/json"}
                    if delivery: headers["X-PB-Delivery"]=delivery
                    c.request(method,"/v1/snapshot",body=body,headers=headers)
                    res=c.getresponse();return res.status,res.read()
                finally:c.close()
            try:
                s=fixture()
                now=dt.datetime.now(dt.timezone.utc)
                from zoneinfo import ZoneInfo
                local=now.astimezone(ZoneInfo(s["timeZone"])).date()
                s["generatedAt"]=now.isoformat()
                for idx,row in enumerate(s["days"]): row["date"]=(local-dt.timedelta(days=8-idx)).isoformat()
                raw=json.dumps(s).encode()
                if swift_raw is not None:
                    self.assertEqual(request("POST",write,swift_raw)[0],200)
                    agent=pathlib.Path(__file__).resolve().parents[1]/"agent/pb_health_agent.py"
                    env={"PATH":os.environ["PATH"],"SSL_CERT_FILE":str(p/"cert"),"PB_HEALTH_READ_TOKEN":read}
                    output=subprocess.check_output([sys.executable,agent,"--url",
                        f"https://localhost:{server.server_port}/v1/snapshot"],env=env,timeout=15)
                    verifier=agent.with_name("verify_pilot.py")
                    command=[sys.executable,verifier,"--url",f"https://localhost:{server.server_port}/v1/snapshot",
                             "--after",(now-dt.timedelta(minutes=5)).isoformat(),"--require-background"]
                    audit=json.loads(subprocess.check_output(command,env=env,timeout=15))
                    self.assertEqual((audit["validation"],audit["input"],audit["daysCovered"]),("PASS","agentHTTPS",30))
                    self.assertNotIn("value",str(audit))
                    rejected=subprocess.run(command,env={**env,"PB_HEALTH_READ_TOKEN":write},
                                            capture_output=True,timeout=15)
                    self.assertEqual(rejected.returncode,1)
                    self.assertEqual(json.loads(rejected.stdout)["error"],"HTTPError")
                    self.assertNotIn(write.encode(),rejected.stdout+rejected.stderr)
                    metrics=json.loads(output)["metrics"]
                    self.assertEqual(metrics["hrv_sdnn"]["baseline_observed_days"],28)
                    self.assertEqual(metrics["hrv_sdnn"]["baseline_median"],44.5)
                    self.assertEqual(metrics["steps"]["value"],0)
                    self.assertIsNone(metrics["dietary_water"]["value"])
                    self.assertEqual(json.loads((p/"snapshot.json").read_bytes()),json.loads(swift_raw))
                    return
                self.assertEqual(request("GET",read)[0],404)
                verifier=pathlib.Path(__file__).resolve().parents[1]/"agent/verify_pilot.py"
                pending=subprocess.run([sys.executable,verifier,"--url",
                    f"https://localhost:{server.server_port}/v1/snapshot"],
                    env={"PATH":os.environ["PATH"],"PB_HEALTH_CA_FILE":str(p/"cert"),
                         "PB_HEALTH_READ_TOKEN":read},capture_output=True,timeout=15)
                self.assertEqual(pending.returncode,2)
                self.assertEqual(json.loads(pending.stdout)["unmetChecks"],["no_snapshot"])
                self.assertEqual(request("POST",read,raw)[0],401)
                self.assertEqual(request("POST",write,raw)[0],200)
                self.assertEqual(request("GET",write)[0],401)
                status,response=request("GET",read)
                self.assertEqual(status,200);self.assertEqual(json.loads(response),s)
                receipt=p/"sync-retry-latest.json"
                self.assertFalse(receipt.exists())
                self.assertEqual(request("POST",read,raw,"protectedDataUnavailableRetry")[0],401)
                self.assertFalse(receipt.exists())
                self.assertEqual(request("POST",write,raw,"protectedDataUnavailableRetry")[0],200)
                proof=json.loads(receipt.read_bytes())
                self.assertEqual(set(proof),{"receivedAt","generatedAt","delivery"})
                self.assertEqual(proof["generatedAt"],s["generatedAt"])
                self.assertEqual(proof["delivery"],"protectedDataUnavailableRetry")
                self.assertEqual(receipt.stat().st_mode & 0o777,0o600)
                self.assertEqual(request("POST",write,raw)[0],200)
                self.assertEqual(json.loads(receipt.read_bytes()),proof)
                s["generatedAt"]=(now-dt.timedelta(seconds=1)).isoformat()
                self.assertEqual(request("POST",write,json.dumps(s).encode())[0],409)
                self.assertEqual(request("POST",write,b'{"bad":"schema"}')[0],400)
                s["generatedAt"]=(now+dt.timedelta(seconds=1)).isoformat()
                s["days"][-1]["metrics"]["steps"].update(state="queryFailed",value=None)
                self.assertEqual(request("POST",write,json.dumps(s).encode())[0],422)
                self.assertEqual(json.loads(request("GET",read)[1]),json.loads(raw))
            finally:
                server.shutdown();server.server_close();t.join()

    def test_inbound_only_for_paired_commits_and_diagnostics_never_break_ack(self):
        import queue
        received=queue.Queue()
        def callback(proof):
            received.put(proof)
            raise OSError("diagnostic failed")
        for paired in (True,False):
            with tempfile.TemporaryDirectory() as tmp:
                path=pathlib.Path(tmp)/"snapshot.json"
                handler=make_handler(path,"w"*64,"r"*64,event_token="e"*64 if paired else None,
                                     inbound=callback)
                with ThreadingHTTPServer(("127.0.0.1",0),handler) as server:
                    worker=threading.Thread(target=server.serve_forever,daemon=True)
                    worker.start()
                    def request(packet,token="w",delivery=None):
                        headers={"Authorization":"Bearer "+token*64,"Content-Type":"application/json"}
                        if delivery: headers["X-PB-Delivery"]=delivery
                        conn=http.client.HTTPConnection("127.0.0.1",server.server_port,timeout=5)
                        try:
                            conn.request("POST" if packet else "GET","/v1/snapshot",
                                         body=json.dumps(packet).encode() if packet else None,headers=headers)
                            response=conn.getresponse()
                            response.read()
                            return response.status
                        finally: conn.close()
                    try:
                        packet=fixture()
                        self.assertEqual(request(packet,"r"),401)
                        self.assertEqual(request({"bad":"packet"}),400)
                        for trigger,delivery in ((None,None),("foreground",None),("observerBackground",None),
                                                 ("scheduledRefresh",None),("protectedDataAvailable",None),
                                                 ("foreground","protectedDataUnavailableRetry")):
                            body=dict(packet,hidden="must-not-persist")
                            if trigger:
                                key="recoveryTrigger" if trigger in ("scheduledRefresh","protectedDataAvailable") else "collectionTrigger"
                                body[key]=trigger
                            self.assertEqual(request(body,delivery=delivery),200)
                            if paired:
                                proof=received.get(timeout=2)
                                self.assertEqual(set(proof),{"receivedAt","delivery","trigger","generatedAt","hasChanges"})
                                self.assertEqual(proof["delivery"],delivery or trigger or "snapshot")
                                self.assertEqual(proof["trigger"],trigger)
                                self.assertNotIn("must-not-persist",str(proof))
                        self.assertEqual(request(None,"r"),200)
                        self.assertEqual(request(dict(packet,generatedAt="2026-12-23T07:00:00Z")),409)
                    finally:
                        server.shutdown()
                        worker.join()
                    self.assertTrue(received.empty())

    def test_archive_requires_active_private_opt_in(self):
        import zlib
        with tempfile.TemporaryDirectory() as folder:
            p=pathlib.Path(folder)
            import queue
            received=queue.Queue()
            server=ThreadingHTTPServer(("127.0.0.1",0),make_handler(
                p/"snapshot.json","a"*64,"b"*64,event_token="c"*64,inbound=received.put))
            thread=threading.Thread(target=server.serve_forever,daemon=True)
            thread.start()
            def post(token):
                c=http.client.HTTPConnection("127.0.0.1",server.server_port,timeout=5)
                try:
                    payload=dict(kind="steps",provenance=1,samples=[],deleted=[],complete=True)
                    c.request("POST","/v1/history",body=zlib.compress(json.dumps(payload).encode()),headers={
                        "Content-Type":"application/json","X-PB-Compression":"deflate",
                        "X-PB-Delivery":"backgroundDelta","Authorization":"Bearer "+token})
                    response=c.getresponse()
                    response.read()
                    return response.status
                finally: c.close()
            try:
                self.assertEqual(post("a"*64),403)
                f=p/"events.json"
                f.write_text('{"archive":true}')
                f.chmod(0o600)
                for token in ("b"*64,"c"*64):
                    self.assertEqual(post(token),401)
                receipt=p/"sync-delta-latest.json"
                self.assertFalse(receipt.exists())
                self.assertEqual(post("a"*64),200)
                proof=json.loads(receipt.read_bytes())
                self.assertEqual(set(proof),{"receivedAt","delivery","hasChanges"})
                self.assertEqual(proof["delivery"],"backgroundDelta")
                self.assertIs(proof["hasChanges"],False)
                event=received.get(timeout=2)
                self.assertEqual(event["delivery"],"backgroundDelta")
                self.assertIs(event["hasChanges"],False)
                self.assertIsNone(event["generatedAt"])
                self.assertIsNone(event["trigger"])
                self.assertEqual(receipt.stat().st_mode & 0o777,0o600)
                f.write_text('{"archive":false}')
                self.assertEqual(post("a"*64),403)
            finally:
                server.shutdown()
                server.server_close()
                thread.join()

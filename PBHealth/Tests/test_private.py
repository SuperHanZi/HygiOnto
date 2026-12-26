import http.client
import importlib.util
import pathlib
import ssl
import sys
import tempfile
import threading
import unittest
import datetime as dt
import json
import plistlib
import subprocess
import zipfile

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]/"scripts"))
import pilotmac_private as private
from prepare_pilotmac_jobs import stage


class PilotLAN(unittest.TestCase):
    def test_cache_never_skips_https_audit_or_receipt(self):
        from unittest.mock import patch
        from test_pilot import fixture,NOW
        import os
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ):
            home=pathlib.Path(tmp)
            initial=(NOW-dt.timedelta(minutes=5)).isoformat()
            with patch.object(private,"HOME",home), patch.object(private,"read",return_value="test"), \
                    patch("pb_health_agent.load_snapshot",return_value=fixture()) as read, \
                    patch.object(private,"record_evidence",wraps=private.record_evidence) as receipts:
                private.check_background("127.0.0.1",initial)
                self.assertTrue((home/"today.html").exists())
                status=home/"sleep-latest.json"
                first=json.loads(status.read_bytes())
                with patch("local_view.render",side_effect=AssertionError("unexpected scan")) as scan:
                    private.check_background("127.0.0.1",initial)
                    scan.assert_not_called()
                self.assertEqual(read.call_count,2)
                self.assertEqual(receipts.call_count,2)
                self.assertGreater(json.loads(status.read_bytes())["checkedAt"],first["checkedAt"])
                self.assertTrue((home/"pilot-latest.json").exists())

    def test_sleep_inbound_requires_same_generation_and_trigger_and_keeps_retry_separate(self):
        from test_pilot import fixture,NOW
        with tempfile.TemporaryDirectory() as tmp:
            home=pathlib.Path(tmp)
            packet=fixture("observerBackground")
            packet["days"][-1]["metrics"]["sleep_night_window"]["latestWatchSampleEnd"]="2026-12-23T00:00:00Z"
            now=NOW+dt.timedelta(seconds=15)
            def check():
                private.record_sleep_check(home,packet,now)
                path=home/"sleep-latest.json"
                self.assertEqual(path.stat().st_mode & 0o777,0o600)
                for s in ("sampleEnd","2026-12-23T00:00","value","sourceProductKinds","PASS","secret"):
                    self.assertNotIn(s,path.read_text())
                return json.loads(path.read_bytes())
            self.assertIsNone(check()["inboundMatched"])
            kind="observerBackground"
            proof=dict(generatedAt=packet["generatedAt"],receivedAt=(NOW+dt.timedelta(seconds=1)).isoformat(),
                       delivery=kind,trigger=kind,macLocked=False,mirroringRunning=None,extra="secret")
            def save(data,name=None):
                private.atomic_save(home/(name or ("inbound-"+data["delivery"]+"-latest.json")),json.dumps(data).encode())
            for invalid in (dict(trigger="foreground"),dict(generatedAt=(NOW-dt.timedelta(days=1)).isoformat()),
                            dict(receivedAt=(now+dt.timedelta(seconds=1)).isoformat())):
                save(dict(proof,**invalid))
                self.assertIsNone(check()["inboundMatched"])
            save(proof)
            self.assertTrue(check()["inboundMatched"])
            self.assertIs(check()["macLocked"],False)
            retry="protectedDataUnavailableRetry"
            save(dict(proof,delivery=retry,receivedAt=(NOW+dt.timedelta(seconds=2)).isoformat()))
            self.assertEqual(check()["delivery"],retry)
            self.assertEqual(check()["watchSleep"],"received")
            self.assertEqual(len(list(home.glob("sleep-*.json"))),1)
            # A newer retry can precede its host probe. Do not inherit a prior lock or trigger match.
            save(dict(proof,delivery=retry,receivedAt=(NOW+dt.timedelta(seconds=3)).isoformat(),
                      macLocked=True),"sync-retry-latest.json")
            pending=check()
            self.assertEqual(pending["delivery"],retry)
            self.assertIsNone(pending["macLocked"])
            self.assertIsNone(pending["inboundMatched"])
            save(dict(proof,delivery=retry,generatedAt=(NOW-dt.timedelta(days=1)).isoformat()),
                 "sync-retry-latest.json")
            for kind in ("foreground","observerForeground","protectedDataAvailable","scheduledRefresh"):
                packet.pop("collectionTrigger",None)
                packet["collectionTrigger" if kind in ("foreground","observerForeground") else "recoveryTrigger"]=kind
                save(dict(proof,delivery=kind,trigger=kind))
                self.assertEqual(check()["delivery"],kind)

    def test_sleep_status_failure_does_not_break_audit_or_dashboard(self):
        from test_pilot import fixture,NOW
        from unittest.mock import patch
        import os
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ):
            home=pathlib.Path(tmp)
            with patch.object(private,"HOME",home), patch.object(private,"read",return_value="test"), \
                    patch("pb_health_agent.load_snapshot",return_value=fixture()), \
                    patch.object(private,"record_sleep_check",side_effect=OSError("synthetic")):
                private.check_background("127.0.0.1",NOW.isoformat())
            self.assertTrue((home/"today.html").exists())
            self.assertTrue((home/"pilot-latest.json").exists())

    def test_ioreg_root_formats(self):
        def state(root):
            def run(args, **kwargs):
                if "ioreg" in args[0]:
                    return subprocess.CompletedProcess(args,0,plistlib.dumps(root),b"")
                return subprocess.CompletedProcess(args,1,b"",b"")
            return private.mac_state(run)
        valid={"IOConsoleUsers":[{"CGSSessionScreenIsLocked":True}],"other":"ignored"}
        self.assertEqual(state(valid),(True,False))
        self.assertEqual(state([valid]),(True,False))
        for invalid in ([],[valid,valid],[[valid]],[1],{"nested":valid},"unsupported",0):
            self.assertEqual(state(invalid),(None,False))

    def test_lock_and_mirroring_are_independent_optional_signals(self):
        def state(users, code, error=b""):
            def run(args, **kwargs):
                if "ioreg" in args[0]:
                    if users is None: raise subprocess.TimeoutExpired("probe", 1)
                    return subprocess.CompletedProcess(args,0,plistlib.dumps([dict(IOConsoleUsers=users)]),b"")
                return subprocess.CompletedProcess(args,code,b"",error)
            return private.mac_state(run)
        yes=dict(CGSSessionScreenIsLocked=True)
        no=dict(CGSSessionScreenIsLocked=False)
        self.assertEqual(state([yes],1),(True,False))
        self.assertEqual(state([no],0),(False,True))
        self.assertEqual(state([{}],1),(None,False))
        self.assertEqual(state([yes,no],2),(None,None))
        self.assertEqual(state([yes],1,b"denied"),(True,None))
        self.assertEqual(state(None,0),(None,True))

    def test_first_locked_inbound_survives_other_kinds_and_restarts(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder=pathlib.Path(tmp)
            def event(second,kind="observerBackground"):
                return dict(receivedAt=f"2026-01-01T00:00:{second:02d}+00:00",
                            delivery=kind,trigger=kind,generatedAt="2026-01-01T00:00:00+00:00",
                            hasChanges=None)
            first=folder/"inbound-observerBackground-first-locked.json"
            latest=folder/"inbound-observerBackground-latest.json"
            for i,state in enumerate([(None,False),(True,None),(True,True),(False,False)]):
                private.InboundEvidence(folder,probe=lambda: state)(event(i))
                self.assertFalse(first.exists())
            monitor=private.InboundEvidence(folder,probe=lambda: (True,False))
            monitor(event(4))
            proof=json.loads(first.read_bytes())
            self.assertEqual(proof["receivedAt"],event(4)["receivedAt"])
            self.assertTrue(proof["macLocked"])
            self.assertFalse(proof["mirroringRunning"])
            self.assertEqual(first.stat().st_mode & 0o777,0o600)
            monitor(event(5,"foreground"))
            private.InboundEvidence(folder,probe=lambda: (True,False))(event(6))
            monitor(event(3))
            self.assertEqual(json.loads(first.read_bytes()),proof)
            self.assertEqual(json.loads(latest.read_bytes())["receivedAt"],event(6)["receivedAt"])
            self.assertEqual(latest.stat().st_mode & 0o777,0o600)
            self.assertTrue((folder/"inbound-foreground-latest.json").is_file())

    def test_delta_burst_does_not_reuse_lock_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder=pathlib.Path(tmp)
            probes=[]
            def probe():
                probes.append(True)
                return True,False
            monitor=private.InboundEvidence(folder,probe=probe)
            event=dict(receivedAt="2026-01-01T00:00:00+00:00",delivery="backgroundDelta",
                       trigger=None,generatedAt=None,hasChanges=False)
            monitor(event)
            monitor(dict(event,receivedAt="2026-01-01T00:00:01+00:00",hasChanges=True))
            self.assertEqual(len(probes),1)
            first=json.loads((folder/"inbound-backgroundDelta-first-locked.json").read_bytes())
            last=json.loads((folder/"inbound-backgroundDelta-latest.json").read_bytes())
            self.assertIs(first["hasChanges"],False)
            self.assertIs(last["hasChanges"],True)
            self.assertIsNone(last["macLocked"])
            self.assertIsNone(last["mirroringRunning"])

    def test_private_receipt_survives_later_foreground(self):
        now=dt.datetime.now(dt.timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            folder=pathlib.Path(tmp)
            result=dict(validation="PASS",generatedAt=now.isoformat(),collectionTrigger="observerBackground",
                        daysCovered=30,unmetChecks=[],metrics={"mustNotPersist":42})
            private.record_evidence(folder,now,result)
            result.update(collectionTrigger="foreground",validation="PENDING")
            private.record_evidence(folder,now,result)
            receipt,=folder.glob("pilot-background-*.json")
            self.assertEqual(json.loads(receipt.read_text())["validation"],"PASS")
            self.assertEqual(json.loads((folder/"pilot-latest.json").read_text())["validation"],"PENDING")
            self.assertNotIn("mustNotPersist",receipt.read_text())
            self.assertEqual(receipt.stat().st_mode & 0o777,0o600)

    def test_later_watch_background_proof_by_build(self):
        from test_pilot import fixture, NOW
        with tempfile.TemporaryDirectory() as tmp:
            folder=pathlib.Path(tmp)
            renew=folder/"renew"
            renew.mkdir()
            cutoff=NOW-dt.timedelta(minutes=10)
            state=dict(build=20,started=(cutoff-dt.timedelta(minutes=1)).isoformat(),launchPending=False)
            (renew/"installed.json").write_text(json.dumps(state))
            launch=dict(state,verified=cutoff.isoformat(),status="installed_launched")
            out=folder/"pilot-background-build-20.json"
            packet=fixture("observerBackground")
            private.retain_build_check(folder,packet,now=NOW)
            self.assertFalse(out.exists())
            (renew/"wireless-20.json").write_text(json.dumps(launch))
            m=packet["days"][-1]["metrics"]["hrv_sdnn"]
            m["latestWatchSampleEnd"]=cutoff.isoformat()
            private.retain_build_check(folder,packet,now=NOW)
            self.assertIn("new_watch_sample_not_confirmed",json.loads(out.read_bytes())["unmetChecks"])
            m["latestWatchSampleEnd"]=(cutoff+dt.timedelta(minutes=1)).isoformat()
            packet["collectionTrigger"]="foreground"
            private.retain_build_check(folder,packet,now=NOW)
            self.assertIn("background_observer_not_confirmed",json.loads(out.read_bytes())["unmetChecks"])
            packet["collectionTrigger"]="observerBackground"
            private.retain_build_check(folder,packet,now=NOW)
            saved=out.read_bytes()
            self.assertEqual(json.loads(saved)["validation"],"PASS")
            self.assertEqual(out.stat().st_mode & 0o777,0o600)
            self.assertNotIn(b"hrv_sdnn",saved)
            private.retain_build_check(folder,fixture(),now=NOW)
            self.assertEqual(saved,out.read_bytes())
            (renew/"installed.json").write_text(json.dumps(dict(state,build=21)))
            private.retain_build_check(folder,packet,now=NOW)
            self.assertFalse((folder/"pilot-background-build-21.json").exists())

    def test_launch_jobs_without_secrets(self):
        with tempfile.TemporaryDirectory() as tmp:
            home=pathlib.Path(tmp)
            folder=home/".pbhealth"
            folder.mkdir(mode=0o700)
            jobs=home/"jobs"
            after="2020-01-01T00:00:00Z"
            stage(home,jobs,after)
            with self.assertRaises(FileExistsError):
                stage(home,jobs,after)
            for name in ["audit","receiver"]:
                spec=plistlib.loads((jobs/f"org.pbhealth.pilotmac.{name}.plist").read_bytes())
                self.assertEqual(set(spec["EnvironmentVariables"]),{"PATH"})
                self.assertIn("check-background" if name=="audit" else "serve",spec["ProgramArguments"])
            runtime,=folder.glob("*.pyz")
            with zipfile.ZipFile(runtime) as archive:
                self.assertEqual(set(archive.namelist()),{s+".py" for s in
                    ["__main__","pilotmac_private","contract","receiver","pb_health_agent","verify_pilot","history_store","local_view","strength","source_review","place_review"]})
            subprocess.run([sys.executable,"-I","-B",runtime,"serve","--help"],capture_output=True,check=True)

    def test_lan_only(self):
        for addr, accepted in [("192.168.77.23",True),("10.0.0.2",False),("192.168.30.1",False),
                               ("203.0.113.3",False)]:
            self.assertEqual(private.LANServer.verify_request(None,None,(addr,1234)),accepted)

    @unittest.skipUnless(importlib.util.find_spec("cryptography"), "optional private pilot dependency")
    def test_restricted_read_and_private_trust(self):
        class Loopback(private.LANServer):
            def verify_request(self, request, address):
                return address[0]=="127.0.0.1"

        with tempfile.TemporaryDirectory() as tmp:
            folder = pathlib.Path(tmp)/"pilot"
            private.create(folder,"127.0.0.1")
            with self.assertRaises(FileExistsError):
                private.create(folder,"127.0.0.1")
            self.assertTrue(all((f.stat().st_mode & 0o077)==0 for f in folder.iterdir()))
            write, read = [(folder/name).read_text() for name in ("write.token","read.token")]
            self.assertTrue(write!=read)
            handler = private.make_handler(folder/"snapshot.json",write,read,reader_address="127.0.0.2")
            with Loopback(("127.0.0.1",0),handler) as server:
                server.context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
                server.context.load_cert_chain(folder/"server.pem",folder/"server.key")
                worker = threading.Thread(target=server.serve_forever,daemon=True)
                worker.start()
                def probe(host,ctx):
                    c = http.client.HTTPSConnection(host,server.server_port,context=ctx,timeout=5)
                    try:
                        c.request("GET","/v1/snapshot",headers={"Authorization":"Bearer "+read})
                        return c.getresponse().status
                    finally:
                        c.close()
                try:
                    trusted = ssl.create_default_context(cafile=str(folder/"anchor.pem"))
                    self.assertEqual(probe("127.0.0.1",trusted),403)
                    with self.assertRaises(ssl.SSLCertVerificationError):
                        probe("localhost",trusted)
                    with self.assertRaises(ssl.SSLCertVerificationError):
                        probe("127.0.0.1",ssl.create_default_context())
                finally:
                    server.shutdown()
                    worker.join()

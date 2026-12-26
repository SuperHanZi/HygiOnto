"""Private PilotMac pilot. Pair over USB, serve on the designated Wi-Fi LAN only."""
import argparse
import base64
import datetime as dt
import ipaddress
import json
import os
from pathlib import Path
import secrets
import plistlib
import threading
import time
import ssl
import stat
import subprocess
import sys
import tempfile
from http.server import ThreadingHTTPServer

AGENT = Path(__file__).resolve().parents[1] / "agent"
sys.path.insert(0, str(AGENT))
from receiver import make_handler, atomic_save

HOME = Path.home() / ".pbhealth"
NAME = "pilotmac.local"
LAN = ipaddress.ip_network("192.168.77.0/24")
PORT = 8443


def wifi():
    host = subprocess.check_output(["scutil", "--get", "LocalHostName"], text=True).strip()
    addr = subprocess.check_output(["ipconfig", "getifaddr", "en0"], text=True).strip()
    if host.lower()+".local" != NAME or ipaddress.ip_address(addr) not in LAN:
        raise SystemExit("Expected PilotMac on the authorized Wi-Fi LAN")
    return addr


def create(folder, addr):
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization as ser
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
    # A one-use private issuer. Only the public anchor and TLS server key persist.
    issuer = ec.generate_private_key(ec.SECP256R1())
    key = ec.generate_private_key(ec.SECP256R1())
    now = dt.datetime.now(dt.timezone.utc)
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "PB Health PilotMac pilot")])
    def certificate(subject, public, ca):
        return (x509.CertificateBuilder().subject_name(subject).issuer_name(ca_name)
                .serial_number(x509.random_serial_number()).public_key(public)
                .not_valid_before(now-dt.timedelta(minutes=5)).not_valid_after(now+dt.timedelta(days=90))
                .add_extension(x509.BasicConstraints(ca, 0 if ca else None), critical=True)
                .add_extension(x509.KeyUsage(not ca,False,False,False,False,ca,ca,None,None), critical=True)
                .add_extension(x509.SubjectKeyIdentifier.from_public_key(public), critical=False)
                .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(issuer.public_key()), critical=False))
    ca = certificate(ca_name, issuer.public_key(), True).sign(issuer, hashes.SHA256())
    leaf = (certificate(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, NAME)]),key.public_key(),False)
            .add_extension(x509.SubjectAlternativeName([x509.DNSName(NAME),
                            x509.IPAddress(ipaddress.ip_address(addr))]),critical=False)
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]),critical=False)
            .sign(issuer,hashes.SHA256()))
    folder.mkdir(mode=0o700, exist_ok=False)
    for filename, data in {
        "anchor.pem": ca.public_bytes(ser.Encoding.PEM),
        "server.pem": leaf.public_bytes(ser.Encoding.PEM),
        "server.key": key.private_bytes(ser.Encoding.PEM,ser.PrivateFormat.PKCS8,ser.NoEncryption()),
        "read.token": secrets.token_urlsafe(48).encode(),
        "write.token": secrets.token_urlsafe(48).encode(),
        "address": addr.encode(),
    }.items():
        with (folder/filename).open("xb") as out:
            os.fchmod(out.fileno(),0o600)
            out.write(data)


def read(name):
    path = HOME/name
    if path.is_symlink() or not path.is_file() or path.stat().st_mode & 0o077:
        raise SystemExit("Expected private regular file: "+name)
    return path.read_text()


class LANServer(ThreadingHTTPServer):
    def verify_request(self, request, address):
        return ipaddress.ip_address(address[0]) in LAN

    def process_request_thread(self, request, client_address):
        request.settimeout(10)
        try:
            conn = self.context.wrap_socket(request, server_side=True)
        except OSError:
            request.close()
            return
        super().process_request_thread(conn,client_address)

    def handle_error(self, request, client_address):
        print("Request failed",file=sys.stderr)


def mac_state(run=subprocess.run):
    """Read only explicit signals. Missing keys and conflicting sessions mean unknown."""
    locked=mirroring=None
    try:
        result=run(["/usr/sbin/ioreg","-n","Root","-d","1","-a"],
                   capture_output=True,timeout=0.5)
        if result.returncode==0 and not result.stderr:
            root=plistlib.loads(result.stdout)
            if isinstance(root,list) and len(root)==1:
                root=root[0]
            if not isinstance(root,dict):
                raise ValueError("Unexpected registry root")
            users=root["IOConsoleUsers"]
            if len(users)>1:
                users=[u for u in users if u.get("kCGSSessionOnConsoleKey") is True]
            user,=users
            value=user.get("CGSSessionScreenIsLocked")
            if type(value) is bool:
                locked=value
    except Exception:
        pass
    try:
        result=run(["/usr/bin/pgrep","-x","iPhone Mirroring"],
                   stdout=subprocess.DEVNULL,stderr=subprocess.PIPE,timeout=0.5)
        if not result.stderr and result.returncode in (0,1):
            mirroring=result.returncode==0
    except Exception:
        pass
    return locked,mirroring


class InboundEvidence:
    """One process per private receiver. Keep bounded per-delivery evidence across restarts."""
    deliveries={"snapshot","foreground","observerForeground","observerBackground","backgroundDelta",
                "protectedDataUnavailableRetry","protectedDataAvailable","scheduledRefresh"}

    def __init__(self,folder,probe=mac_state):
        self.folder=folder
        self.probe=probe
        self.lock=threading.Lock()
        self.next_delta=0

    def __call__(self,event):
        kind=event["delivery"]
        if kind not in self.deliveries:
            return
        with self.lock:
            # A burst of archive pages must not start two external commands per page.
            sample=kind!="backgroundDelta" or time.monotonic()>=self.next_delta
            if sample and kind=="backgroundDelta":
                self.next_delta=time.monotonic()+2
        locked=mirroring=sampled=None
        if sample:
            try:
                sampled=dt.datetime.now(dt.timezone.utc).isoformat()
                locked,mirroring=self.probe()
            except Exception:
                pass
        proof={key:event[key] for key in ("receivedAt","delivery","trigger","generatedAt","hasChanges")}
        proof.update(sampledAt=sampled,macLocked=locked,mirroringRunning=mirroring)
        raw=json.dumps(proof,sort_keys=True).encode()
        latest=self.folder/f"inbound-{kind}-latest.json"
        first=self.folder/f"inbound-{kind}-first-locked.json"
        with self.lock:
            if locked is True and mirroring is False and not first.exists() and not first.is_symlink():
                atomic_save(first,raw)
            if latest.is_symlink():
                return
            if latest.exists():
                try:
                    old=json.loads(latest.read_bytes())["receivedAt"]
                    if dt.datetime.fromisoformat(old)>=dt.datetime.fromisoformat(event["receivedAt"]):
                        return
                except (ValueError,KeyError,TypeError):
                    pass
            atomic_save(latest,raw)


def serve(addr):
    path = HOME/"snapshot.json"
    if path.is_symlink() or (path.exists() and (not path.is_file() or path.stat().st_mode & 0o077)):
        raise SystemExit("Unsafe snapshot path")
    write, agent = read("write.token"),read("read.token")
    if write == agent or len(write)!=64 or len(agent)!=64:
        raise SystemExit("Invalid token configuration")
    for name in ("server.pem","server.key"):
        read(name)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(HOME/"server.pem",HOME/"server.key")
    events=read("events.token") if (HOME/"events.token").exists() else None
    incoming=InboundEvidence(HOME) if events and ipaddress.ip_address(addr) in LAN else None
    handler=make_handler(path,write,agent,reader_address=addr,event_token=events,inbound=incoming)
    with LANServer((addr, PORT),handler) as server:
        server.context = context
        print("PilotMac private receiver ready",flush=True)
        server.serve_forever()


def pair():
    device = os.environ["PB_HEALTH_DEVICE_UDID"]
    bundle = os.environ.get("PB_HEALTH_BUNDLE_ID","org.pbhealth.personal")
    with tempfile.TemporaryDirectory(dir=HOME) as directory:
        status = Path(directory)/"phones.json"
        subprocess.run(["xcrun","devicectl","list","devices","--json-output",status],
                       capture_output=True,check=True)
        phones = json.loads(status.read_text())["result"]["devices"]
        selected = [p for p in phones if p["hardwareProperties"].get("udid")==device
                    and p["hardwareProperties"].get("productType")=="iPhone12,3"
                    and p["deviceProperties"].get("name")=="PilotPhone"
                    and p["deviceProperties"].get("developerModeStatus")=="enabled"
                    and p["connectionProperties"].get("pairingState")=="paired"
                    and p["connectionProperties"].get("transportType")=="wired"]
        if len(selected)!=1:
            raise SystemExit("Expected one wired, paired PilotPhone with Developer Mode enabled")
        anchor = ssl.PEM_cert_to_DER_cert(read("anchor.pem"))
        stage = Path(directory)/"PBHealth-pairing.json"
        stage.write_text(json.dumps(dict(token=read("write.token"),rootDER=base64.b64encode(anchor).decode())))
        result = subprocess.run(["xcrun","devicectl","device","copy","to","--device",device,
            "--domain-type","appDataContainer","--domain-identifier",bundle,"--source",stage,
            "--destination","Library/Caches/"+stage.name,"--timeout","30"],capture_output=True)
        if result.returncode:
            raise SystemExit("USB pairing transfer failed")
        print("Transferred pairing file. Awaiting explicit in-app approval.")


def record_evidence(folder, reference, result):
    # Retain one successful background receipt for each pilot, even if the next
    # foreground sync replaces the rolling snapshot. Never persist metric values.
    fields = ("validation","generatedAt","collectionTrigger","daysCovered","unmetChecks")
    proof = {k: result[k] for k in fields}
    proof.update(input="agentHTTPS", after=reference.isoformat())
    data = json.dumps(proof,sort_keys=True).encode()
    latest = folder/"pilot-latest.json"
    if latest.is_symlink() or not latest.exists() or latest.read_bytes()!=data:
        atomic_save(latest,data)
    if proof["validation"]=="PASS" and proof["collectionTrigger"]=="observerBackground":
        stamp = reference.astimezone(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        path = folder/("pilot-background-"+stamp+".json")
        if not path.exists() and not path.is_symlink():
            atomic_save(path,data)


def retain_build_check(folder, snapshot, now=None):
    """Retain the first genuine background pass after each verified wireless launch."""
    from contract import timestamp
    from verify_pilot import audit
    renew=folder/"renew"
    installed=renew/"installed.json"
    try:
        if renew.is_symlink() or installed.is_symlink() or not installed.is_file():
            return
        state=json.loads(installed.read_bytes())
        build=state["build"]
        if type(build) is not int or build<1 or state.get("launchPending") is not False:
            return
        wireless=renew/f"wireless-{build}.json"
        if wireless.is_symlink(): return
        launch=json.loads(wireless.read_bytes())
        if (launch.get("build")!=build or launch.get("status")!="installed_launched"
                or not launch.get("started") or launch["started"]!=state.get("started")):
            return
        after=timestamp(launch["verified"])
        if after<timestamp(launch["started"]): return
        path=folder/f"pilot-background-build-{build}.json"
        if path.is_symlink(): return
        if path.is_file():
            previous=path.read_bytes()
            old=json.loads(previous)
            if old.get("validation")=="PASS" or old.get("after")!=after.isoformat():
                return
        else: previous=None
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        # A missing or half-provisioned device must not disrupt the original pilot.
        return
    result=audit(snapshot,now=now,after=after,background=True)
    proof={k:result[k] for k in ("generatedAt","daysCovered","collectionTrigger","validation","unmetChecks")}
    proof.update(build=build,after=after.isoformat(),input="agentHTTPS")
    data=json.dumps(proof,sort_keys=True).encode()
    if data!=previous: atomic_save(path,data)


def record_sleep_check(folder,snapshot,now):
    """Match only this HTTPS snapshot. A protected retry keeps the original trigger."""
    from contract import timestamp
    from verify_pilot import night_sleep
    status=night_sleep(snapshot,now)
    trigger=status["trigger"]
    generated=timestamp(status["generatedAt"])
    status.update(input="agentHTTPS",checkedAt=now.isoformat(),inboundMatched=None,
                  delivery=None,receivedAt=None,macLocked=None,mirroringRunning=None)
    retry="protectedDataUnavailableRetry"
    kind=trigger or "snapshot"
    # A retry receipt may precede the best-effort Mac probe. Prefer it over
    # an older original delivery, but do not borrow that delivery's lock state.
    matches=[]
    for delivery,name in ((kind,f"inbound-{kind}-latest.json"),
                          (retry,f"inbound-{retry}-latest.json"),(retry,"sync-retry-latest.json")):
        path=folder/name
        try:
            info=path.lstat()
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink!=1 or info.st_uid!=os.getuid()
                    or info.st_mode & 0o077 or info.st_size>4096):
                continue
            proof=json.loads(path.read_bytes())
            received=timestamp(proof["receivedAt"])
            if (proof["delivery"]!=delivery or timestamp(proof["generatedAt"])!=generated
                    or not generated<=received<=now):
                continue
            if name.startswith("inbound-"):
                if proof["trigger"]!=trigger: continue
            else:
                proof={}  # The fallback receipt has no trigger or host evidence.
            matches.append((received,delivery,proof))
        except (OSError,ValueError,KeyError,TypeError,OverflowError):
            continue
    if matches:
        received,delivery,proof=max(matches,key=lambda m:(m[0],m[1]==retry))
        status.update(inboundMatched=True if proof else None,delivery=delivery,receivedAt=received.isoformat())
        for key in ("macLocked","mirroringRunning"):
            if type(proof.get(key)) is bool: status[key]=proof[key]
    path=folder/"sleep-latest.json"
    if path.is_symlink(): raise ValueError("Unsafe status destination")
    atomic_save(path,json.dumps(status,sort_keys=True).encode())
    return status["delivery"]


def check_background(addr, after):
    from contract import timestamp
    from pb_health_agent import load_snapshot
    from verify_pilot import audit
    reference = timestamp(after)
    os.environ["PB_HEALTH_READ_TOKEN"] = read("read.token")
    os.environ["PB_HEALTH_CA_FILE"] = str(HOME/"anchor.pem")
    snapshot = load_snapshot(url=f"https://{addr}:{PORT}/v1/snapshot")
    result = audit(snapshot,after=reference,background=True)
    record_evidence(HOME,reference,result)
    retain_build_check(HOME,snapshot)
    delivery=None
    try:
        delivery=record_sleep_check(HOME,snapshot,dt.datetime.now(dt.timezone.utc))
    except Exception:
        print("Sleep check deferred until next audit",file=sys.stderr)
    try:
        from local_view import refresh_dashboard
        refresh_dashboard(HOME,snapshot,delivery=delivery)
    except Exception:
        # Never suppress the HTTPS audit above or publish a half-rendered page.
        print("Dashboard deferred until next audit",file=sys.stderr)


def main():
    os.umask(0o077)
    p = argparse.ArgumentParser()
    p.add_argument("action",choices=["init","serve","pair","audit","check-background"])
    p.add_argument("--after")
    p.add_argument("--require-background",action="store_true")
    args = p.parse_args()
    addr = wifi()
    if args.action=="init":
        create(HOME,addr)
        return
    if HOME.is_symlink() or HOME.stat().st_mode & 0o077 or read("address")!=addr:
        raise SystemExit("Verify PilotMac private directory and original Wi-Fi address")
    if args.action=="serve":
        serve(addr)
    elif args.action=="pair":
        pair()
    elif args.action=="check-background":
        if not args.after: p.error("check-background requires --after")
        check_background(addr,args.after)
    else:
        command = [sys.executable, str(AGENT/"verify_pilot.py"),"--url",f"https://{addr}:{PORT}/v1/snapshot"]
        if args.after: command.extend(["--after",args.after])
        if args.require_background: command.append("--require-background")
        os.execve(sys.executable, command, {"PATH":os.environ["PATH"],
            "PB_HEALTH_READ_TOKEN":read("read.token"),"PB_HEALTH_CA_FILE":str(HOME/"anchor.pem")})


if __name__=="__main__":
    main()

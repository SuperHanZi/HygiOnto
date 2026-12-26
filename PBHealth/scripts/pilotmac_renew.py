"""PilotMac Personal Team renewal, pinned to one device and a reviewed source package."""
import argparse
import contextlib
import datetime as dt
import fcntl
import json
import os
from pathlib import Path
import plistlib
import re
import subprocess
import sys
import tempfile
import time

BUNDLE = "org.pbhealth.personal"
HOME = Path.home()/".pbhealth"/"renew"
CACHE = Path.home()/"Library/Developer/Xcode/UserData/Provisioning Profiles"
UTC = dt.timezone.utc
LABEL = "org.pbhealth.pilotmac.renew"


class Hold(Exception):
    """A short, non-sensitive reason safe for local status files."""


def now():
    return dt.datetime.now(UTC)


def due(expiry, clock):
    return expiry <= clock+dt.timedelta(hours=48)


def require_extension(old, fresh, clock):
    if fresh <= old or due(fresh, clock):
        raise Hold("profile_not_extended")


def require_wireless(d, cfg, usb):
    h = d.get("hardwareProperties",{})
    p = d.get("deviceProperties",{})
    c = d.get("connectionProperties",{})
    if (h.get("udid")!=cfg["udid"] or h.get("productType")!="iPhone12,3"
            or p.get("name")!="PilotPhone" or c.get("pairingState")!="paired"):
        raise Hold("wrong_device_or_pairing")
    if usb or c.get("transportType") not in ("localNetwork","wireless","network","wifi"):
        raise Hold("wifi_only")
    if c.get("tunnelState")!="connected" or p.get("developerModeStatus")!="enabled":
        raise Hold("developer_connection_unavailable")


def require_profile(profile,cfg,signed):
    ent=profile.get("Entitlements",{})
    if not profile.get("LocalProvision") or cfg["udid"] not in profile.get("ProvisionedDevices",[]):
        raise Hold("wrong_device_profile")
    for key,value in {"application-identifier":cfg["team"]+"."+BUNDLE,
                      "com.apple.developer.team-identifier":cfg["team"],
                      "com.apple.developer.healthkit":True,
                      "com.apple.developer.healthkit.background-delivery":True,
                      "get-task-allow":True}.items():
        if ent.get(key)!=value or signed.get(key)!=value:
            raise Hold("entitlement_mismatch")


def atomic(path,data):
    with tempfile.NamedTemporaryFile(dir=path.parent,delete=False) as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(f.name,path)


def save(name,value):
    atomic(HOME/name,(json.dumps(value,sort_keys=True,indent=2)+"\n").encode())


def read(name):
    path=HOME/name
    if path.is_symlink() or path.stat().st_mode & 0o077:
        raise Hold("unsafe_local_file")
    return json.loads(path.read_text())


def command(args,reason,timeout=30):
    try:
        r=subprocess.run(args,capture_output=True,timeout=timeout)
    except subprocess.TimeoutExpired:
        raise Hold(reason+"_timeout") from None
    if r.returncode:
        if reason=="build":
            output=r.stdout+r.stderr
            if any(x in output for x in (b"No Accounts",b"Xcode-Username",b"session has expired",b"Unable to log in")):
                raise Hold("xcode_sign_in_required")
            if b"provisioning profile" in output:
                raise Hold("provisioning_failed")
        raise Hold(reason)
    return r.stdout


def device(cfg,*args,timeout=20):
    with tempfile.TemporaryDirectory(dir=HOME) as tmp:
        result=Path(tmp)/"out.json"
        # process launch treats everything after the bundle ID as app arguments.
        command(["xcrun","devicectl","device",*args[:2],"--device",cfg["udid"],
                 "--timeout",str(timeout),"-j",result,*args[2:]],
                "device_"+args[0]+"_"+args[1],timeout+10)
        return json.loads(result.read_bytes())["result"]


def usb_present(udid):
    data=command(["ioreg","-p","IOUSB","-l","-w0"],"usb_check").decode(errors="ignore")
    if "IORegistry" not in data and "Root" not in data:
        raise Hold("usb_tree_unavailable")
    return udid.lower().replace("-","") in data.lower().replace("-","")


def connected(cfg):
    if usb_present(cfg["udid"]):
        raise Hold("wifi_only")
    lock=device(cfg,"info","lockState")
    details=device(cfg,"info","details")
    require_wireless(details,cfg,usb_present(cfg["udid"]))
    if not lock.get("unlockedSinceBoot"):
        raise Hold("first_unlock_required")
    return details["connectionProperties"]["transportType"]


def installed(cfg):
    apps=device(cfg,"info","apps","--bundle-id",BUNDLE)["apps"]
    if (len(apps)!=1 or apps[0].get("bundleIdentifier")!=BUNDLE
            or apps[0].get("version")!=cfg["version"] or not apps[0].get("builtByDeveloper")):
        raise Hold("app_not_found_or_version_changed")
    return int(apps[0]["bundleVersion"])


def inspect_app(app,cfg,build):
    command(["codesign","--verify","--strict",app],"codesign_verify")
    info=plistlib.loads((app/"Info.plist").read_bytes())
    if (info["CFBundleIdentifier"]!=BUNDLE or info["CFBundleShortVersionString"]!=cfg["version"]
            or info["CFBundleVersion"]!=str(build) or info["CFBundleSupportedPlatforms"]!=["iPhoneOS"]):
        raise Hold("unexpected_app")
    signed=plistlib.loads(command(["codesign","-d","--xml","--entitlements","-",app],"entitlements"))
    profile=plistlib.loads(command(["security","cms","-D","-i",app/"embedded.mobileprovision"],"profile"))
    require_profile(profile,cfg,signed)
    return profile["ExpirationDate"].replace(tzinfo=UTC),profile["UUID"]


@contextlib.contextmanager
def refresh_cache(uuid,expected):
    # Retain a recoverable copy. Only move the byte-identical PB Health cache entry.
    if not re.fullmatch(r"[a-zA-Z0-9-]+",uuid):
        raise Hold("bad_profile_name")
    path=CACHE/(uuid+".mobileprovision")
    backup=HOME/"cached"/path.name
    backup.parent.mkdir(mode=0o700,exist_ok=True)
    if path.is_symlink() or backup.is_symlink():
        raise Hold("unsafe_cache")
    moved=path.exists()
    if moved:
        if path.read_bytes()!=expected or (backup.exists() and backup.read_bytes()!=expected):
            raise Hold("profile_cache_changed")
        if not backup.exists():
            atomic(backup,expected)
        os.replace(path,backup)
    try:
        yield
    finally:
        # Never overwrite a profile created by Xcode in the meantime.
        if moved and backup.exists() and not path.exists() and backup.read_bytes()==expected:
            try:
                with path.open("xb") as f:
                    f.write(expected)
            except FileExistsError:
                pass


def build_app(cfg,build):
    derived=HOME/"derived"
    command(["xcodebuild","-project",HOME/"ios/PBHealth.xcodeproj","-scheme","PBHealth",
             "-configuration","Debug","-destination","platform=iOS,id="+cfg["udid"],
             "-destination-timeout","35","-derivedDataPath",derived,
             "-allowProvisioningUpdates","-allowProvisioningDeviceRegistration",
             "DEVELOPMENT_TEAM="+cfg["team"],"CODE_SIGN_STYLE=Automatic",
             "CURRENT_PROJECT_VERSION="+str(build),"PRODUCT_BUNDLE_IDENTIFIER="+BUNDLE,
             "build"],"build",360)
    return derived/"Build/Products/Debug-iphoneos/PBHealth.app"


def request_build(cfg,build,old,renew):
    # Xcode may deliver a fresh managed profile asynchronously, even after a
    # command-line account error. Never accept a successful build as proof of renewal.
    for delay in (0,8,20,45):
        if delay:
            time.sleep(delay)
            connected(cfg)
        try:
            app=build_app(cfg,build)
            expiry,uuid=inspect_app(app,cfg,build)
            if renew:
                require_extension(old,expiry,now())
            elif expiry<old:
                raise Hold("profile_regression")
            return app,expiry,uuid
        except Hold as exc:
            if delay==45 or str(exc) not in ("xcode_sign_in_required","provisioning_failed","profile_not_extended"):
                raise


def sync_confirmed(state):
    # The independent read-only PB Agent writes this receipt after an HTTPS fetch.
    # A new foreground packet confirms transport, not background Watch delivery.
    try:
        proof=json.loads((HOME.parent/"pilot-latest.json").read_text())
        missing=set(proof["unmetChecks"])
        return (proof["input"]=="agentHTTPS" and proof["daysCovered"]==30
                and proof["validation"] in ("PASS","PENDING")
                and missing.issubset({"new_watch_sample_not_confirmed","background_observer_not_confirmed"})
                and dt.datetime.fromisoformat(proof["generatedAt"].replace("Z","+00:00"))
                    > dt.datetime.fromisoformat(state["started"]))
    except (OSError,ValueError,KeyError,TypeError):
        return False


def update_sync(state,wait=0,*,external=False):
    receipt=read("wireless-"+str(state["build"])+".json")
    if external:
        # Installation and launch were checked locally. The independent host owns its receipt.
        receipt["agentReadback"]="external_unverified"
        state["syncPending"]=False
    else:
        until=time.monotonic()+wait
        while not sync_confirmed(state):
            if time.monotonic()>=until:
                receipt["agentReadback"]="pending"
                break
            time.sleep(2)
        else:
            receipt["agentReadback"]="confirmed"
            state["syncPending"]=False
    save("wireless-"+str(state["build"])+".json",receipt)
    save("installed.json",state)
    return receipt


def run(cfg,mode):
    external=cfg.get("externalAgent") is True
    state=read("installed.json")
    old=dt.datetime.fromisoformat(state["expires"])
    if mode=="scheduled" and not due(old,now()) and not state.get("launchPending"):
        if state.get("syncPending"):
            return update_sync(state,external=external)
        return {"status":"not_due","expires":state["expires"],"build":state["build"]}
    transport=connected(cfg)
    current=installed(cfg)
    if mode=="probe":
        return {"status":"wireless_ready","transport":transport,"build":current}
    if current!=state["build"]:
        # Reconcile a completed install if the connection dropped before read-back.
        if not (HOME/"candidate.json").exists():
            raise Hold("unexpected_installed_build")
        pending=read("candidate.json")
        if current!=pending["build"] or pending["previous"]!=state["build"]:
            raise Hold("unexpected_installed_build")
        app=HOME/"derived/Build/Products/Debug-iphoneos/PBHealth.app"
        expiry,uuid=inspect_app(app,cfg,current)
        if expiry.isoformat()!=pending["expires"] or uuid!=pending["uuid"]:
            raise Hold("candidate_mismatch")
        state=pending
        save("installed.json",state)
    if not state.get("launchPending"):
        test=mode=="redeploy"
        if test and due(old,now()):
            raise Hold("renew_instead")
        new=current+1
        cached=(HOME/(state["uuid"]+".mobileprovision")).read_bytes()
        with (contextlib.nullcontext() if test else refresh_cache(state["uuid"],cached)):
            app,expiry,uuid=request_build(cfg,new,old,not test)
        if not re.fullmatch(r"[0-9A-Fa-f-]{36}",uuid):
            raise Hold("bad_profile_name")
        atomic(HOME/(uuid+".mobileprovision"),(app/"embedded.mobileprovision").read_bytes())
        if connected(cfg)!=transport or installed(cfg)!=current:
            raise Hold("device_changed_before_install")
        state={"build":new,"previous":current,"expires":expiry.isoformat(),"uuid":uuid,
               "launchPending":True,"extended":expiry>old,"started":now().isoformat()}
        save("candidate.json",state)
        device(cfg,"install","app",str(app),timeout=120)
        if installed(cfg)!=new:
            raise Hold("install_readback_failed")
        save("installed.json",state)
    if connected(cfg)!=transport:
        raise Hold("transport_changed")
    device(cfg,"process","launch",BUNDLE)
    time.sleep(5)
    ps=device(cfg,"info","processes")
    if "PBHealth.app/PBHealth" not in json.dumps(ps):
        raise Hold("process_not_confirmed")
    if connected(cfg)!=transport or installed(cfg)!=state["build"]:
        raise Hold("wireless_readback_failed")
    state["launchPending"]=False
    state["syncPending"]=True
    receipt={k:state[k] for k in ("started","build","expires","extended")}
    receipt.update(status="installed_launched",transport=transport,verified=now().isoformat())
    save("wireless-"+str(state["build"])+".json",receipt)
    return update_sync(state,wait=0 if external else 50,external=external)


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("action",choices=("probe","scheduled","renew","redeploy"))
    args=parser.parse_args()
    os.umask(0o077)
    if HOME.is_symlink() or HOME.stat().st_mode & 0o077:
        raise SystemExit("Private deployment directory required")
    with (HOME/"lock").open("a") as lock:
        try:
            fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit("renewal_in_progress")
        try:
            receipt=run(read("config.json"),args.action)
        except Hold as exc:
            receipt={"status":"pending","reason":str(exc)}
        except Exception as exc:
            receipt={"status":"pending","reason":type(exc).__name__}
        receipt["checked"]=now().isoformat()
        receipt["action"]=args.action
        save("last-"+args.action+".json",receipt)
        print(json.dumps(receipt))
        if receipt["status"]=="pending":
            raise SystemExit(2)


if __name__=="__main__":
    main()

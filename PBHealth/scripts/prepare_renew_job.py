"""Install an immutable release snapshot for one user's renewal job. Never store credentials."""
import json
import os
from pathlib import Path
import plistlib
import re
import shutil
import subprocess
import sys
import tempfile

import pilotmac_renew as r


def job(folder, python):
    return dict(Label=r.LABEL,RunAtLoad=True,StartInterval=3600,ProcessType="Background",
                ThrottleInterval=60,Umask=0o077,ProgramArguments=[
                    python,"-I","-B",str(folder/"pilotmac_renew.py"),"scheduled"],
                EnvironmentVariables={"PATH":"/usr/bin:/bin:/usr/sbin:/sbin",
                                      "DEVELOPER_DIR":"/Applications/Xcode.app/Contents/Developer"})


def stage():
    os.umask(0o077)
    root=Path(__file__).resolve().parents[1]
    home=r.HOME
    plist=Path.home()/"Library/LaunchAgents"/(r.LABEL+".plist")
    if home.exists() or home.is_symlink() or plist.exists() or plist.is_symlink():
        raise SystemExit("Existing deployment, inspect it before updating.")
    if home.parent.is_symlink() or home.parent.stat().st_mode & 0o077:
        raise SystemExit("Private PilotMac home required")
    build=root/".local-build"
    # The USB identity previously verified for this install is the trust anchor.
    d=json.loads((build/"live-device.json").read_bytes())["result"]
    if (d["deviceProperties"]["name"]!="PilotPhone" or d["hardwareProperties"]["productType"]!="iPhone12,3"
        or d["connectionProperties"]["transportType"]!="wired"
        or d["connectionProperties"]["pairingState"]!="paired"):
        raise SystemExit("Verified PilotPhone USB baseline missing")
    team=re.fullmatch(r"\s*DEVELOPMENT_TEAM\s*=\s*([A-Z0-9]{10})\s*",(build/"Signing.local.xcconfig").read_text())
    if not team:
        raise SystemExit("Expected local team configuration")
    cfg={"udid":d["hardwareProperties"]["udid"],"team":team[1],"version":"0.1.1"}
    app=build/"iphone/Build/Products/Debug-iphoneos/PBHealth.app"
    n=int(plistlib.loads((app/"Info.plist").read_bytes())["CFBundleVersion"])
    expiry,uuid=r.inspect_app(app,cfg,n)
    if not re.fullmatch(r"[0-9A-Fa-f-]{36}",uuid):
        raise SystemExit("Invalid baseline profile")
    # The reviewed Git tree supplies the build inputs, including the dynamic build number.
    paths=subprocess.check_output(["git","ls-files","ios","scripts/pilotmac_renew.py"],cwd=root,text=True).splitlines()
    paths=[p for p in paths if p!="ios/generate_project.py"]
    if "scripts/pilotmac_renew.py" not in paths or subprocess.call(["git","diff","--quiet","HEAD","--",*paths],cwd=root):
        raise SystemExit("Commit and verify the intended inputs first")
    cfg["revision"]=subprocess.check_output(["git","rev-parse","HEAD"],cwd=root,text=True).strip()
    with tempfile.TemporaryDirectory(dir=home.parent) as tmp:
        out=Path(tmp)/"release"
        out.mkdir(mode=0o700)
        for rel in paths:
            source=root/rel
            if source.is_symlink() or not source.is_file():
                raise SystemExit("Unexpected build input")
            target=out/(rel if rel.startswith("ios/") else source.name)
            target.parent.mkdir(parents=True,exist_ok=True)
            target.write_bytes(subprocess.check_output(["git","show",cfg["revision"]+":PBHealth/"+rel],cwd=root))
        (out/"config.json").write_text(json.dumps(cfg))
        (out/"installed.json").write_text(json.dumps(dict(build=n,expires=expiry.isoformat(),uuid=uuid)))
        shutil.copyfile(app/"embedded.mobileprovision",out/(uuid+".mobileprovision"))
        out.rename(home)
    try:
        if r.installed(cfg)!=n:
            raise SystemExit("Device does not match baseline build")
    except r.Hold as exc:
        raise SystemExit("Cannot verify baseline: "+str(exc))
    plist.parent.mkdir(parents=True,exist_ok=True)
    with plist.open("xb") as f:
        plistlib.dump(job(home,sys.executable),f)
    print("Pinned deployment",cfg["revision"][:10],"build",n,"expires",expiry.isoformat())


if __name__=="__main__":
    stage()

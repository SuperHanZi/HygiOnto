"""Stage per-user launchd jobs. Does not load them or replace prior deployments."""
import argparse
import datetime as dt
import os
from pathlib import Path
import plistlib
import sys
import zipfile


def stage(home, jobs, after):
    root = Path(__file__).resolve().parents[1]
    folder = home/".pbhealth"
    if folder.is_symlink() or folder.stat().st_mode & 0o077:
        raise ValueError("Private PilotMac folder required")
    reference = dt.datetime.fromisoformat(after.replace("Z","+00:00"))
    if reference.tzinfo is None or reference >= dt.datetime.now(dt.timezone.utc):
        raise ValueError("Expected an earlier snapshot timestamp with timezone")
    runtime = folder/"pilotmac-pilot-v011.pyz"
    jobs.mkdir(mode=0o700,parents=True,exist_ok=True)
    files = {k:jobs/f"org.pbhealth.pilotmac.{k}.plist" for k in ("receiver","audit")}
    if any(path.exists() or path.is_symlink() for path in [runtime,*files.values()]):
        raise FileExistsError("Existing service or runtime. Inspect before updating.")
    with zipfile.ZipFile(runtime,"x",compression=zipfile.ZIP_DEFLATED) as z:
        for mod in ("contract","pb_health_agent","receiver","verify_pilot","history_store","local_view","strength","source_review","place_review"):
            z.write(root/"agent"/(mod+".py"),mod+".py")
        z.write(root/"scripts/pilotmac_private.py","pilotmac_private.py")
        z.writestr("__main__.py",
            "import sys\nfrom pilotmac_private import main\n"
            "if sys.argv[1] not in ('serve','check-background'): raise SystemExit(2)\nmain()\n")
    for name,path in files.items():
        command = [sys.executable,"-I","-B","-u",str(runtime)]
        spec = dict(Label=path.stem,ProgramArguments=command,RunAtLoad=True,
                    ProcessType="Background",Umask=0o077,ThrottleInterval=30,
                    EnvironmentVariables={"PATH":"/usr/bin:/bin:/usr/sbin:/sbin"})
        if name=="receiver":
            command.append("serve")
            spec["KeepAlive"]={"SuccessfulExit":False}
        else:
            command.extend(["check-background","--after",after])
            spec.update(WatchPaths=[str(folder/"snapshot.json")],StartInterval=120)
        with path.open("xb") as out:
            plistlib.dump(spec,out)


if __name__=="__main__":
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--after",required=True)
    args = parser.parse_args()
    stage(Path.home(),Path.home()/"Library/LaunchAgents",args.after)

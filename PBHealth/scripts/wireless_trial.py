"""One-time, time-limited wireless qualification. Runs independently of hourly renewal."""
import argparse
import datetime as dt
import os
from pathlib import Path
import subprocess
import sys
import time

sys.path.insert(0,str(Path(__file__).resolve().parent))
import pilotmac_renew as r


def step(baseline, deadline):
    if r.now()>=deadline:
        return "expired",True
    state=r.read("installed.json")
    cfg=r.read("config.json")
    if state["build"] not in (baseline,baseline+1):
        return "baseline_changed",True
    if state["build"]==baseline+1 and not state.get("launchPending"):
        receipt=r.read("wireless-"+str(state["build"])+".json")
        if receipt.get("status")!="installed_launched" or not receipt.get("extended"):
            return "review_install_receipt",True
        if receipt.get("agentReadback")=="confirmed":
            return "passed",True
        # Use the locked scheduled runner to reconcile a delayed PB Agent receipt.
        mode="scheduled"
    else:
        if r.usb_present(cfg["udid"]):
            return "waiting_for_unplug",False
        r.connected(cfg)
        if r.device(cfg,"info","lockState").get("passcodeRequired"):
            return "unlock_required",False
        mode="renew"
    result=subprocess.run([sys.executable,"-I","-B",str(r.HOME/"pilotmac_renew.py"),mode],
                          capture_output=True,timeout=1900)
    if result.returncode!=0:
        if not (r.HOME/("last-"+mode+".json")).exists():
            return "runner_not_ready",False
        reason=r.read("last-"+mode+".json").get("reason","runner_busy")
        return reason,reason in {"wrong_device_or_pairing","profile_cache_changed","entitlement_mismatch",
                                 "unexpected_app","wrong_device_profile","unexpected_installed_build"}
    current=r.read("installed.json")
    if current["build"]==baseline+1 and not current.get("launchPending"):
        receipt=r.read("wireless-"+str(current["build"])+".json")
        if (receipt.get("status")=="installed_launched" and receipt.get("agentReadback")=="confirmed"
                and receipt.get("extended")):
            return "passed",True
    return "waiting_for_agent",False


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("--baseline",type=int,required=True)
    parser.add_argument("--until",required=True)
    args=parser.parse_args()
    deadline=dt.datetime.fromisoformat(args.until)
    if deadline.tzinfo is None or deadline>r.now()+dt.timedelta(hours=24):
        raise SystemExit("Expected a deadline within 24 hours")
    os.umask(0o077)
    last=None
    while True:
        try:
            status,done=step(args.baseline,deadline)
        except r.Hold as exc:
            status,done=str(exc),False
        except Exception as exc:
            status,done=type(exc).__name__,True
        if status!=last or done:
            r.save("trial.json",dict(status=status,finished=done,checked=r.now().isoformat(),
                                      until=deadline.isoformat(),baseline=args.baseline))
            last=status
        if done:
            return 0 if status=="passed" else 2
        time.sleep(15 if status in ("waiting_for_unplug","unlock_required","waiting_for_agent") else 120)


if __name__=="__main__":
    sys.exit(main())

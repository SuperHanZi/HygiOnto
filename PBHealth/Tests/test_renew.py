"""Renewal gates use synthetic identifiers only."""
import datetime as dt
import pathlib
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]/"scripts"))
import pilotmac_renew as renew

NOW = dt.datetime(2026, 1, 2, tzinfo=dt.timezone.utc)
CFG = {"udid":"phone", "team":"dev", "version":"0.1.1"}
GOOD = {"hardwareProperties":{"udid":"phone","productType":"iPhone12,3"},
        "deviceProperties":{"name":"PilotPhone","developerModeStatus":"enabled"},
        "connectionProperties":{"transportType":"localNetwork","pairingState":"paired",
                                "tunnelState":"connected"}}


class RenewalTests(unittest.TestCase):
    def test_launch_options_precede_app_identifier(self):
        def capture(argv,reason,timeout):
            self.assertEqual(argv[:5],["xcrun","devicectl","device","process","launch"])
            self.assertEqual(argv[-1],renew.BUNDLE)
            self.assertEqual(argv[argv.index("--device")+1],CFG["udid"])
            pathlib.Path(argv[argv.index("-j")+1]).write_text('{"result":{}}')
        with tempfile.TemporaryDirectory() as tmp, patch.object(renew,"HOME",pathlib.Path(tmp)), patch.object(renew,"command",capture):
            self.assertEqual(renew.device(CFG,"process","launch",renew.BUNDLE),{})

    def test_wireless_only(self):
        renew.require_wireless(GOOD, CFG, False)
        with self.assertRaises(renew.Hold):
            renew.require_wireless(GOOD, CFG, True)
        for field, change in (("connectionProperties",{"transportType":"wired"}),
                              ("connectionProperties",{"transportType":"unknown"}),
                              ("connectionProperties",{"pairingState":"unpaired"}),
                              ("connectionProperties",{"tunnelState":"unavailable"}),
                              ("deviceProperties",{"developerModeStatus":"disabled"}),
                              ("deviceProperties",{"name":"OtherPhone"}),
                              ("hardwareProperties",{"udid":"other"})):
            with self.subTest(change=change), self.assertRaises(renew.Hold):
                renew.require_wireless({**GOOD,field:{**GOOD[field],**change}}, CFG, False)

    def test_agent_readback_is_new_and_covers_core_metrics(self):
        import json
        with tempfile.TemporaryDirectory() as tmp, patch.object(renew,"HOME",pathlib.Path(tmp)/"renew"):
            target=pathlib.Path(tmp)/"pilot-latest.json"
            state={"started": NOW.isoformat()}
            good={"input":"agentHTTPS","daysCovered":30,"validation":"PENDING",
                  "unmetChecks":["background_observer_not_confirmed","new_watch_sample_not_confirmed"],
                  "generatedAt":(NOW+dt.timedelta(minutes=1)).isoformat()}
            self.assertFalse(renew.sync_confirmed(state))
            for change in ({"input":"localFile"},{"daysCovered":29},{"generatedAt":NOW.isoformat()},
                           {"unmetChecks":["core_metrics_missing_or_not_authorized"]}):
                target.write_text(json.dumps({**good,**change}))
                self.assertFalse(renew.sync_confirmed(state))
            target.write_text(json.dumps(good))
            self.assertTrue(renew.sync_confirmed(state))

    def test_not_due_does_not_contact_phone(self):
        state={"build":2,"expires":(NOW+dt.timedelta(days=5)).isoformat()}
        with patch.object(renew,"read",return_value=state),patch.object(renew,"now",return_value=NOW), \
             patch.object(renew,"connected") as connect:
            self.assertEqual(renew.run(CFG,"scheduled")["status"],"not_due")
            connect.assert_not_called()

    def test_due_on_wrong_transport_never_builds(self):
        state={"build":2,"expires":NOW.isoformat()}
        with patch.object(renew,"read",return_value=state),patch.object(renew,"now",return_value=NOW), \
             patch.object(renew,"usb_present",return_value=True),patch.object(renew,"build_app") as build:
            with self.assertRaises(renew.Hold):
                renew.run(CFG,"scheduled")
            build.assert_not_called()

    def test_xcode_late_profile(self):
        fresh=NOW+dt.timedelta(days=7)
        old=NOW+dt.timedelta(days=1)
        with patch.object(renew,"now",return_value=NOW),patch.object(renew.time,"sleep"), \
             patch.object(renew,"connected") as check, \
             patch.object(renew,"build_app",side_effect=[renew.Hold("xcode_sign_in_required"), "app","app"]), \
             patch.object(renew,"inspect_app",side_effect=[(old,"old"),(fresh,"new")]):
            self.assertEqual(renew.request_build(CFG,3,old,True), ("app",fresh,"new"))
            self.assertEqual(check.call_count,2)

    def test_no_retry_bad_signature(self):
        with patch.object(renew,"build_app",return_value="app") as build, \
             patch.object(renew,"inspect_app",side_effect=renew.Hold("entitlement_mismatch")):
            with self.assertRaises(renew.Hold):
                renew.request_build(CFG,3,NOW,True)
            self.assertEqual(build.call_count,1)

    def test_due(self):
        self.assertFalse(renew.due(NOW+dt.timedelta(hours=49),NOW))
        self.assertTrue(renew.due(NOW+dt.timedelta(hours=48),NOW))
        self.assertTrue(renew.due(NOW-dt.timedelta(days=1),NOW))

    def test_no_false_extension(self):
        old=NOW+dt.timedelta(days=1)
        for expiry in (old, old-dt.timedelta(seconds=1), old+dt.timedelta(minutes=2)):
            with self.assertRaises(renew.Hold):
                renew.require_extension(old,expiry,NOW)
        renew.require_extension(old,NOW+dt.timedelta(days=7),NOW)

    def test_reject_other_app_or_device(self):
        ent={"application-identifier":"dev."+renew.BUNDLE,"com.apple.developer.team-identifier":"dev",
             "com.apple.developer.healthkit":True,"com.apple.developer.healthkit.background-delivery":True,
             "get-task-allow":True}
        p={"Entitlements":ent,"LocalProvision":True,"ProvisionedDevices":["phone"]}
        renew.require_profile(p,CFG,ent)
        for bad in ({**p,"ProvisionedDevices":["other"]},{**p,"LocalProvision":False},
                    {**p,"Entitlements":{**ent,"com.apple.developer.healthkit":False}}):
            with self.assertRaises(renew.Hold):
                renew.require_profile(bad,CFG,ent)
        with self.assertRaises(renew.Hold):
            renew.require_profile(p,CFG,{**ent,"application-identifier":"dev.other"})

    def test_only_restore_own_cached_profile_on_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder=pathlib.Path(tmp)
            cache=folder/"cache"
            cache.mkdir()
            own=cache/"own.mobileprovision"
            own.write_bytes(b"original")
            other=cache/"other.mobileprovision"
            other.write_bytes(b"other")
            with patch.object(renew,"CACHE",cache), patch.object(renew,"HOME",folder):
                with self.assertRaises(RuntimeError):
                    with renew.refresh_cache("own",b"original"):
                        self.assertFalse(own.exists())
                        self.assertTrue(other.exists())
                        raise RuntimeError("offline")
                self.assertEqual(own.read_bytes(),b"original")
                with renew.refresh_cache("own",b"original"):
                    own.write_bytes(b"replacement")
                self.assertEqual(own.read_bytes(),b"replacement")
                self.assertEqual(other.read_bytes(),b"other")

    def test_wrong_cached_bytes_never_moved(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder=pathlib.Path(tmp)
            f=folder/"own.mobileprovision"
            f.write_bytes(b"other")
            with patch.object(renew,"CACHE",folder), patch.object(renew,"HOME",folder):
                with self.assertRaises(renew.Hold):
                    with renew.refresh_cache("own",b"original"):
                        self.fail()
            self.assertEqual(f.read_bytes(),b"other")

    def test_trial_times_out_without_touching_phone(self):
        import wireless_trial
        with patch.object(renew,"now",return_value=NOW),patch.object(renew,"device") as phone:
            self.assertEqual(wireless_trial.step(2,NOW),("expired",True))
            phone.assert_not_called()

    def test_trial_waits_and_passes_without_duplicate_install(self):
        import wireless_trial
        deadline=NOW+dt.timedelta(hours=2)
        with patch.object(renew,"now",return_value=NOW),patch.object(renew,"read",side_effect=[
                {"build":2},CFG,{"build":3,"launchPending":False},CFG,
                {"extended":True,"status":"installed_launched","agentReadback":"confirmed"}]), \
             patch.object(renew,"usb_present",return_value=True),patch.object(wireless_trial.subprocess,"run") as cmd:
            self.assertEqual(wireless_trial.step(2,deadline),("waiting_for_unplug",False))
            self.assertEqual(wireless_trial.step(2,deadline),("passed",True))
            cmd.assert_not_called()

    def test_trial_declines_different_installed_build(self):
        import wireless_trial
        with patch.object(renew,"now",return_value=NOW),patch.object(renew,"read",side_effect=[{"build":7},CFG]):
            self.assertEqual(wireless_trial.step(2,NOW+dt.timedelta(hours=2)),("baseline_changed",True))

    def test_external_agent_skips_pending_local_receipt(self):
        state={"build":12,"expires":(NOW+dt.timedelta(days=5)).isoformat(),"syncPending":True}
        with patch.object(renew,"read",side_effect=[state,{"status":"installed_launched"}]), \
             patch.object(renew,"now",return_value=NOW), patch.object(renew,"save"), \
             patch.object(renew,"sync_confirmed",return_value=True) as local, \
             patch.object(renew,"connected") as connect:
            result=renew.run({**CFG,"externalAgent":True},"scheduled")
            self.assertEqual(result["agentReadback"],"external_unverified")
            self.assertFalse(state["syncPending"])
            local.assert_not_called()
            connect.assert_not_called()

    def test_external_agent_still_requires_launch_and_process(self):
        for launched in (True, False):
            state={"build":12,"expires":(NOW+dt.timedelta(days=5)).isoformat(),
                   "launchPending":True,"started":NOW.isoformat(),"extended":True}
            with patch.object(renew,"read",side_effect=[state,{"status":"installed_launched"}]), \
                 patch.object(renew,"now",return_value=NOW), patch.object(renew,"save"), \
                 patch.object(renew,"sync_confirmed",return_value=True) as local, \
                 patch.object(renew,"installed",return_value=12) as installed, \
                 patch.object(renew,"connected",return_value="wireless"), \
                 patch.object(renew.time,"sleep") as wait, \
                 patch.object(renew,"device",side_effect=[{},["PBHealth.app/PBHealth"] if launched else []]):
                if launched:
                    result=renew.run({**CFG,"externalAgent":True},"scheduled")
                    self.assertEqual(result["agentReadback"],"external_unverified")
                    self.assertEqual(installed.call_count,2)
                else:
                    with self.assertRaisesRegex(renew.Hold,"process_not_confirmed"):
                        renew.run({**CFG,"externalAgent":True},"scheduled")
                wait.assert_called_once_with(5)
                local.assert_not_called()

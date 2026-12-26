import datetime as dt
import pathlib
import sys
import unittest
sys.path.insert(0,str(pathlib.Path(__file__).resolve().parents[1]/"agent"))
from verify_pilot import audit

NOW=dt.datetime(2026,12,23,8,30,tzinfo=dt.timezone.utc)
def fixture(trigger="foreground", watch=True, omit_steps=False):
    def reading(value,unit,kinds=None):
        return dict(value=value,unit=unit,state="observed",method="test",sourceProductKinds=kinds)
    # Synthetic, historical fixture: not a physical iPhone receipt.
    row={"sleep_night_window":reading(390,"min",["AppleWatch"] if watch else ["Unknown"]),
         "hrv_sdnn":reading(50,"ms",["AppleWatch"] if watch else ["iPhone"]),
         "resting_hr":reading(65,"bpm")}
    if not omit_steps:
        row["steps"]=reading(1000,"steps")
    return {"schemaVersion":"0.1","source":"HealthKit","generatedAt":NOW.isoformat(),
            "timeZone":"Asia/Shanghai","collectionTrigger":trigger,
            "days":[{"date":(NOW.date()-dt.timedelta(days=i)).isoformat(),"partial":False,"metrics":{}}
                    for i in range(29,0,-1)]+[{"date":"2026-12-23","partial":True,"metrics":row}]}

class PilotTests(unittest.TestCase):
    def test_night_requires_today_sleep_not_general_background_success(self):
        from verify_pilot import night_sleep
        packet=fixture("observerBackground")
        row=packet["days"][-1]["metrics"]
        row["hrv_sdnn"]["latestWatchSampleEnd"]=NOW.isoformat()
        row["sleep_nap_window"]=dict(row["sleep_night_window"],latestWatchSampleEnd=NOW.isoformat())
        packet["days"][-2]["metrics"]["sleep_night_window"]=dict(row["sleep_night_window"],
            latestWatchSampleEnd="2026-12-22T02:00:00Z")
        self.assertEqual(audit(packet,NOW,NOW-dt.timedelta(minutes=1),True)["validation"],"PASS")
        self.assertEqual(night_sleep(packet,NOW)["watchSleep"],"unknown")
        sleep=row["sleep_night_window"]
        for end,expected in (("2026-12-22T10:00:00Z","unknown"),("2026-12-22T10:00:01Z","received"),
                             ("2026-12-23T04:00:00Z","received"),("2026-12-23T04:00:01Z","unknown")):
            sleep["latestWatchSampleEnd"]=end
            self.assertEqual(night_sleep(packet,NOW)["watchSleep"],expected)
        sleep["latestWatchSampleEnd"]="2026-12-23T00:00:00Z"
        self.assertEqual(night_sleep(packet,NOW.replace(hour=16))["watchSleep"],"unknown")
        sleep["sourceProductKinds"]=["iPhone"]
        self.assertEqual(night_sleep(packet,NOW)["watchSleep"],"unknown")
        sleep.update(sourceProductKinds=["AppleWatch"],state="noData")
        self.assertEqual(night_sleep(packet,NOW)["watchSleep"],"unknown")

    def test_early_sleep_stays_partial_until_snapshot_covers_noon(self):
        from verify_pilot import night_sleep
        packet=fixture()
        morning=NOW.replace(hour=1)
        packet["generatedAt"]=morning.isoformat()
        packet["days"][-1]["metrics"]["sleep_night_window"]["latestWatchSampleEnd"]="2026-12-23T07:30:00+08:00"
        self.assertEqual(night_sleep(packet,morning)["watchSleep"],"partial")
        self.assertEqual(night_sleep(packet,NOW)["watchSleep"],"partial")
        self.assertEqual(night_sleep(packet,morning-dt.timedelta(seconds=1))["watchSleep"],"unknown")
        self.assertEqual(night_sleep(packet,NOW.replace(hour=16))["day"],"2026-12-24")

    def test_short_snapshot_is_not_full_pilot(self):
        packet=fixture()
        packet["days"]=packet["days"][-1:]
        self.assertIn("incomplete_30_day_window",audit(packet,now=NOW)["unmetChecks"])
    def test_ready_metadata_only(self):
        result=audit(fixture(),now=NOW)
        self.assertEqual(result["validation"],"PASS")
        self.assertNotIn("value",str(result))
    def test_no_watch(self):
        result=audit(fixture(watch=False),now=NOW)
        self.assertIn("watch_source_provenance_not_confirmed",result["unmetChecks"])
    def test_missing_core(self):
        result=audit(fixture(omit_steps=True),now=NOW)
        self.assertIn("steps",result["missingCoreMetrics"])
        self.assertEqual(result["validation"],"PENDING")
    def test_background(self):
        initial=NOW-dt.timedelta(minutes=30)
        payload=fixture()
        payload["days"][-1]["metrics"]["hrv_sdnn"]["latestWatchSampleEnd"]=NOW.isoformat()
        self.assertEqual(audit(payload,now=NOW,after=initial,background=True)["validation"],"PENDING")
        payload["collectionTrigger"]="observerBackground"
        self.assertEqual(audit(payload,now=NOW,after=initial,background=True)["validation"],"PASS")
        self.assertIn("initial_snapshot_time_required",audit(payload,now=NOW,background=True)["unmetChecks"])
    def test_background_repackaged_history_stays_pending(self):
        initial=NOW-dt.timedelta(minutes=5)
        payload=fixture("observerBackground")
        for end in (None,initial,initial-dt.timedelta(hours=1)):
            if end:
                payload["days"][-1]["metrics"]["hrv_sdnn"]["latestWatchSampleEnd"]=end.isoformat()
            result=audit(payload,now=NOW,after=initial,background=True)
            self.assertIn("new_watch_sample_not_confirmed",result["unmetChecks"])
    def test_invalid_watch_evidence(self):
        for watch,end in ((False,NOW),(True,NOW+dt.timedelta(minutes=1))):
            payload=fixture(watch=watch)
            payload["days"][-1]["metrics"]["hrv_sdnn"]["latestWatchSampleEnd"]=end.isoformat()
            with self.assertRaises(ValueError):audit(payload,now=NOW)
    def test_not_newer(self):
        self.assertEqual(audit(fixture(),now=NOW,after=NOW)["validation"],"PENDING")
    def test_foreground_sync_needs_new_watch_evidence_after_reference(self):
        initial=NOW-dt.timedelta(minutes=30)
        payload=fixture()
        reading=payload["days"][-1]["metrics"]["hrv_sdnn"]
        for end in (None,initial-dt.timedelta(minutes=5),initial):
            if end is not None:
                reading["latestWatchSampleEnd"]=end.isoformat()
            result=audit(payload,now=NOW,after=initial)
            self.assertIn("new_watch_sample_not_confirmed",result["unmetChecks"])
        reading["latestWatchSampleEnd"]=NOW.isoformat()
        self.assertEqual(audit(payload,now=NOW,after=initial)["validation"],"PASS")
    def test_stale(self):
        self.assertIn("snapshot_not_fresh",audit(fixture(),now=NOW+dt.timedelta(hours=3))["unmetChecks"])
    def test_recovery_is_never_a_background_observer(self):
        packet=fixture("observerBackground")
        packet["days"][-1]["metrics"]["hrv_sdnn"]["latestWatchSampleEnd"]=NOW.isoformat()
        packet["recoveryTrigger"]="protectedDataAvailable"
        with self.assertRaises(ValueError):
            audit(packet,now=NOW)
        del packet["collectionTrigger"]
        for trigger in ("protectedDataAvailable","scheduledRefresh"):
            packet["recoveryTrigger"]=trigger
            proof=audit(packet,now=NOW,after=NOW-dt.timedelta(minutes=2),background=True)
            self.assertEqual(proof["collectionTrigger"],trigger)
            self.assertEqual(proof["unmetChecks"],["background_observer_not_confirmed"])
        packet["recoveryTrigger"]="observerBackground"
        with self.assertRaises(ValueError):
            audit(packet,now=NOW)

    def test_invalid_trigger(self):
        with self.assertRaises(ValueError):audit(fixture("unknown"),now=NOW)
    def test_invalid_product_kind(self):
        payload=fixture()
        payload["days"][-1]["metrics"]["hrv_sdnn"]["sourceProductKinds"]=["watch-serial-number"]
        with self.assertRaises(ValueError):audit(payload,now=NOW)

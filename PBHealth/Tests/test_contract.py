import copy, datetime as dt, json, os, pathlib, sys, tempfile, unittest
sys.path.insert(0,str(pathlib.Path(__file__).resolve().parents[1]/"agent"))
from contract import report,validate
from receiver import atomic_save
def fixture():
    start=dt.date(2026,12,15)
    return {"schemaVersion":"0.1","generatedAt":"2026-12-23T07:30:00Z","timeZone":"Asia/Shanghai","source":"HealthKit",
      "days":[{"date":(start+dt.timedelta(days=i)).isoformat(),"partial":i==8,
              "metrics":{"hrv_sdnn":{"state":"observed","value":30+i,"unit":"ms","method":"sample_median"},
                         "steps":{"state":"observed","value":0 if i==8 else 5000,"unit":"steps","method":"healthkit_daily_sum"},
                         "dietary_caffeine":{"state":"noData","unit":"mg","method":"healthkit_daily_sum"}}} for i in range(9)]}
class ContractTests(unittest.TestCase):
    def test_baseline(self):
        result=report(fixture())
        self.assertEqual(result["metrics"]["hrv_sdnn"]["baseline_median"],33.5)
        self.assertEqual(result["metrics"]["steps"]["value"],0)
        self.assertIsNone(result["metrics"]["steps"]["delta"])
        self.assertIsNone(result["metrics"]["dietary_caffeine"]["value"])
    def test_no_fake_baseline(self):
        s=fixture();s["days"]=s["days"][-2:]
        self.assertIsNone(report(s)["metrics"]["hrv_sdnn"]["baseline_median"])
    def test_bad_values(self):
        for v in [float("nan"),-1,True,"0"]:
            s=fixture();s["days"][-1]["metrics"]["steps"]["value"]=v
            with self.assertRaises(ValueError):validate(s)
    def test_missing_not_zero(self):
        s=fixture();s["days"][-1]["metrics"]["dietary_caffeine"]["value"]=0
        with self.assertRaises(ValueError):validate(s)
    def test_wrong_unit(self):
        s=fixture();s["days"][-1]["metrics"]["hrv_sdnn"]["unit"]="s"
        with self.assertRaises(ValueError):validate(s)
    def test_partial(self):
        s=fixture();s["days"][-1]["partial"]=False
        with self.assertRaises(ValueError):validate(s)
    def test_atomic_storage(self):
        with tempfile.TemporaryDirectory() as folder:
            path=pathlib.Path(folder)/"sample"
            atomic_save(path,b'one');atomic_save(path,b'two')
            self.assertEqual(path.read_bytes(),b'two')
            self.assertEqual(path.stat().st_mode & 0o777,0o600)
if __name__=="__main__":unittest.main()

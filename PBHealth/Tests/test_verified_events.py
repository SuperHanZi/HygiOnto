import datetime as dt
import json, unittest, tempfile, pathlib, sys, threading, http.client, uuid
from http.server import ThreadingHTTPServer
sys.path.insert(0,str(pathlib.Path(__file__).resolve().parents[1]/"scripts"))
from verified_events import merge,submit
from receiver import make_handler

class Verified(unittest.TestCase):
    def setUp(self):
        self.t=dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
        self.row=dict(ownerVerified=True,kind="caffeine",unit="mg",value=18,
                      id=str(uuid.uuid4()),time=self.t.isoformat(),evidence="measured")
        self.feed=dict(intake=[],windows=[])
    def test_reject_bad_input(self):
        for bad in [dict(ownerVerified=False),dict(evidence="estimated"),dict(unit="g"),
                    dict(value=True),dict(value=float("nan")),dict(value=0),dict(kind="heart"),
                    dict(time=(self.t+dt.timedelta(hours=1)).isoformat())]:
            with self.assertRaises(ValueError): merge(self.feed,{**self.row,**bad},self.t)
        self.assertFalse(self.feed["intake"])
    def test_camera_coverage(self):
        row=dict(ownerVerified=True,kind="camera",evidence="verified_coverage",turns=[],
                 start=(self.t-dt.timedelta(minutes=3)).isoformat(),end=self.t.isoformat())
        self.assertTrue(merge(self.feed,row,self.t))
        self.assertFalse(merge(self.feed,row,self.t))
        for turn in [row["end"],row["start"]]:
            with self.assertRaises(ValueError): merge(self.feed,{**row,"turns":[turn]},self.t)
    def test_idempotent(self):
        with tempfile.TemporaryDirectory() as folder:
            p=pathlib.Path(folder)
            self.assertEqual(submit(p,self.row),"queued")
            self.assertEqual(submit(p,self.row),"already_queued")
            for bad in [dict(id=str(uuid.uuid4())), dict(value=15)]:
                with self.assertRaises(ValueError): submit(p,{**self.row,**bad})
            self.assertEqual((p/"events.json").stat().st_mode & 0o777,0o600)
            self.assertEqual(len(json.loads((p/"events.json").read_bytes())["intake"]),1)
    def test_scope(self):
        with tempfile.TemporaryDirectory() as folder:
            p=pathlib.Path(folder)
            w,r,e=("w"*64,"r"*64,"e"*64)
            with self.assertRaises(ValueError): make_handler(p/"snapshot.json",w,r,event_token=w)
            handler=make_handler(p/"snapshot.json",w,r,event_token=e)
            with ThreadingHTTPServer(("127.0.0.1",0),handler) as server:
                t=threading.Thread(target=server.serve_forever,daemon=True)
                t.start()
                def call(token,path="/v1/events",method="GET"):
                    c=http.client.HTTPConnection(*server.server_address,timeout=4)
                    c.request(method,path,headers={"Authorization":"Bearer "+token})
                    resp=c.getresponse()
                    data=resp.read()
                    c.close()
                    return resp.status,data
                try:
                    for token in (w,r,""): self.assertEqual(call(token)[0],401)
                    self.assertEqual(call(e,"/v1/snapshot")[0],401)
                    self.assertEqual(call(e,"/v1/snapshot","POST")[0],401)
                    self.assertEqual(json.loads(call(e)[1]),self.feed)
                    submit(p,self.row)
                    self.assertEqual(len(json.loads(call(e)[1])["intake"]),1)
                    (p/"events.json").chmod(0o644)
                    self.assertEqual(call(e)[0],403)
                finally:
                    server.shutdown()
                    t.join()

    def test_correct_water_time(self):
        self.t=self.t.replace(hour=15,minute=0)
        item={**self.row,"time":self.t.isoformat(),"kind":"water","unit":"ml","evidence":"confirmed_by_owner"}
        row=dict(kind="correct_water_interval",id=item["id"],previousTime=item["time"],
                 start=self.t.replace(hour=11).isoformat(),end=self.t.replace(hour=12).isoformat(),
                 ownerVerified=True,evidence="confirmed_by_owner")
        with self.assertRaises(ValueError): merge(self.feed,row,self.t)
        merge(self.feed,item,self.t)
        with self.assertRaises(ValueError): merge(self.feed,{**row,"previousTime":row["end"]},self.t)
        self.assertTrue(merge(self.feed,row,self.t))
        self.assertFalse(merge(self.feed,row,self.t))
        event,=self.feed["intake"]
        self.assertEqual((event["id"],event["version"],event["value"]),(item["id"],2,item["value"]))
    def test_reports_stay_out_of_health(self):
        row=dict(kind="owner_day",day=self.t.date().isoformat(),ownerVerified=True,evidence="confirmed_by_owner",napMinutes=15)
        merge(self.feed,row,self.t)
        merge(self.feed,{**row,"hike":True},self.t)
        self.assertEqual(self.feed["intake"],[])
        self.assertEqual(self.feed["reports"],[dict(day=row["day"],napMinutes=15,hike=True)])
        with self.assertRaises(ValueError): merge(self.feed,{**row,"napMinutes":0},self.t)

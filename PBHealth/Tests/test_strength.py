import pathlib, sys, unittest
sys.path.insert(0,str(pathlib.Path(__file__).resolve().parents[1]/"agent"))
from strength import review

class Strength(unittest.TestCase):
    def setUp(self):
        self.base=dict(evidence="confirmed_by_owner",text="demo")
        self.first=dict(id="a",day="2026-06-01",bar="horizontal",movement="demo <pull>",assistance="band A",
                        form="full",value=2,unit="次",feel="comfortable",recovery="normal",evidence="confirmed_by_owner")
        self.last=dict(self.first,id="b",day="2026-06-14",value=4)

    def view(self,*events):
        return review(dict(goal=self.base,sessions=events),"2026-06-15")

    def test_comparable(self):
        page=self.view(self.first,self.last,self.last)
        self.assertIn("2 → 4 次",page)
        self.assertNotIn("<pull>",page)
        self.assertIn("双杠 · 近两周暂无",page)

    def test_no_false_progress(self):
        for change in [dict(bar="parallel"),dict(assistance="band B"),dict(form="partial"),
                       dict(recovery="unknown"),dict(unit="秒"),dict(feel="hard"),
                       dict(day="2026-06-15"),dict(day="2026-06-01")]:
            self.assertNotIn("→",self.view(self.first,dict(self.last,**change)))
        self.assertNotIn("→",self.view(self.first,self.first))

    def test_pain_halts_and_bad_input_fails(self):
        self.assertIn("暂停",self.view(dict(self.first,day="2026-05-01",feel="pain"),self.last))
        self.assertIn("暂停",self.view(dict(self.last,day="2026-06-15",recovery="discomfort")))
        for change in [dict(value=-1),dict(value=True),dict(evidence="watch"),dict(id="a")]:
            with self.assertRaises(ValueError): self.view(self.first,dict(self.last,**change))

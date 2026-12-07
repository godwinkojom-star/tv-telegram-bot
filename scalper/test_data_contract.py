import unittest
from scalper.data_contract import classify_bundle

class _Snap:
    def __init__(self,n,age=None):
        self.candles=[{}]*n; self.age_seconds=age; self.df=None

class DataContractTests(unittest.TestCase):
    def bundle(self,state="READY",n1=150,n5=120,n15=60,age=None):
        return {"state":state,"entry":_Snap(n1,age),"confirmation":_Snap(n5,age),"bias":_Snap(n15,age)}
    def test_no_data(self):
        s=classify_bundle(self.bundle("NO_DATA",0,0,0)); self.assertEqual(s.state,"DATA_UNAVAILABLE"); self.assertFalse(s.ready_for_signal)
    def test_stale(self):
        s=classify_bundle(self.bundle("STALE_DATA",200,200,60,500)); self.assertEqual(s.state,"STALE_DATA"); self.assertFalse(s.ready_for_signal)
    def test_insufficient_15m_history(self):
        s=classify_bundle(self.bundle("READY",150,120,10)); self.assertEqual(s.state,"INSUFFICIENT_CANDLES"); self.assertFalse(s.ready_for_signal)
    def test_insufficient_other_timeframe(self):
        s=classify_bundle(self.bundle("READY",10,120,60)); self.assertEqual(s.state,"INSUFFICIENT_CANDLES"); self.assertFalse(s.ready_for_signal)
    def test_duplicate_candles_are_rejected(self):
        bundle=self.bundle()
        bundle["entry"].meta={"duplicate_candles_dropped":1}
        s=classify_bundle(bundle)
        self.assertEqual(s.state,"STALE_DATA")
        self.assertIn("Duplicate",s.reason)

    def test_ready_requires_all_three_timeframes(self):
        s=classify_bundle(self.bundle()); self.assertEqual(s.state,"READY"); self.assertTrue(s.ready_for_signal)

if __name__=="__main__": unittest.main()

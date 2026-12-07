import unittest
from scalper.runner import _progress_for_evaluation

class ScannerProgressTests(unittest.TestCase):
    def test_five_minute_confirmation_is_explicit(self):
        result=_progress_for_evaluation({"reason":"5m_confirmation_neutral"})
        self.assertEqual(result["status"],"WAITING_CONFIRMATION")
        self.assertIn("5m",result["stage"].lower())

    def test_reversal_waits_for_five_minute_agreement(self):
        result=_progress_for_evaluation({"reason":"5m_confirmation_disagrees"})
        self.assertEqual(result["status"],"WAITING_CONFIRMATION")
        self.assertIn("5m agreement",result["stage"].lower())

    def test_market_bias_explains_what_reversal_is_expected(self):
        result=_progress_for_evaluation({"reason":"no_confirmed_1m_reversal","higher_timeframe":{"bias":"SELL"}})
        self.assertEqual(result["status"],"NO_SETUP")
        self.assertIn("15m SELL bias",result["stage"])
        self.assertIn("1m SELL reversal",result["stage"])

if __name__=="__main__": unittest.main()

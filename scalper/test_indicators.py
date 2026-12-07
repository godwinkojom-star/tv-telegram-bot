import unittest
import numpy as np
import pandas as pd
from scalper.indicators import custom_supertrend,dmi_adx
from scalper.strategy import higher_timeframe_context
from scalper.config import ScalperConfig

class HigherTimeframeIndicatorTests(unittest.TestCase):
    def trend_frame(self):
        rng=np.random.default_rng(3); price=2000.0; values=[]
        for i in range(100):
            price += (rng.normal(0,.1) if i<80 else .12+rng.normal(0,.015)); values.append(price)
        close=np.array(values)
        return pd.DataFrame({"open":close-.02,"high":close+.12,"low":close-.12,"close":close},
            index=pd.date_range("2026-01-01",periods=100,freq="15min",tz="UTC"))
    def test_supertrend_direction_matches_pine_bias(self):
        frame=self.trend_frame(); result=custom_supertrend(frame,10,3.0)
        self.assertEqual(int(result.supertrend_dir.iloc[-1]),1)
        self.assertTrue(np.isfinite(result.supertrend.iloc[-1]))
    def test_dmi_direction_and_adx(self):
        frame=self.trend_frame(); result=dmi_adx(frame,14,14)
        self.assertGreater(result.plus_di.iloc[-1],result.minus_di.iloc[-1])
        self.assertGreater(result.adx.iloc[-1],18)
        self.assertGreater(result.adx.iloc[-1],result.adx.iloc[-2])
    def test_15m_context_requires_supertrend_dmi_and_rising_adx(self):
        context=higher_timeframe_context(self.trend_frame(),ScalperConfig())
        self.assertTrue(context["pass"]); self.assertEqual(context["bias"],"BUY")
        self.assertTrue(context["adx_rising"]); self.assertGreater(context["adx"],18)
    def test_strategy_reports_missing_15m_filter_data(self):
        from scalper.strategy import evaluate
        idx1=pd.date_range("2026-01-01",periods=120,freq="1min",tz="UTC")
        idx5=pd.date_range("2026-01-01",periods=120,freq="5min",tz="UTC")
        def frame(idx):
            c=np.linspace(2000,2010,len(idx))
            return pd.DataFrame({"open":c-.1,"high":c+.2,"low":c-.2,"close":c},index=idx)
        cfg=ScalperConfig(minimum_1m_bars=100,minimum_5m_bars=100,minimum_15m_bars=40)
        result=evaluate(frame(idx1),frame(idx5),cfg)
        self.assertEqual(result["reason"],"insufficient_15m_history")

if __name__=="__main__": unittest.main()

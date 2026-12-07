import unittest
from unittest import mock
import pandas as pd
from scalper.config import ScalperConfig
from scalper.paper_engine import PaperEngine

class PaperEngineTests(unittest.TestCase):
    def open_buy(self):
        engine=PaperEngine(ScalperConfig(point_value=1.0,starting_balance=1000.0,same_direction_cooldown_bars=0))
        engine._open("BUY",pd.Timestamp("2026-01-01T00:00:00Z"),{"entry":2000,"sl":1990})
        return engine

    def test_risk_sizing_1_2_5_percent(self):
        for risk in (1.0,2.0,5.0):
            engine=PaperEngine(ScalperConfig(starting_balance=1000,risk_percent=risk,point_value=1))
            engine._open("BUY",pd.Timestamp("2026-01-01"),{"entry":2000,"sl":1990})
            self.assertIsNotNone(engine.position)
            self.assertAlmostEqual(engine.position.risk_amount,1000*risk/100)
            self.assertAlmostEqual(engine.position.quantity,engine.position.risk_amount/10)
            self.assertEqual(engine.position.remaining_quantity,engine.position.quantity)

    def test_tp5_is_five_r(self):
        engine=self.open_buy(); self.assertEqual(engine.position.take_profit,2050)
        self.assertEqual(engine.position.active_stop_loss,1990)

    def test_tp1_closes_25_percent_and_keeps_75_without_breakeven(self):
        engine=self.open_buy(); p=engine.position
        reason,price=engine._bar_exit(p,2011,2000,pd.Timestamp("2026-01-01T00:01:00Z"))
        self.assertIsNone(reason)
        self.assertTrue(p.tp1_closed)
        self.assertAlmostEqual(p.tp1_partial_quantity,p.quantity*.25)
        self.assertAlmostEqual(p.remaining_quantity,p.quantity*.75)
        self.assertAlmostEqual(p.partial_realized_pnl,2.5)
        self.assertAlmostEqual(engine.balance,1002.5)
        self.assertEqual(p.active_stop_loss,1990)
        self.assertFalse(p.breakeven_activated)
        self.assertEqual(engine.drain_events()[0][0],"gold_tp1_partial_closed")

    def test_no_partial_before_one_r(self):
        engine=self.open_buy(); p=engine.position
        engine._bar_exit(p,2009,2000,pd.Timestamp("2026-01-01T00:01:00Z"))
        self.assertFalse(p.tp1_closed)
        self.assertEqual(p.remaining_quantity,p.quantity)

    def test_stop_checked_before_target_on_ambiguous_bar(self):
        engine=self.open_buy(); p=engine.position
        reason,price=engine._bar_exit(p,2055,1989,pd.Timestamp("2026-01-01T00:01:00Z"))
        self.assertEqual((reason,price),("STOP_LOSS",1990))
        self.assertFalse(p.tp1_closed)

    def test_tp5_closes_remaining_and_combines_partial_pnl(self):
        engine=self.open_buy(); p=engine.position
        engine._bar_exit(p,2011,2000,pd.Timestamp("2026-01-01T00:01:00Z"))
        engine.drain_events()
        reason,price=engine._bar_exit(p,2051,2040,pd.Timestamp("2026-01-01T00:02:00Z"))
        self.assertEqual((reason,price),("TAKE_PROFIT_5R",2050))
        engine._close(price,pd.Timestamp("2026-01-01T00:02:00Z"),reason)
        trade=engine.closed_trades[-1]
        self.assertAlmostEqual(trade["pnl"],40.0)
        self.assertAlmostEqual(trade["realized_rr"],4.0)
        self.assertTrue(trade["tp1_closed"])
        self.assertEqual(trade["exit_reason"],"TAKE_PROFIT_5R")

    def test_confirmed_structure_moves_stop_only_after_tp1(self):
        engine=self.open_buy(); p=engine.position
        # A confirmed pivot low at bar 45, followed by two completed bars.
        idx=pd.date_range("2026-01-01",periods=50,freq="1min",tz="UTC")
        lows=[1999.5]*50; lows[45]=1997.0
        highs=[2000.5]*50; closes=[2000.0]*50
        for i in range(46,50): closes[i]=2005.0; highs[i]=2005.5; lows[i]=2004.5
        df=pd.DataFrame({"open":[x-.1 for x in closes],"high":highs,"low":lows,"close":closes},index=idx)
        p.tp1_closed=True
        old=p.active_stop_loss
        engine._update_structure_stop(p,df,idx[-1])
        self.assertGreater(p.active_stop_loss,old)
        self.assertTrue(p.trailing_stop_activated)
        self.assertEqual(engine.drain_events()[0][0],"gold_structure_stop_advanced")

    def test_structure_stop_does_not_move_before_tp1(self):
        engine=self.open_buy(); p=engine.position
        idx=pd.date_range("2026-01-01",periods=50,freq="1min",tz="UTC")
        df=pd.DataFrame({"open":100.0,"high":101.0,"low":99.0,"close":100.0},index=idx)
        engine._update_structure_stop(p,df,idx[-1])
        self.assertEqual(p.active_stop_loss,1990)
        self.assertFalse(p.trailing_stop_activated)

    def test_restore_preserves_partial_and_trailing_state(self):
        engine=PaperEngine(ScalperConfig())
        engine.restore_state({"balance":1002.5,"position":{"trade_id":"gold-restore","direction":"BUY","entry_price":2000,
            "entry_time":"2026-01-01T00:00:00Z","stop_loss":1990,"risk_amount":10,"quantity":1,
            "initial_risk_per_unit":10,"initial_balance":1000,"remaining_quantity":.75,
            "partial_realized_pnl":2.5,"tp1_closed":True,"tp1_partial_quantity":.25,"tp1_partial_price":2010,
            "active_stop_loss":2005,"trailing_stop_activated":True,"last_trailing_swing":2006,
            "take_profit":2050,"reached_milestones":[1,2]}})
        p=engine.position
        self.assertEqual(engine.balance,1002.5); self.assertEqual(p.remaining_quantity,.75)
        self.assertTrue(p.tp1_closed); self.assertTrue(p.trailing_stop_activated)
        self.assertEqual(p.active_stop_loss,2005); self.assertEqual(p.reached_milestones,[1,2])

    def test_opposite_confirmed_signal_closes_then_opens(self):
        engine=self.open_buy()
        sell={"status":"SIGNAL","direction":"SELL","entry":2005,"sl":2015}
        frame=pd.DataFrame([{"open":2005,"high":2006,"low":2004,"close":2005}],index=[pd.Timestamp("2026-01-01T00:01:00Z")])
        with mock.patch("scalper.paper_engine.evaluate",return_value=sell):
            engine.on_bar(frame,frame,frame)
        self.assertIsNotNone(engine.position); self.assertEqual(engine.position.direction,"SELL")
        self.assertEqual(engine.closed_trades[-1]["exit_reason"],"REVERSAL")

    def test_exit_bar_does_not_reopen_from_same_signal(self):
        engine=self.open_buy(); p=engine.position
        p.hold_bars=10
        ts=pd.Timestamp("2026-01-01T00:01:00Z")
        frame=pd.DataFrame([{"open":1991,"high":1992,"low":1989,"close":1991}],index=[ts])
        with mock.patch("scalper.paper_engine.evaluate",return_value={"status":"SIGNAL","direction":"BUY","entry":1991,"sl":1981}):
            status=engine.on_bar(frame,frame,frame)
        self.assertIsNone(engine.position)
        self.assertEqual(status["state"],"CLOSED_TRADE_WAITING_FOR_NEW_SETUP")

    def test_duplicate_bar_is_ignored(self):
        engine=self.open_buy(); ts=pd.Timestamp("2026-01-01T00:01:00Z")
        frame=pd.DataFrame([{"open":2001,"high":2002,"low":2000,"close":2001}],index=[ts])
        with mock.patch("scalper.paper_engine.evaluate",return_value={"status":"NO_SIGNAL"}):
            first=engine.on_bar(frame,frame,frame); second=engine.on_bar(frame,frame,frame)
        self.assertEqual(second["state"],"DUPLICATE_BAR_IGNORED")

if __name__=="__main__": unittest.main()

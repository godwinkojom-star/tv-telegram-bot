"""Sequential Gold backtester with completed HTF candles and the current paper-engine exits."""
from __future__ import annotations
import math
from dataclasses import asdict, dataclass, field
from typing import Optional
import pandas as pd
from .config import ScalperConfig
from .indicators import atr as atr_series, latest_confirmed_swing
from .strategy import evaluate

@dataclass
class Trade:
    trade_id: int
    direction: str
    entry_time: object
    entry_price: float
    stop_loss: float
    risk_amount: float
    quantity: float
    rr: float = 0.0
    max_favorable_r: float = 0.0
    reached_milestones: list[int] = field(default_factory=list)
    exit_time: Optional[object] = None
    exit_price: Optional[float] = None
    exit_reason: Optional[str] = None
    pnl: float = 0.0
    pnl_pct: float = 0.0
    pnl_r: float = 0.0
    hold_bars: int = 0
    balance_after: Optional[float] = None
    remaining_quantity: float = 0.0
    partial_realized_pnl: float = 0.0
    tp1_closed: bool = False
    trailing_stop_activated: bool = False
    active_stop: Optional[float] = None
    def __post_init__(self):
        if self.remaining_quantity<=0: self.remaining_quantity=self.quantity
        if self.active_stop is None: self.active_stop=self.stop_loss
    def to_dict(self): return asdict(self)

@dataclass
class BacktestResult:
    trades:list; equity_curve:pd.DataFrame; starting_balance:float; ending_balance:float
    net_pnl:float; total_trades:int; wins:int; losses:int; win_rate:float
    profit_factor:float; max_drawdown:float; max_drawdown_pct:float

class GoldScalperBacktester:
    def __init__(self,config:Optional[ScalperConfig]=None,spread:float=0.0,slippage:float=0.0):
        self.cfg=config or ScalperConfig(); self.spread=max(0.0,float(spread)); self.slippage=max(0.0,float(slippage))
    def _fill_price(self,direction,raw):
        cost=self.spread/2+self.slippage
        return raw+cost if direction=="BUY" else raw-cost
    def _move(self,direction,entry,exit_): return exit_-entry if direction=="BUY" else entry-exit_
    def _validate_levels(self,direction,entry,sl):
        if not all(math.isfinite(v) for v in (entry,sl)): return False
        return sl<entry if direction=="BUY" else sl>entry if direction=="SELL" else False
    def run(self,df1:pd.DataFrame,df5:pd.DataFrame,df15:Optional[pd.DataFrame]=None)->BacktestResult:
        if df1 is None or df5 is None or df1.empty or df5.empty: return self._empty_result()
        one=df1.copy().sort_index(); five=df5.copy().sort_index()
        for frame in (one,five):
            if not isinstance(frame.index,pd.DatetimeIndex): frame.index=pd.to_datetime(frame.index)
        if df15 is None:
            fifteen=one.resample("15min",label="left",closed="left").agg({"open":"first","high":"max","low":"min","close":"last"}).dropna()
        else:
            fifteen=df15.copy().sort_index()
            if not isinstance(fifteen.index,pd.DatetimeIndex): fifteen.index=pd.to_datetime(fifteen.index)
        balance=float(self.cfg.starting_balance); position:Optional[Trade]=None; trades=[]; curve=[]; last_entry_bar={}; trade_id=1
        for i in range(len(one)-1):
            ts=one.index[i]; bar=one.iloc[i]; next_bar=one.iloc[i+1]; one_seen=one.iloc[:i+1]
            completed_5m=five.index+pd.Timedelta("5min")<=ts+pd.Timedelta("1min")
            completed_15m=fifteen.index+pd.Timedelta("15min")<=ts+pd.Timedelta("1min")
            five_seen=five.loc[completed_5m]; fifteen_seen=fifteen.loc[completed_15m]
            if position is not None:
                position.hold_bars+=1; high=float(bar.high); low=float(bar.low); risk_per_unit=abs(position.entry_price-position.stop_loss)
                stop=position.active_stop
                stop_hit=low<=stop if position.direction=="BUY" else high>=stop
                exit_price=None; reason=None
                if stop_hit: exit_price=stop; reason="STRUCTURE_TRAIL_STOP" if position.trailing_stop_activated else "SL"
                favourable=max(0.0,high-position.entry_price) if position.direction=="BUY" else max(0.0,position.entry_price-low)
                if risk_per_unit>0:
                    position.max_favorable_r=max(position.max_favorable_r,favourable/risk_per_unit)
                    position.reached_milestones=[m for m in (1,2,3,4,5) if position.max_favorable_r>=m]
                if reason is None and position.max_favorable_r>=1 and not position.tp1_closed:
                    partial_qty=min(position.remaining_quantity,position.quantity*self.cfg.tp1_partial_percent/100.0)
                    tp1=position.entry_price+(risk_per_unit if position.direction=="BUY" else -risk_per_unit)
                    partial_pnl=self._move(position.direction,position.entry_price,tp1)*partial_qty*float(self.cfg.point_value)
                    position.remaining_quantity-=partial_qty; position.partial_realized_pnl+=partial_pnl; position.tp1_closed=True
                    balance+=partial_pnl
                tp5=position.entry_price+(5*risk_per_unit if position.direction=="BUY" else -5*risk_per_unit)
                if reason is None and (high>=tp5 if position.direction=="BUY" else low<=tp5): exit_price=tp5; reason="TP5"
                if reason is None and position.tp1_closed:
                    av=float(atr_series(one_seen,self.cfg.atr_period).iloc[-1]) if len(one_seen)>=self.cfg.atr_period+1 else float("nan")
                    swing=latest_confirmed_swing(one_seen,position.direction,self.cfg.structure_trail_left_bars,self.cfg.structure_trail_right_bars,40)
                    if swing is not None and math.isfinite(av) and av>0:
                        candidate=swing-av*self.cfg.structure_trail_atr_buffer; candidate=candidate if position.direction=="BUY" else swing+av*self.cfg.structure_trail_atr_buffer
                        close=float(bar.close)
                        improves=(candidate>position.active_stop and candidate<close-0.1*av) if position.direction=="BUY" else (candidate<position.active_stop and candidate>close+0.1*av)
                        if improves: position.active_stop=float(candidate); position.trailing_stop_activated=True
                if reason:
                    fill=self._fill_price("SELL" if position.direction=="BUY" else "BUY",float(exit_price))
                    self._close_position(position,fill,ts,reason,balance); balance+=position.pnl-position.partial_realized_pnl
                    position.balance_after=balance; trades.append(position); last_entry_bar[position.direction]=i; position=None
            signal=None
            if len(one_seen)>=self.cfg.minimum_1m_bars and len(five_seen)>=self.cfg.minimum_5m_bars and len(fifteen_seen)>=self.cfg.minimum_15m_bars:
                signal=evaluate(one_seen,five_seen,self.cfg,fifteen_seen)
            if signal and signal.get("status")=="SIGNAL":
                direction=signal.get("direction"); cooldown=max(0,int(self.cfg.same_direction_cooldown_bars))
                in_cooldown=direction in last_entry_bar and i-last_entry_bar[direction]<=cooldown; can_enter=not in_cooldown
                if position is not None and direction==position.direction and self.cfg.one_position_per_direction: can_enter=False
                if position is not None and direction!=position.direction:
                    close_px=self._fill_price("SELL" if position.direction=="BUY" else "BUY",float(bar.close))
                    self._close_position(position,close_px,ts,"REVERSAL",balance); balance+=position.pnl-position.partial_realized_pnl
                    position.balance_after=balance; trades.append(position); last_entry_bar[position.direction]=i; position=None
                    can_enter=self.cfg.allow_immediate_reversal and not in_cooldown
                if position is None and can_enter and direction in ("BUY","SELL"):
                    entry=self._fill_price(direction,float(next_bar.open)); sl=float(signal.get("sl",float("nan")))
                    if self._validate_levels(direction,entry,sl):
                        risk_per_unit=abs(entry-sl)*float(self.cfg.point_value); risk_amount=max(0,balance*self.cfg.risk_percent/100)
                        if math.isfinite(risk_per_unit) and risk_per_unit>0 and risk_amount>0:
                            qty=risk_amount/risk_per_unit; position=Trade(trade_id,direction,one.index[i+1],entry,sl,risk_amount,qty)
                            trade_id+=1; last_entry_bar[direction]=i
            mark=float(bar.close)
            unrealized=self._move(position.direction,position.entry_price,mark)*position.remaining_quantity*float(self.cfg.point_value) if position else 0.0
            curve.append({"timestamp":ts,"balance":balance,"equity":balance+unrealized})
        if position is not None:
            ts=one.index[-1]; exit_px=self._fill_price("SELL" if position.direction=="BUY" else "BUY",float(one.iloc[-1].close))
            self._close_position(position,exit_px,ts,"END_OF_DATA",balance); balance+=position.pnl-position.partial_realized_pnl
            position.balance_after=balance; trades.append(position)
        eq=pd.DataFrame(curve)
        if not eq.empty:
            peak=eq.equity.cummax(); dd=eq.equity-peak; dd_pct=dd/peak.replace(0,float("nan"))*100
            max_dd=float(dd.min()); max_dd_pct=float(dd_pct.min()) if dd_pct.notna().any() else 0.0
        else: max_dd=max_dd_pct=0.0
        wins=sum(t.pnl>0 for t in trades); losses=sum(t.pnl<0 for t in trades); gross_win=sum(t.pnl for t in trades if t.pnl>0); gross_loss=abs(sum(t.pnl for t in trades if t.pnl<0))
        total=len(trades); pf=gross_win/gross_loss if gross_loss else (math.inf if gross_win else 0.0)
        return BacktestResult(trades,eq,float(self.cfg.starting_balance),balance,balance-float(self.cfg.starting_balance),total,wins,losses,wins/total*100 if total else 0.0,pf,max_dd,max_dd_pct)
    def _close_position(self,p,exit_price,timestamp,reason,balance):
        p.exit_time=timestamp; p.exit_price=float(exit_price); p.exit_reason=reason
        remaining=self._move(p.direction,p.entry_price,p.exit_price)*p.remaining_quantity*float(self.cfg.point_value)
        p.pnl=p.partial_realized_pnl+remaining; p.pnl_pct=p.pnl/balance*100 if balance else 0.0; p.pnl_r=p.pnl/p.risk_amount if p.risk_amount else 0.0; p.rr=p.pnl_r
    def _empty_result(self):
        return BacktestResult([],pd.DataFrame(columns=["timestamp","balance","equity"]),float(self.cfg.starting_balance),float(self.cfg.starting_balance),0.0,0,0,0,0.0,0.0,0.0,0.0)

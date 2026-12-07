"""Paper-only Gold engine with TP1 partial close, structure trailing and TP5 runner."""
from __future__ import annotations
import math, uuid
from dataclasses import dataclass, asdict, field
from typing import Any, Optional
import pandas as pd
from .config import ScalperConfig
from .strategy import evaluate
from .indicators import atr as atr_series, latest_confirmed_swing

@dataclass
class PaperPosition:
    direction: str
    entry_price: float
    entry_time: Any
    stop_loss: float
    risk_amount: float
    quantity: float                 # original position quantity
    initial_risk_per_unit: float
    initial_balance: float
    take_profit: float              # TP5
    active_stop_loss: float
    trade_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    hold_bars: int = 0
    unrealized_pnl: float = 0.0
    current_rr: float = 0.0
    max_favorable_r: float = 0.0
    reached_milestones: list[int] = field(default_factory=list)
    remaining_quantity: float = 0.0
    partial_realized_pnl: float = 0.0
    tp1_closed: bool = False
    tp1_partial_quantity: float = 0.0
    tp1_partial_price: Optional[float] = None
    trailing_stop_activated: bool = False
    last_trailing_swing: Optional[float] = None
    breakeven_activated: bool = False  # retained for compatibility; not moved at TP1
    breakeven_time: Any = None

    def __post_init__(self):
        if self.remaining_quantity <= 0:
            self.remaining_quantity = float(self.quantity)

class PaperEngine:
    def __init__(self, config: Optional[ScalperConfig]=None):
        self.cfg=config or ScalperConfig(); self.balance=float(self.cfg.starting_balance)
        self.position: Optional[PaperPosition]=None; self.closed_trades=[]; self.last_signal=None
        self.last_processed_bar=None; self.last_entry_by_direction={}; self.bars_processed=0; self.pending_events=[]

    def set_risk_percent(self, risk_percent): self.cfg=self.cfg.with_risk(risk_percent)
    def drain_events(self):
        events=list(self.pending_events); self.pending_events.clear(); return events

    def restore_state(self, state):
        if not state: return
        self.balance=float(state.get("balance",self.balance)); raw=state.get("position")
        self.last_processed_bar=state.get("last_processed_bar") or (raw or {}).get("last_processed_bar")
        if not raw: return
        entry=float(raw["entry_price"]); sl=float(raw["stop_loss"]); risk=float(raw.get("initial_risk_per_unit") or abs(entry-sl))
        direction=str(raw["direction"]).upper(); quantity=float(raw["quantity"])
        tp5=float(raw.get("take_profit") or (entry+risk*5 if direction=="BUY" else entry-risk*5))
        self.position=PaperPosition(
            direction=direction, entry_price=entry, entry_time=raw.get("entry_time"), stop_loss=sl,
            risk_amount=float(raw["risk_amount"]), quantity=quantity, initial_risk_per_unit=risk,
            initial_balance=float(raw.get("initial_balance",self.balance)), take_profit=tp5,
            active_stop_loss=float(raw.get("active_stop_loss") or sl), trade_id=str(raw.get("trade_id") or uuid.uuid4()),
            hold_bars=int(raw.get("hold_bars",0)), unrealized_pnl=float(raw.get("unrealized_pnl",0)),
            current_rr=float(raw.get("current_rr",0)), max_favorable_r=float(raw.get("max_favorable_r",0)),
            reached_milestones=[int(x) for x in (raw.get("reached_milestones") or [])],
            remaining_quantity=float(raw.get("remaining_quantity") or quantity),
            partial_realized_pnl=float(raw.get("partial_realized_pnl") or 0),
            tp1_closed=bool(raw.get("tp1_closed",False)),
            tp1_partial_quantity=float(raw.get("tp1_partial_quantity") or 0),
            tp1_partial_price=raw.get("tp1_partial_price"),
            trailing_stop_activated=bool(raw.get("trailing_stop_activated",False)),
            last_trailing_swing=raw.get("last_trailing_swing"),
            breakeven_activated=bool(raw.get("breakeven_activated",False)), breakeven_time=raw.get("breakeven_time"))

    def on_bar(self, df1, df5, df15=None):
        if df1 is None or df1.empty: return self.status("NO_DATA")
        now=df1.index[-1]
        if self.last_processed_bar is not None and now<=self.last_processed_bar: return self.status("DUPLICATE_BAR_IGNORED")
        self.last_processed_bar=now; self.bars_processed+=1; bar=df1.iloc[-1]
        high,low,close=float(bar["high"]),float(bar["low"]),float(bar["close"])
        closed_by_exit=False
        if self.position:
            p=self.position; p.hold_bars+=1
            p.unrealized_pnl=self._pnl(p.direction,p.entry_price,close,p.remaining_quantity)
            p.current_rr=(p.partial_realized_pnl+p.unrealized_pnl)/p.risk_amount if p.risk_amount else 0
            self._update_excursion(p,high,low)
            reason,price=self._bar_exit(p,high,low,now,df1)
            if reason:
                self._close(price,now,reason)
                closed_by_exit=True
            elif self.position is p:
                p.unrealized_pnl=self._pnl(p.direction,p.entry_price,close,p.remaining_quantity)
                p.current_rr=(p.partial_realized_pnl+p.unrealized_pnl)/p.risk_amount if p.risk_amount else 0.0
        signal=evaluate(df1,df5,self.cfg,df15) if df5 is not None and not df5.empty else {"status":"NO_SIGNAL","reason":"missing_5m_data"}
        self.last_signal=signal
        if signal.get("status")!="SIGNAL": return self.status("UPDATED")
        if closed_by_exit:
            return self.status("CLOSED_TRADE_WAITING_FOR_NEW_SETUP")
        direction=str(signal.get("direction") or "").upper()
        if direction not in ("BUY","SELL"): return self.status("INVALID_SIGNAL")
        reversal=False
        if self.position:
            if self.position.direction==direction: return self.status("SAME_DIRECTION_POSITION_EXISTS")
            self._close(close,now,"REVERSAL"); reversal=True
            if not self.cfg.allow_immediate_reversal: return self.status("CLOSED_ON_CONFIRMED_REVERSAL")
        last=self.last_entry_by_direction.get(direction); cooldown=max(0,int(self.cfg.same_direction_cooldown_bars))
        if not reversal and last is not None and self.bars_processed-last<=cooldown: return self.status("COOLDOWN")
        self._open(direction,now,signal); return self.status("UPDATED")

    def _update_excursion(self,p,high,low):
        favourable=(high-p.entry_price) if p.direction=="BUY" else (p.entry_price-low)
        p.max_favorable_r=max(p.max_favorable_r,max(0.0,favourable)/p.initial_risk_per_unit)

    def _level(self,p,r):
        return p.entry_price+(r*p.initial_risk_per_unit)*(1 if p.direction=="BUY" else -1)

    def _partial_close_tp1(self,p,now):
        if p.tp1_closed: return
        pct=max(0.0,min(100.0,float(self.cfg.tp1_partial_percent)))/100.0
        qty=min(p.remaining_quantity,p.quantity*pct)
        if qty<=0: return
        price=self._level(p,1)
        pnl=self._pnl(p.direction,p.entry_price,price,qty)
        p.remaining_quantity=max(0.0,p.remaining_quantity-qty)
        p.partial_realized_pnl+=pnl
        p.tp1_partial_quantity=qty; p.tp1_partial_price=price; p.tp1_closed=True
        self.balance+=pnl
        self.pending_events.append(("gold_tp1_partial_closed",{
            "trade_id":p.trade_id,"direction":p.direction,"entry_price":p.entry_price,
            "partial_price":price,"partial_quantity":qty,"remaining_quantity":p.remaining_quantity,
            "partial_realized_pnl":p.partial_realized_pnl,"tp1_closed":True,
            "balance_after":self.balance,
            "reached_milestones":list(p.reached_milestones),"bar_time":str(now)}))

    def _update_structure_stop(self,p,df1,now):
        if not p.tp1_closed or df1 is None or len(df1)<30: return
        try:
            atr_value=float(atr_series(df1,self.cfg.atr_period).iloc[-1])
            swing=latest_confirmed_swing(df1,p.direction,self.cfg.structure_trail_left_bars,
                                         self.cfg.structure_trail_right_bars,lookback=40)
        except Exception: return
        if not math.isfinite(atr_value) or atr_value<=0 or swing is None: return
        buffer=atr_value*float(self.cfg.structure_trail_atr_buffer)
        candidate=float(swing)-buffer if p.direction=="BUY" else float(swing)+buffer
        close=float(df1["close"].iloc[-1])
        # Keep a volatility cushion from current price; never trail through price.
        if p.direction=="BUY":
            improves=candidate>p.active_stop_loss and candidate<close-0.10*atr_value
        else:
            improves=candidate<p.active_stop_loss and candidate>close+0.10*atr_value
        if not improves: return
        old=p.active_stop_loss; p.active_stop_loss=candidate; p.trailing_stop_activated=True; p.last_trailing_swing=float(swing)
        self.pending_events.append(("gold_structure_stop_advanced",{
            "trade_id":p.trade_id,"direction":p.direction,"entry_price":p.entry_price,
            "original_stop_loss":p.stop_loss,"previous_active_stop_loss":old,
            "active_stop_loss":candidate,"swing_level":float(swing),
            "atr_buffer":buffer,"bar_time":str(now)}))

    def _bar_exit(self,p,high,low,now,df1=None):
        # The stop active before this completed bar is checked first.
        stop_hit=low<=p.active_stop_loss if p.direction=="BUY" else high>=p.active_stop_loss
        if stop_hit:
            return ("STRUCTURE_TRAIL_STOP" if p.trailing_stop_activated else "STOP_LOSS",p.active_stop_loss)
        favourable=(high-p.entry_price) if p.direction=="BUY" else (p.entry_price-low)
        reached_r=max(0.0,favourable)/p.initial_risk_per_unit if p.initial_risk_per_unit else 0.0
        newly=[]
        for milestone in (1,2,3,4,5):
            if reached_r>=milestone and milestone not in p.reached_milestones:
                p.reached_milestones.append(milestone); newly.append(milestone)
        if 1 in newly: self._partial_close_tp1(p,now)
        target5=self._level(p,5)
        if (high>=target5 if p.direction=="BUY" else low<=target5): return ("TAKE_PROFIT_5R",target5)
        # A newly calculated structure stop is active from the next candle onward.
        self._update_structure_stop(p,df1,now)
        return None,None

    def _open(self,direction,ts,signal):
        entry=float(signal.get("entry",signal.get("price",float("nan")))); sl=float(signal.get("sl",signal.get("stop_loss",float("nan"))))
        if not all(math.isfinite(x) for x in (entry,sl)) or (direction=="BUY" and sl>=entry) or (direction=="SELL" and sl<=entry):
            self.last_signal={**signal,"engine_error":"invalid_entry_or_stop"}; return
        risk=abs(entry-sl); amount=self.balance*float(self.cfg.risk_percent)/100; qty=amount/(risk*float(self.cfg.point_value))
        if risk<=0 or qty<=0 or not math.isfinite(qty): self.last_signal={**signal,"engine_error":"invalid_position_size"}; return
        tp5=entry+(5*risk if direction=="BUY" else -5*risk)
        self.position=PaperPosition(direction,entry,ts,sl,amount,qty,risk,self.balance,tp5,sl,remaining_quantity=qty)
        self.last_entry_by_direction[direction]=self.bars_processed

    def _close(self,price,ts,reason):
        p=self.position
        if not p:return
        remaining_pnl=self._pnl(p.direction,p.entry_price,price,p.remaining_quantity)
        self.balance+=remaining_pnl
        total_pnl=p.partial_realized_pnl+remaining_pnl
        rr=total_pnl/p.risk_amount if p.risk_amount else 0
        self.closed_trades.append({
            "trade_id":p.trade_id,"pair":self.cfg.pair,"strategy":"GOLD_REVERSAL_SCALPER","strategy_name":"Gold Reversal Scalper",
            "direction":p.direction,"entry_time":p.entry_time,"exit_time":ts,"entry_price":p.entry_price,
            "exit_price":float(price),"stop_loss":p.stop_loss,"active_stop_loss":p.active_stop_loss,
            "take_profit":p.take_profit,"risk_amount":p.risk_amount,"risk_percent":float(self.cfg.risk_percent),
            "quantity":p.quantity,"remaining_quantity_at_exit":p.remaining_quantity,
            "partial_realized_pnl":p.partial_realized_pnl,"tp1_closed":p.tp1_closed,
            "tp1_partial_quantity":p.tp1_partial_quantity,"tp1_partial_price":p.tp1_partial_price,
            "trailing_stop_activated":p.trailing_stop_activated,"last_trailing_swing":p.last_trailing_swing,
            "exit_method":"TP1_25_PERCENT_STRUCTURE_TRAIL_TP5","point_value":float(self.cfg.point_value),
            "initial_risk_per_unit":p.initial_risk_per_unit,"realized_rr":rr,"max_favorable_r":p.max_favorable_r,
            "reached_milestones":list(p.reached_milestones),"hold_bars":p.hold_bars,"pnl":total_pnl,
            "remaining_pnl":remaining_pnl,"pnl_r":rr,"balance_after":self.balance,"exit_reason":reason,
            "result":"WIN" if total_pnl>0 else "LOSS" if total_pnl<0 else "BREAKEVEN"})
        self.position=None

    def _pnl(self,d,e,x,q): return ((x-e) if d=="BUY" else (e-x))*q*float(self.cfg.point_value)

    def status(self,state="UPDATED"):
        trades=self.closed_trades; wins=sum(x["pnl"]>0 for x in trades); losses=sum(x["pnl"]<0 for x in trades)
        return {"state":state,"pair":self.cfg.pair,"strategy":"GOLD_REVERSAL_SCALPER","strategy_name":"Gold Reversal Scalper",
            "balance":self.balance,"starting_balance":float(self.cfg.starting_balance),"net_pnl":self.balance-float(self.cfg.starting_balance),
            "risk_percent":float(self.cfg.risk_percent),"point_value":float(self.cfg.point_value),"profit_lock_r":None,
            "take_profit_r":5.0,"tp1_partial_percent":float(self.cfg.tp1_partial_percent),
            "position":asdict(self.position) if self.position else None,"last_signal":self.last_signal,
            "closed_trades":len(trades),"wins":wins,"losses":losses,"win_rate":wins/len(trades)*100 if trades else 0.0,
            "bars_processed":self.bars_processed}

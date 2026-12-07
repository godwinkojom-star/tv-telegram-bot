"""Gold reversal strategy: 15m regime + ADX/DMI, 5m confirmation, 1m reversal."""
from __future__ import annotations
from typing import Any, Dict, Optional
import numpy as np
import pandas as pd
from .config import ScalperConfig
from .indicators import (clean_ohlc, prepare_indicators, recent_swing_high, recent_swing_low,
                         directional_candle_count, custom_supertrend, dmi_adx)

def _empty_result(reason: str, **extra) -> Dict[str, Any]:
    return {"status": "NO_SIGNAL", "direction": None, "reason": reason, **extra}

def _atr_value(df: pd.DataFrame) -> Optional[float]:
    if df.empty: return None
    try: value=float(df["atr"].iloc[-1])
    except (TypeError,ValueError,KeyError): return None
    return value if np.isfinite(value) and value>0 else None

def _last(df: pd.DataFrame, column: str) -> Optional[float]:
    if df.empty or column not in df: return None
    try: value=float(df[column].iloc[-1])
    except (TypeError,ValueError): return None
    return value if np.isfinite(value) else None

def confirmation_direction(df5: pd.DataFrame, cfg: ScalperConfig) -> str:
    if len(df5) < max(cfg.confirmation_slow_ema,cfg.atr_period)+5: return "NEUTRAL"
    last=df5.iloc[-1]; fast=float(last["ema_fast"]); slow=float(last["ema_slow"]); close=float(last["close"])
    if not np.isfinite(fast) or not np.isfinite(slow): return "NEUTRAL"
    if close>fast and fast>slow: return "BUY"
    if close<fast and fast<slow: return "SELL"
    return "NEUTRAL"

def volatility_gate(df1: pd.DataFrame, df5: pd.DataFrame, cfg: ScalperConfig) -> Dict[str, Any]:
    atr1=_atr_value(df1); atr5=_atr_value(df5); price=_last(df1,"close")
    if atr1 is None or atr5 is None or price is None or price<=0: return {"pass":False,"reason":"invalid_volatility_data"}
    ratio=atr1/price
    if ratio<cfg.min_atr_ratio: return {"pass":False,"reason":"volatility_too_low","atr_ratio":ratio}
    if ratio>cfg.max_atr_ratio: return {"pass":False,"reason":"volatility_expansion_too_high","atr_ratio":ratio}
    return {"pass":True,"atr1":atr1,"atr5":atr5,"atr_ratio":ratio}

def higher_timeframe_context(df15: pd.DataFrame, cfg: ScalperConfig) -> Dict[str, Any]:
    if df15 is None or df15.empty or len(df15)<cfg.minimum_15m_bars:
        return {"pass":False,"reason":"insufficient_15m_history","bias":"NEUTRAL"}
    st=custom_supertrend(df15,cfg.supertrend_length,cfg.supertrend_factor)
    dmi=dmi_adx(df15,cfg.adx_di_length,cfg.adx_length)
    direction_value=st["supertrend_dir"].iloc[-1]
    adx_value=dmi["adx"].iloc[-1]
    plus=dmi["plus_di"].iloc[-1]; minus=dmi["minus_di"].iloc[-1]
    previous_adx=dmi["adx"].iloc[-2] if len(dmi)>1 else np.nan
    if not all(np.isfinite(float(x)) for x in (direction_value,adx_value,plus,minus,previous_adx)):
        return {"pass":False,"reason":"15m_indicators_not_ready","bias":"NEUTRAL"}
    bias="BUY" if int(direction_value)==1 else "SELL"
    rising=float(adx_value)>float(previous_adx)
    return {"pass":True,"bias":bias,"supertrend_direction":int(direction_value),"supertrend":float(st["supertrend"].iloc[-1]),
            "adx":float(adx_value),"previous_adx":float(previous_adx),"adx_rising":rising,
            "plus_di":float(plus),"minus_di":float(minus)}

def detect_reversal(df1: pd.DataFrame, cfg: ScalperConfig) -> Optional[Dict[str, Any]]:
    if len(df1)<30: return None
    current=df1.iloc[-1]; av=_atr_value(df1)
    if av is None: return None
    sh=recent_swing_high(df1,cfg.swing_lookback); sl=recent_swing_low(df1,cfg.swing_lookback)
    if sh is None or sl is None: return None
    close=float(current.close); high=float(current.high); low=float(current.low)
    body=abs(float(current.close)-float(current.open)); rng=max(high-low,0.0)
    if rng<=0: return None
    ratio=body/rng
    if not (body>=cfg.displacement_atr*av and ratio>=cfg.displacement_ratio): return None
    if close>sh+cfg.reversal_break_atr*av and close>float(current.open):
        return {"direction":"BUY","price":close,"swing_level":sh,"atr":av,"break_distance":close-sh,"body_ratio":ratio}
    if close<sl-cfg.reversal_break_atr*av and close<float(current.open):
        return {"direction":"SELL","price":close,"swing_level":sl,"atr":av,"break_distance":sl-close,"body_ratio":ratio}
    return None

def anti_chop_gate(df1: pd.DataFrame, cfg: ScalperConfig) -> Dict[str, Any]:
    if len(df1)<50: return {"pass":False,"reason":"insufficient_1m_history"}
    av=_atr_value(df1)
    if av is None: return {"pass":False,"reason":"missing_atr"}
    separation=abs(float(df1["ema_fast"].iloc[-1])-float(df1["ema_slow"].iloc[-1]))
    minimum=cfg.min_ema_separation_atr*av
    return {"pass":True,"ema_separation":separation} if separation>=minimum else {"pass":False,"reason":"ema_structure_too_flat","separation":separation,"minimum":minimum}

def entry_quality_gate(df1: pd.DataFrame, reversal: Dict[str, Any], cfg: ScalperConfig) -> Dict[str, Any]:
    price=float(reversal["price"]); av=float(reversal["atr"]); fast=float(df1["ema_fast"].iloc[-1])
    distance=abs(price-fast); extension=abs(price-float(reversal["swing_level"]))
    if distance>cfg.max_ema_distance_atr*av: return {"pass":False,"reason":"entry_too_far_from_fast_ema","ema_distance":distance}
    if extension>cfg.max_entry_extension_atr*av: return {"pass":False,"reason":"entry_overextended","extension":extension}
    return {"pass":True,"ema_distance":distance,"extension":extension}

def calculate_trade_levels(df1: pd.DataFrame, direction: str, cfg: ScalperConfig) -> Dict[str, Any]:
    entry=float(df1["close"].iloc[-1]); av=_atr_value(df1)
    if av is None: raise ValueError("Cannot calculate trade levels without ATR")
    recent_high=float(df1["high"].iloc[-6:-1].max()); recent_low=float(df1["low"].iloc[-6:-1].min())
    if direction=="BUY":
        structural=recent_low-cfg.stop_atr_multiplier*av*0.25; atr_stop=entry-cfg.stop_atr_multiplier*av
        stop=min(structural,atr_stop); risk=entry-stop
    else:
        structural=recent_high+cfg.stop_atr_multiplier*av*0.25; atr_stop=entry+cfg.stop_atr_multiplier*av
        stop=max(structural,atr_stop); risk=stop-entry
    risk_atr=risk/av
    if risk_atr<cfg.min_stop_atr or risk_atr>cfg.max_stop_atr:
        return {"valid":False,"reason":"stop_distance_outside_allowed_range","entry":entry,"sl":stop,"risk":risk,"risk_atr":risk_atr}
    return {"valid":True,"entry":entry,"sl":stop,"risk":risk,"risk_atr":risk_atr}

def evaluate(df1: pd.DataFrame, df5: pd.DataFrame, cfg: Optional[ScalperConfig]=None,
             df15: Optional[pd.DataFrame]=None) -> Dict[str, Any]:
    """Evaluate only completed 1m/5m/15m candles; no HTF look-ahead."""
    cfg=cfg or ScalperConfig()
    try:
        df1=prepare_indicators(clean_ohlc(df1),cfg.fast_ema,cfg.slow_ema,cfg.rsi_period,cfg.atr_period)
        df5=prepare_indicators(clean_ohlc(df5),cfg.confirmation_fast_ema,cfg.confirmation_slow_ema,cfg.rsi_period,cfg.atr_period)
        df15=clean_ohlc(df15) if df15 is not None else None
    except Exception as exc: return _empty_result(f"indicator_error:{exc}")
    if len(df1)<cfg.minimum_1m_bars: return _empty_result("insufficient_1m_history")
    if len(df5)<cfg.minimum_5m_bars: return _empty_result("insufficient_5m_history")
    if cfg.require_15m_bias and (df15 is None or len(df15)<cfg.minimum_15m_bars):
        return _empty_result("insufficient_15m_history")
    htf=higher_timeframe_context(df15,cfg) if df15 is not None else {"pass":True,"bias":"NEUTRAL"}
    if cfg.require_15m_bias and not htf.get("pass"):
        return _empty_result(htf.get("reason","15m_indicators_not_ready"),higher_timeframe=htf)
    volatility=volatility_gate(df1,df5,cfg)
    if not volatility["pass"]: return _empty_result(volatility["reason"],higher_timeframe=htf)
    confirmation=confirmation_direction(df5,cfg)
    if cfg.require_5m_confirmation and confirmation=="NEUTRAL":
        return _empty_result("5m_confirmation_neutral",higher_timeframe=htf,confirmation=confirmation)
    reversal=detect_reversal(df1,cfg)
    if reversal is None: return _empty_result("no_confirmed_1m_reversal",higher_timeframe=htf,confirmation=confirmation)
    direction=reversal["direction"]
    if cfg.require_15m_bias and direction!=htf.get("bias"):
        return _empty_result("15m_supertrend_direction_disagrees",higher_timeframe=htf,candidate_direction=direction,confirmation=confirmation)
    if cfg.require_15m_bias:
        expected_di="BUY" if htf["plus_di"]>htf["minus_di"] else "SELL"
        if direction!=expected_di: return _empty_result("15m_dmi_direction_disagrees",higher_timeframe=htf,candidate_direction=direction,confirmation=confirmation)
        if htf["adx"]<cfg.adx_minimum: return _empty_result("15m_adx_below_threshold",higher_timeframe=htf,candidate_direction=direction,confirmation=confirmation)
        if cfg.adx_must_rise and not htf["adx_rising"]: return _empty_result("15m_adx_not_rising",higher_timeframe=htf,candidate_direction=direction,confirmation=confirmation)
    if cfg.confirmation_required and confirmation!=direction:
        return _empty_result("5m_confirmation_disagrees",higher_timeframe=htf,candidate_direction=direction,confirmation=confirmation)
    chop=anti_chop_gate(df1,cfg)
    if not chop["pass"]: return _empty_result(chop["reason"],higher_timeframe=htf,candidate_direction=direction)
    rsi_value=float(df1["rsi"].iloc[-1])
    if direction=="BUY" and rsi_value<cfg.rsi_buy_min: return _empty_result("buy_momentum_not_confirmed",higher_timeframe=htf,candidate_direction=direction)
    if direction=="SELL" and rsi_value>cfg.rsi_sell_max: return _empty_result("sell_momentum_not_confirmed",higher_timeframe=htf,candidate_direction=direction)
    count=directional_candle_count(df1,direction,cfg.directional_window)
    if count<1: return _empty_result("no_recent_directional_momentum",higher_timeframe=htf,candidate_direction=direction)
    quality=entry_quality_gate(df1,reversal,cfg)
    if not quality["pass"]: return _empty_result(quality["reason"],higher_timeframe=htf,candidate_direction=direction)
    levels=calculate_trade_levels(df1,direction,cfg)
    if not levels["valid"]: return _empty_result(levels["reason"],higher_timeframe=htf,candidate_direction=direction)
    return {"status":"SIGNAL","strategy":"GOLD_REVERSAL_SCALPER","pair":cfg.pair,"direction":direction,
            "timeframe":cfg.entry_timeframe,"confirmation_timeframe":cfg.confirmation_timeframe,"bias_timeframe":cfg.bias_timeframe,
            "entry":levels["entry"],"sl":levels["sl"],"risk":levels["risk"],"risk_atr":levels["risk_atr"],
            "rsi":rsi_value,"confirmation":confirmation,"higher_timeframe":htf,"atr":volatility["atr1"],
            "reversal":reversal,"entry_quality":quality,"anti_chop":chop,"directional_candles":count,"reason":"confirmed_reversal"}

def should_reverse(current_position: Optional[str], new_signal: Dict[str, Any]) -> bool:
    if not current_position or new_signal.get("status")!="SIGNAL": return False
    new_direction=new_signal.get("direction")
    return new_direction in {"BUY","SELL"} and new_direction!=current_position

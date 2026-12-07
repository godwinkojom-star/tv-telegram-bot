"""Data contract for Gold 1m/5m/15m completed candle snapshots."""
from __future__ import annotations
from dataclasses import dataclass
from typing import Any, Dict

@dataclass(frozen=True)
class ScalperDataStatus:
    state: str
    reason: str
    ready_for_signal: bool
    details: Dict[str, Any]

def classify_bundle(bundle: Dict[str, Any], min_1m_bars: int=100, min_5m_bars: int=100,
                     min_15m_bars: int=40) -> ScalperDataStatus:
    one=bundle.get("entry"); five=bundle.get("confirmation"); fifteen=bundle.get("bias")
    n1=len(getattr(one,"candles",[]) or []); n5=len(getattr(five,"candles",[]) or []); n15=len(getattr(fifteen,"candles",[]) or [])
    details={"1m_bars":n1,"5m_bars":n5,"15m_bars":n15,
             "1m_age_seconds":getattr(one,"age_seconds",None),
             "5m_age_seconds":getattr(five,"age_seconds",None),
             "15m_age_seconds":getattr(fifteen,"age_seconds",None),
             "duplicate_candles_1m":int((getattr(one,"meta",{}) or {}).get("duplicate_candles_dropped",0)),
             "duplicate_candles_5m":int((getattr(five,"meta",{}) or {}).get("duplicate_candles_dropped",0)),
             "duplicate_candles_15m":int((getattr(fifteen,"meta",{}) or {}).get("duplicate_candles_dropped",0))}
    state=str(bundle.get("state","NO_DATA")).upper()
    if state=="NO_DATA": return ScalperDataStatus("DATA_UNAVAILABLE","Gold provider has no completed candle data for one or more required timeframes",False,details)
    if state=="STALE_DATA": return ScalperDataStatus("STALE_DATA","One or more Gold timeframe candles are stale",False,details)
    if any(details[k] > 0 for k in ("duplicate_candles_1m","duplicate_candles_5m","duplicate_candles_15m")):
        return ScalperDataStatus("STALE_DATA","Duplicate candle timestamps were detected in the provider feed",False,details)
    if n1<min_1m_bars or n5<min_5m_bars or n15<min_15m_bars:
        return ScalperDataStatus("INSUFFICIENT_CANDLES","Building required 1m, 5m and 15m candle history",False,details)
    for name,snap in (("1m",one),("5m",five),("15m",fifteen)):
        df=getattr(snap,"df",None)
        if df is not None and len(df.index)>1 and df.index[-1]<=df.index[-2]:
            return ScalperDataStatus("STALE_DATA",f"{name} candle timestamps are duplicated or out of order",False,details)
    return ScalperDataStatus("READY","Gold 1m/5m/15m completed candle data is ready",True,details)

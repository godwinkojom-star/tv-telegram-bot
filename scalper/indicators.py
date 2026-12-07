"""Indicator calculations for the SmartFX Gold scalper."""
from __future__ import annotations
from typing import Optional
import numpy as np
import pandas as pd

REQUIRED_COLUMNS = ("open", "high", "low", "close")

def clean_ohlc(df: pd.DataFrame) -> pd.DataFrame:
    if not isinstance(df, pd.DataFrame):
        raise TypeError("OHLC data must be a pandas DataFrame")
    missing = [c for c in REQUIRED_COLUMNS if c not in df.columns]
    if missing:
        raise ValueError(f"OHLC dataframe missing columns: {missing}")
    out = df.copy()
    for column in REQUIRED_COLUMNS:
        out[column] = pd.to_numeric(out[column], errors="coerce")
    out = out.dropna(subset=list(REQUIRED_COLUMNS)).sort_index()
    out = out[~out.index.duplicated(keep="last")]
    return out

def ema(series: pd.Series, period: int) -> pd.Series:
    return series.ewm(span=period, adjust=False, min_periods=period).mean()

def wilder_rma(series: pd.Series, period: int) -> pd.Series:
    return series.ewm(alpha=1.0 / period, adjust=False, min_periods=period).mean()

def true_range(df: pd.DataFrame) -> pd.Series:
    previous_close = df["close"].shift(1)
    return pd.concat([df["high"] - df["low"], (df["high"] - previous_close).abs(),
                      (df["low"] - previous_close).abs()], axis=1).max(axis=1)

def atr(df: pd.DataFrame, period: int = 14) -> pd.Series:
    # Keep the original strategy's SMA ATR for its existing entry/SL calculations.
    return true_range(df).rolling(period, min_periods=period).mean()

def rsi(series: pd.Series, period: int = 14) -> pd.Series:
    delta = series.diff()
    gain = delta.clip(lower=0)
    loss = -delta.clip(upper=0)
    average_gain = gain.ewm(alpha=1 / period, adjust=False, min_periods=period).mean()
    average_loss = loss.ewm(alpha=1 / period, adjust=False, min_periods=period).mean()
    rs = average_gain / average_loss.replace(0, np.nan)
    result = 100 - (100 / (1 + rs))
    return result.where(average_loss != 0, 100.0)

def dmi_adx(df: pd.DataFrame, di_length: int = 14, adx_length: int = 14) -> pd.DataFrame:
    """Wilder DMI/ADX equivalent to ta.dmi(di_length, adx_length)."""
    high, low = df["high"], df["low"]
    up = high.diff()
    down = -low.diff()
    plus_dm = up.where((up > down) & (up > 0), 0.0)
    minus_dm = down.where((down > up) & (down > 0), 0.0)
    tr = true_range(df)
    smooth_tr = wilder_rma(tr, di_length).replace(0, np.nan)
    plus_di = 100.0 * wilder_rma(plus_dm, di_length) / smooth_tr
    minus_di = 100.0 * wilder_rma(minus_dm, di_length) / smooth_tr
    denom = (plus_di + minus_di).replace(0, np.nan)
    dx = 100.0 * (plus_di - minus_di).abs() / denom
    adx = wilder_rma(dx, adx_length)
    return pd.DataFrame({"plus_di": plus_di, "minus_di": minus_di, "adx": adx}, index=df.index)

def custom_supertrend(df: pd.DataFrame, length: int = 10, factor: float = 3.0) -> pd.DataFrame:
    """Reproduce the user's Pine f_supertrend() direction logic on completed bars."""
    tr = true_range(df)
    atr_value = wilder_rma(tr, length)
    src = (df["high"] + df["low"]) / 2.0
    upper = src + factor * atr_value
    lower = src - factor * atr_value
    st = pd.Series(np.nan, index=df.index, dtype=float)
    direction = pd.Series(np.nan, index=df.index, dtype=float)
    previous_st = np.nan
    previous_dir = 1
    for i in range(len(df)):
        if not np.isfinite(atr_value.iloc[i]):
            continue
        lo, hi, price = float(lower.iloc[i]), float(upper.iloc[i]), float(src.iloc[i])
        prev_st = lo if not np.isfinite(previous_st) else previous_st
        if previous_dir == 1:
            current_st = max(lo, prev_st)
            current_dir = -1 if price < current_st else 1
        else:
            current_st = min(hi, prev_st)
            current_dir = 1 if price > current_st else -1
        st.iloc[i] = current_st
        direction.iloc[i] = current_dir
        previous_st, previous_dir = current_st, current_dir
    return pd.DataFrame({"supertrend": st, "supertrend_dir": direction}, index=df.index)

def latest_confirmed_swing(df: pd.DataFrame, direction: str, left: int = 2, right: int = 2, lookback: int = 30) -> Optional[float]:
    """Latest confirmed 5-candle pivot; last two bars confirm the pivot."""
    if len(df) < left + right + 1:
        return None
    start = max(left, len(df) - lookback - right)
    end = len(df) - right
    for idx in range(end - 1, start - 1, -1):
        if direction == "BUY":
            candidate = float(df["low"].iloc[idx])
            before = df["low"].iloc[idx-left:idx]
            after = df["low"].iloc[idx+1:idx+right+1]
            if candidate <= float(before.min()) and candidate < float(after.min()):
                return candidate
        else:
            candidate = float(df["high"].iloc[idx])
            before = df["high"].iloc[idx-left:idx]
            after = df["high"].iloc[idx+1:idx+right+1]
            if candidate >= float(before.max()) and candidate > float(after.max()):
                return candidate
    return None

def candle_body(df: pd.DataFrame) -> pd.Series:
    return (df["close"] - df["open"]).abs()

def candle_range(df: pd.DataFrame) -> pd.Series:
    return (df["high"] - df["low"]).clip(lower=0)

def body_ratio(df: pd.DataFrame) -> pd.Series:
    return candle_body(df).div(candle_range(df).replace(0, np.nan))

def bullish_candle(df: pd.DataFrame) -> pd.Series:
    return df["close"] > df["open"]

def bearish_candle(df: pd.DataFrame) -> pd.Series:
    return df["close"] < df["open"]

def recent_swing_high(df: pd.DataFrame, lookback: int) -> Optional[float]:
    if len(df) < lookback + 1: return None
    window = df.iloc[-(lookback + 1):-1]
    return float(window["high"].max()) if not window.empty else None

def recent_swing_low(df: pd.DataFrame, lookback: int) -> Optional[float]:
    if len(df) < lookback + 1: return None
    window = df.iloc[-(lookback + 1):-1]
    return float(window["low"].min()) if not window.empty else None

def directional_candle_count(df: pd.DataFrame, direction: str, window: int) -> int:
    if len(df) < window: return 0
    recent = df.iloc[-window:]
    if direction == "BUY": return int((recent["close"] > recent["open"]).sum())
    if direction == "SELL": return int((recent["close"] < recent["open"]).sum())
    return 0

def prepare_indicators(df: pd.DataFrame, fast_ema: int, slow_ema: int, rsi_period: int, atr_period: int) -> pd.DataFrame:
    out = clean_ohlc(df)
    out["ema_fast"] = ema(out["close"], fast_ema)
    out["ema_slow"] = ema(out["close"], slow_ema)
    out["rsi"] = rsi(out["close"], rsi_period)
    out["atr"] = atr(out, atr_period)
    out["body"] = candle_body(out)
    out["range"] = candle_range(out)
    out["body_ratio"] = body_ratio(out)
    out["bullish"] = bullish_candle(out)
    out["bearish"] = bearish_candle(out)
    return out

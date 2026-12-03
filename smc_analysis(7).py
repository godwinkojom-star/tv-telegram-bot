"""
==========================================================
 SmartFX Signal Bot V2.0
 Strategy Engine
 Part 1
==========================================================
"""

# Tracked independently from app.py's VERSION - this file didn't have
# its own version number before, which made it impossible to tell from
# the running bot which analysis-engine version was actually deployed.
# Bump this whenever a real change lands here (new/changed factors,
# SL/TP ratio changes, confidence scoring changes, etc.), same as
# app.py's own VERSION is bumped for bot-side changes.
#
# 1.1.0 - Added an "entry freshness" gate (is_entry_extended) that
#         blocks a signal if price has already moved sharply in the
#         trade's direction over the last few candles before the
#         signal would fire. SMC-style confirmations (BOS/CHoCH/
#         liquidity sweep/FVG) only complete AFTER the move that
#         proves them has already happened, which was causing signals
#         to fire on XAU/USD, SOLUSDT and ETHUSDT right as price was
#         already extended/exhausted - "chasing" a move that was
#         about to reverse, instead of catching it fresh.
SMC_VERSION = "1.2.0"

from math import fabs


# ==========================================================
# EMA
# ==========================================================

def calculate_ema(prices, period):
    if len(prices) < period:
        return None

    multiplier = 2 / (period + 1)

    ema = sum(prices[:period]) / period

    for price in prices[period:]:
        ema = ((price - ema) * multiplier) + ema

    return ema


# ==========================================================
# RSI
# ==========================================================

def calculate_rsi(closes, period=9):

    if len(closes) < period + 1:
        return None

    gains = []
    losses = []

    for i in range(1, len(closes)):

        change = closes[i] - closes[i - 1]

        if change > 0:
            gains.append(change)
            losses.append(0)

        else:
            gains.append(0)
            losses.append(abs(change))

    avg_gain = sum(gains[-period:]) / period
    avg_loss = sum(losses[-period:]) / period

    if avg_loss == 0:
        return 100

    rs = avg_gain / avg_loss

    return 100 - (100 / (1 + rs))


# ==========================================================
# ATR
# ==========================================================

def calculate_atr(candles, period=14):

    if len(candles) < period + 1:
        return None

    tr_values = []

    for i in range(1, len(candles)):

        high = candles[i]["high"]
        low = candles[i]["low"]
        prev_close = candles[i - 1]["close"]

        tr = max(
            high - low,
            abs(high - prev_close),
            abs(low - prev_close)
        )

        tr_values.append(tr)

    return sum(tr_values[-period:]) / period


# ==========================================================
# SWING HIGH / SWING LOW DETECTION
# ==========================================================

def find_swing_highs_lows(candles, lookback=2):
    """
    Finds real pivot points: a swing high is a candle whose high is
    higher than 'lookback' candles on both sides of it. A swing low
    is the mirror opposite. This is more accurate than just taking
    the highest/lowest price over a window, since it reflects actual
    market structure turning points.
    """

    swing_highs = []
    swing_lows = []

    n = len(candles)

    for i in range(lookback, n - lookback):

        window_before = candles[i - lookback:i]
        window_after = candles[i + 1:i + 1 + lookback]

        current_high = candles[i]["high"]
        current_low = candles[i]["low"]

        if (
            all(current_high > c["high"] for c in window_before)
            and all(current_high > c["high"] for c in window_after)
        ):
            swing_highs.append({"index": i, "price": current_high})

        if (
            all(current_low < c["low"] for c in window_before)
            and all(current_low < c["low"] for c in window_after)
        ):
            swing_lows.append({"index": i, "price": current_low})

    return swing_highs, swing_lows


# ==========================================================
# SUPPORT / RESISTANCE
# ==========================================================

def get_support_resistance(candles, window=30, swing_lookback=2):

    recent = candles[-window:]

    swing_highs, swing_lows = find_swing_highs_lows(recent, lookback=swing_lookback)

    # Prefer the most recent real swing point. Fall back to the simple
    # highest/lowest price in the window if no clear swing was found
    # (e.g. not enough candles, or a strongly one-directional move).
    if swing_lows:
        support = swing_lows[-1]["price"]
    else:
        support = min(c["low"] for c in recent)

    if swing_highs:
        resistance = swing_highs[-1]["price"]
    else:
        resistance = max(c["high"] for c in recent)

    return support, resistance


# ==========================================================
# MARKET STRENGTH
# ==========================================================

def market_strength(candles, period=14):

    closes = [c["close"] for c in candles[-period:]]

    movement = 0

    for i in range(1, len(closes)):
        movement += fabs(closes[i] - closes[i - 1])

    return movement / period


# ==========================================================
# EMA 200 TREND
# ==========================================================

def get_trend_direction(candles_4h):

    if len(candles_4h) < 200:
        return None

    closes = [c["close"] for c in candles_4h]

    ema200 = calculate_ema(closes, 200)

    price = closes[-1]

    if price > ema200:
        return "BUY"

    if price < ema200:
        return "SELL"

    return None

# ==========================================================
# BREAK OF STRUCTURE (BOS)
# ==========================================================

def detect_bos(candles, lookback=10):
    """
    Detects a simple Break of Structure.
    Returns:
        "BUY"
        "SELL"
        None
    """

    if len(candles) < lookback + 5:
        return None

    highs = [c["high"] for c in candles[-lookback:]]
    lows = [c["low"] for c in candles[-lookback:]]

    current_close = candles[-1]["close"]

    if current_close > max(highs[:-1]):
        return "BUY"

    if current_close < min(lows[:-1]):
        return "SELL"

    return None


# ==========================================================
# CHANGE OF CHARACTER (CHOCH)
# ==========================================================

def detect_choch(candles, lookback=15):
    """
    Simple Change of Character detection.
    """

    if len(candles) < lookback + 5:
        return None

    previous = candles[-lookback:-1]

    highest = max(c["high"] for c in previous)
    lowest = min(c["low"] for c in previous)

    current = candles[-1]["close"]

    if current > highest:
        return "BUY"

    if current < lowest:
        return "SELL"

    return None


# ==========================================================
# LIQUIDITY SWEEP
# ==========================================================

def detect_liquidity_sweep(candles, lookback=15):
    """
    Detects a liquidity sweep: a wick pierces beyond a recent
    swing high/low (hunting stop-losses / triggering breakout orders),
    but the candle closes back on the other side - a classic sign of
    a trap before a reversal.
    Returns "BUY" (bullish sweep of a low), "SELL" (bearish sweep of
    a high), or None.
    """

    if len(candles) < lookback + 2:
        return None

    recent = candles[-lookback:-1]
    current = candles[-1]

    recent_high = max(c["high"] for c in recent)
    recent_low = min(c["low"] for c in recent)

    # Bearish sweep: wick pokes above the recent high, but closes back below it
    if current["high"] > recent_high and current["close"] < recent_high:
        return "SELL"

    # Bullish sweep: wick pokes below the recent low, but closes back above it
    if current["low"] < recent_low and current["close"] > recent_low:
        return "BUY"

    return None


# ==========================================================
# FAIR VALUE GAP (FVG)
# ==========================================================

def detect_fair_value_gap(candles, lookback=10):
    """
    Looks for a Fair Value Gap: a 3-candle imbalance where the first
    candle's range doesn't overlap the third candle's range at all,
    leaving a "gap" the market moved through too fast to trade -
    price often returns to fill it before continuing.
    Returns "BUY" (bullish gap), "SELL" (bearish gap), or None -
    the most recent one found in the lookback window.
    """

    if len(candles) < lookback + 2:
        return None

    recent = candles[-lookback:]

    for i in range(len(recent) - 1, 1, -1):

        first_candle = recent[i - 2]
        third_candle = recent[i]

        if first_candle["high"] < third_candle["low"]:
            return "BUY"

        if first_candle["low"] > third_candle["high"]:
            return "SELL"

    return None


# ==========================================================
# DOJI REVERSAL (Dragonfly / Gravestone)
# ==========================================================

def detect_doji_reversal(candles):
    """
    Checks the most recent candle for a Dragonfly Doji (small body near
    the top, long lower wick, tiny upper wick - a bullish rejection of
    lower prices) or its mirror, a Gravestone Doji (small body near the
    bottom, long upper wick - a bearish rejection of higher prices).
    Returns "BUY", "SELL", or None.
    """

    if not candles:
        return None

    c = candles[-1]

    candle_range = c["high"] - c["low"]

    if candle_range == 0:
        return None

    body = abs(c["close"] - c["open"])
    upper_wick = c["high"] - max(c["close"], c["open"])
    lower_wick = min(c["close"], c["open"]) - c["low"]

    if (
        lower_wick > candle_range * 0.6
        and upper_wick < candle_range * 0.1
        and body < candle_range * 0.2
    ):
        return "BUY"

    if (
        upper_wick > candle_range * 0.6
        and lower_wick < candle_range * 0.1
        and body < candle_range * 0.2
    ):
        return "SELL"

    return None


# ==========================================================
# ADX (TREND STRENGTH)
# ==========================================================

def calculate_adx(candles, period=14):
    """
    Average Directional Index - measures how STRONG a trend is,
    regardless of direction. High ADX = real momentum behind the
    move. Low ADX = choppy, directionless market where signals are
    more likely to get whipsawed.

    NOTE: this is a simplified single-pass version (technically DX
    rather than a fully double-smoothed ADX), which is a common
    lightweight approximation - it captures the same "trend strength"
    signal without needing extra historical smoothing.
    """

    if len(candles) < period * 2:
        return None

    plus_dm = []
    minus_dm = []
    tr_list = []

    for i in range(1, len(candles)):

        high = candles[i]["high"]
        low = candles[i]["low"]
        prev_high = candles[i - 1]["high"]
        prev_low = candles[i - 1]["low"]
        prev_close = candles[i - 1]["close"]

        up_move = high - prev_high
        down_move = prev_low - low

        plus_dm.append(up_move if (up_move > down_move and up_move > 0) else 0)
        minus_dm.append(down_move if (down_move > up_move and down_move > 0) else 0)

        tr = max(
            high - low,
            abs(high - prev_close),
            abs(low - prev_close),
        )
        tr_list.append(tr)

    if len(tr_list) < period:
        return None

    atr = sum(tr_list[-period:]) / period

    if atr == 0:
        return 0

    plus_di = 100 * (sum(plus_dm[-period:]) / period) / atr
    minus_di = 100 * (sum(minus_dm[-period:]) / period) / atr

    if (plus_di + minus_di) == 0:
        return 0

    return 100 * abs(plus_di - minus_di) / (plus_di + minus_di)


# ==========================================================
# ATR VOLATILITY FILTER
# ==========================================================

def is_atr_healthy(candles, period=14, lookback=50, ratio=0.8):
    """
    Checks that current volatility (ATR) is reasonably active compared
    to its own recent longer-term average - a sign the market actually
    has room to move, without being a rigid hard gate. Replaces the
    old, cruder market_strength() check.
    """

    total_needed = lookback + period

    if len(candles) < total_needed:
        return False

    current_atr = calculate_atr(candles, period)

    baseline_candles = candles[-total_needed:-period]

    if len(baseline_candles) < period + 1:
        return False

    baseline_atr = calculate_atr(baseline_candles, period)

    if baseline_atr is None or baseline_atr == 0 or current_atr is None:
        return False

    return current_atr >= baseline_atr * ratio


# ==========================================================
# TREND AGE (avoid entering an already-exhausted move)
# ==========================================================

def calculate_trend_age(candles, direction, max_lookback=10):
    """
    Counts how many consecutive recent candles have already moved in
    the trade's direction. A high count means the move may already be
    stretched/exhausted rather than fresh.
    """

    count = 0

    for c in reversed(candles[-max_lookback:]):
        if direction == "BUY" and c["close"] > c["open"]:
            count += 1
        elif direction == "SELL" and c["close"] < c["open"]:
            count += 1
        else:
            break

    return count


def is_trend_fresh(candles, direction, max_age=6):
    return calculate_trend_age(candles, direction, max_lookback=max_age + 2) <= max_age


# ==========================================================
# CANDLE BODY STRENGTH
# ==========================================================

def is_strong_candle_body(candle, min_body_ratio=0.6):
    candle_range = candle["high"] - candle["low"]

    if candle_range == 0:
        return False

    body = abs(candle["close"] - candle["open"])

    return (body / candle_range) >= min_body_ratio


# ==========================================================
# DISTANCE FROM EMA (avoid chasing an already-extended move)
# ==========================================================

def is_price_near_ema(price, ema, atr, max_distance_atr=1.5):
    if atr is None or atr == 0:
        return False

    return abs(price - ema) <= atr * max_distance_atr


# ==========================================================
# HIGHER-TIMEFRAME STRUCTURE
# ==========================================================

def htf_structure_confirms(candles, direction, lookback=30, swing_lookback=3):
    """
    Approximates higher-timeframe structure using swing points from
    the available candle history: for BUY, price should be above the
    most recent significant swing low; for SELL, below the most
    recent significant swing high.
    """

    swing_highs, swing_lows = find_swing_highs_lows(candles[-lookback:], lookback=swing_lookback)
    price = candles[-1]["close"]

    if direction == "BUY":
        if not swing_lows:
            return False
        return price > swing_lows[-1]["price"]

    if not swing_highs:
        return False
    return price < swing_highs[-1]["price"]


# ==========================================================
# VOLUME CONFIRMATION
# ==========================================================

def is_volume_above_average(candles, period=20):
    """
    Checks whether the most recent candle's volume is above its
    recent average - a sign of real participation behind the move,
    not a quiet, low-conviction print.

    Returns True/False when real volume data is available, or None
    when it isn't (common for forex, where volume data is often
    missing or zero) - None should be treated as neutral, not a
    failure, so forex pairs aren't unfairly penalized for a data gap.
    """

    if len(candles) < period + 1:
        return None

    baseline = candles[-(period + 1):-1]
    volumes = [c.get("volume", 0) for c in baseline]

    if not volumes:
        return None

    avg_volume = sum(volumes) / len(volumes)
    current_volume = candles[-1].get("volume", 0)

    if avg_volume == 0:
        return None

    return current_volume > avg_volume


# ==========================================================
# BOLLINGER BANDS
# ==========================================================

def calculate_bollinger_bands(closes, period=20, num_std=2):

    if len(closes) < period:
        return None

    recent = closes[-period:]
    mean = sum(recent) / period
    variance = sum((c - mean) ** 2 for c in recent) / period
    std_dev = variance ** 0.5

    upper = mean + num_std * std_dev
    lower = mean - num_std * std_dev

    return upper, mean, lower


def bollinger_confirms(closes, direction, period=20, num_std=2):
    """
    Checks whether price still has realistic room to move in its
    direction before hitting the opposite Bollinger Band -
    i.e. it isn't already statistically overextended.
    """

    bands = calculate_bollinger_bands(closes, period, num_std)

    if bands is None:
        return False

    upper, middle, lower = bands
    price = closes[-1]

    if direction == "BUY":
        return price <= middle

    return price >= middle


# ==========================================================
# ORDER BLOCK
# ==========================================================

def detect_order_block(candles, window=20, impulse_multiplier=1.5):
    """
    Finds the order block zone: the last opposite-colored candle right
    before a strong impulsive move, which is what actually defines an
    order block in SMC. Falls back to the simple high/low range of the
    window if no clear impulsive move is found.
    """

    recent = candles[-window:]

    if len(recent) < 5:
        zone_high = max(c["high"] for c in recent)
        zone_low = min(c["low"] for c in recent)
        return zone_low, zone_high

    bodies = [abs(c["close"] - c["open"]) for c in recent]
    avg_body = sum(bodies) / len(bodies)

    # Walk backwards looking for the most recent strong impulsive candle
    for i in range(len(recent) - 1, 0, -1):

        body = abs(recent[i]["close"] - recent[i]["open"])
        is_bullish_impulse = recent[i]["close"] > recent[i]["open"] and body > avg_body * impulse_multiplier
        is_bearish_impulse = recent[i]["close"] < recent[i]["open"] and body > avg_body * impulse_multiplier

        if is_bullish_impulse or is_bearish_impulse:
            ob_candle = recent[i - 1]
            return ob_candle["low"], ob_candle["high"]

    # No clear impulsive move found - fall back to the simple range
    zone_high = max(c["high"] for c in recent)
    zone_low = min(c["low"] for c in recent)
    return zone_low, zone_high


# ==========================================================
# CHECK IF PRICE IS INSIDE ORDER BLOCK
# ==========================================================

def inside_order_block(price, zone_low, zone_high, buffer=0.002):

    return (
        zone_low * (1 - buffer)
        <= price
        <= zone_high * (1 + buffer)
    )


# ==========================================================
# RISK LEVEL
# ==========================================================

def calculate_risk(entry, atr):

    if atr is None:
        return "🟡 MEDIUM"

    ratio = atr / entry

    if ratio < 0.004:
        return "🟢 LOW"

    if ratio < 0.009:
        return "🟡 MEDIUM"

    return "🔴 HIGH"


# ==========================================================
# CONFIDENCE SCORE
# ==========================================================

def is_rsi_overextended(rsi, direction):
    if direction == "BUY":
        return rsi > 75
    return rsi < 25


# ==========================================================
# ENTRY FRESHNESS (late-entry / chasing prevention)
# ==========================================================

# How many recent candles to measure the "already moved" distance
# over, and how many multiples of ATR that move is allowed to be
# before a signal is considered too extended/late. Tunable -
# raise EXTENSION_MAX_ATR_MULT to allow more signals through (looser),
# lower it to block more chasing entries (stricter, but fewer signals).
EXTENSION_LOOKBACK_CANDLES = 3
EXTENSION_MAX_ATR_MULT = 0.6


def is_entry_extended(candles, direction, atr, lookback=EXTENSION_LOOKBACK_CANDLES,
                       max_move_atr=EXTENSION_MAX_ATR_MULT):
    """
    Checks whether price has already moved sharply in the trade's
    direction over the last few candles, right before a signal would
    fire.

    SMC-style confirmations (BOS, CHoCH, liquidity sweep, FVG) only
    complete AFTER the move that proves them has already happened -
    that's what makes them confirmations. But it also means that by
    the time one fires, price may already be near the end of that
    move rather than the start of it. Entering there means chasing a
    move that's about to reverse, instead of catching it fresh.

    This isn't a strategy-quality check (that's what confidence and
    the other factors are for) - it's purely a timing check: has price
    already run too far, too fast, right before this signal?

    Returns True if the entry looks already extended and the signal
    should be skipped.
    """
    if atr is None or atr <= 0 or len(candles) < lookback + 1:
        return False

    reference_close = candles[-(lookback + 1)]["close"]
    latest_close = candles[-1]["close"]
    moved = latest_close - reference_close

    if direction == "BUY":
        return moved > atr * max_move_atr

    return moved < -atr * max_move_atr


def build_confirmation_factors(
    direction,
    trend_4h,
    ema_fast,
    ema_slow,
    rsi,
    adx,
    volume_ok,
    bollinger_ok,
    bos,
    choch,
    liquidity_sweep,
    fvg,
    doji,
    order_block_ok,
    htf_ok,
    ema_distance_ok,
    trend_fresh_ok,
    strong_candle_ok,
    atr_healthy_ok,
):
    """
    Builds the full pass/fail breakdown of every factor that feeds into
    (or gates) a signal, for the dashboard's strategy confirmation
    checklist - lets the person see WHY the bot accepted a setup, not
    just the final confidence number.
    """
    return {
        "trend_match": trend_4h == direction,
        "adx_strong": bool(adx is not None and adx > 25),
        "ema_aligned": bool(ema_fast > ema_slow) if direction == "BUY" else bool(ema_fast < ema_slow),
        "rsi_direction": bool(rsi >= 55) if direction == "BUY" else bool(rsi <= 45),
        "volume_above_avg": bool(volume_ok) if volume_ok is not None else None,
        "bos": bos == direction,
        "choch": choch == direction,
        "liquidity_sweep": liquidity_sweep == direction,
        "fair_value_gap": fvg == direction,
        "doji_reversal": doji == direction,
        "bollinger_room": bool(bollinger_ok),
        "order_block": bool(order_block_ok),
        "htf_structure": bool(htf_ok),
        "ema_distance_ok": bool(ema_distance_ok),
        "trend_fresh": bool(trend_fresh_ok),
        "strong_candle": bool(strong_candle_ok),
        "atr_healthy": bool(atr_healthy_ok),
    }


def calculate_confidence(
    trend,
    ema_fast,
    ema_slow,
    rsi,
    adx,
    volume_ok,
    bollinger_ok,
    bos,
    choch,
    liquidity_sweep,
    order_block_ok,
    htf_ok,
    ema_distance_ok,
    trend_fresh_ok,
    strong_candle_ok,
    atr_healthy_ok,
    direction,
):

    score = 0

    # Higher timeframe trend
    if trend == direction:
        score += 20

    # ADX - real trend strength, filters out choppy/directionless markets
    if adx is not None and adx > 25:
        score += 15

    # EMA alignment
    if direction == "BUY" and ema_fast > ema_slow:
        score += 10

    if direction == "SELL" and ema_fast < ema_slow:
        score += 10

    # RSI direction
    if direction == "BUY" and rsi >= 55:
        score += 10

    if direction == "SELL" and rsi <= 45:
        score += 10

    # RSI NOT already overextended (avoids entering right before a
    # profit-taking snapback) - reduced weight, strong trends can
    # legitimately ride overbought/oversold for a while
    if not is_rsi_overextended(rsi, direction):
        score += 3

    # Volume above average - real participation behind the move.
    # volume_ok is None when no reliable data exists (common for
    # forex) - Python treats None as falsy, so it just contributes
    # no points rather than being treated as a failure.
    if volume_ok:
        score += 10

    # BOS
    if bos == direction:
        score += 10

    # CHOCH
    if choch == direction:
        score += 5

    # Liquidity sweep confirming this direction
    if liquidity_sweep == direction:
        score += 5

    # Bollinger Bands - still has room to run before the opposite band
    # (reduced weight - less reliable standalone than structure-based checks)
    if bollinger_ok:
        score += 5

    # Order Block - price reacting from a real order block zone
    # (moved from a hard requirement to a scored bonus)
    if order_block_ok:
        score += 10

    # Higher-timeframe structure agrees
    if htf_ok:
        score += 5

    # Price isn't already too extended from EMA21
    if ema_distance_ok:
        score += 5

    # The move isn't already exhausted (too many consecutive candles
    # in the same direction already)
    if trend_fresh_ok:
        score += 5

    # The signal candle has real conviction behind it (a strong body,
    # not an indecisive small-bodied print)
    if strong_candle_ok:
        score += 5

    # Volatility is reasonably active, not dead/flat - replaces the
    # old rigid market_strength() hard reject with a soft bonus instead
    if atr_healthy_ok:
        score += 5

    return min(score, 100)


# ==========================================================
# TAKE PROFIT / STOP LOSS
# ==========================================================
# TP/SL ratios (redesigned - see version history below):
#   SL  = 1.5x ATR
#   TP1 = 1.5x ATR  (1:1)
#   TP2 = 2.3x ATR  (1:1.5)
#   TP3 = 3.5x ATR  (1:2.3, combined position averages out to roughly
#                    a 3.3-3.5 total R:R across TP1/TP2/TP3 together)
#
# Previous version (up to v2.6.2) used SL = 2.0x, TP1 = 1.0x (1:0.5) -
# TP1 was less than the SL distance, which meant a trade needed roughly
# a 67%+ win rate on TP1 alone just to break even. This redesign brings
# TP1 to a fair 1:1 so the math works at realistic win rates, while
# still keeping the SL meaningfully tighter than before (1.5x vs 2.0x)
# so it isn't a huge tradeoff in stop distance either.
#
# TP1 is also checked against support/resistance: if the raw ATR-based
# TP1 would land at or beyond a known resistance (BUY) or support (SELL)
# wall, it's pulled back to give the trade a realistic shot at actually
# reaching it, instead of requiring price to break straight through a
# wall on the very first attempt.

def calculate_targets(entry, atr, direction, support=None, resistance=None):

    if direction == "BUY":

        sl = entry - atr * 1.5

        tp1 = entry + atr * 1.5
        tp2 = entry + atr * 2.3
        # Conditional 4R TP3: with a 1.5 ATR stop, 4R is 6 ATR.
        # Use it only when the detected resistance leaves enough room;
        # otherwise preserve the existing 3.5 ATR TP3 baseline.
        tp3_baseline = entry + atr * 3.5
        tp3_four_r = entry + atr * 6.0
        tp3 = tp3_four_r if (resistance is not None and resistance >= tp3_four_r) else tp3_baseline

        if resistance is not None and tp1 >= resistance:
            buffer = (resistance - entry) * 0.9
            if buffer > 0:
                tp1 = entry + buffer

    else:

        sl = entry + atr * 1.5

        tp1 = entry - atr * 1.5
        tp2 = entry - atr * 2.3
        # Conditional 4R TP3: with a 1.5 ATR stop, 4R is 6 ATR.
        # Use it only when the detected support leaves enough room;
        # otherwise preserve the existing 3.5 ATR TP3 baseline.
        tp3_baseline = entry - atr * 3.5
        tp3_four_r = entry - atr * 6.0
        tp3 = tp3_four_r if (support is not None and support <= tp3_four_r) else tp3_baseline

        if support is not None and tp1 <= support:
            buffer = (entry - support) * 0.9
            if buffer > 0:
                tp1 = entry - buffer

    return (
        round(sl, 6),
        round(tp1, 6),
        round(tp2, 6),
        round(tp3, 6),
    )


# ==========================================================
# MAIN ANALYSIS
# ==========================================================

def get_scan_snapshot(candles, trend_4h):
    """
    Lightweight scan status for the market-scanner dashboard panel -
    computes trend/confidence for whichever direction the 4H trend is
    currently pointing, WITHOUT requiring a full signal to actually
    fire. This lets the dashboard show every watched pair's current
    state (trend, confidence %, watching/no-setup/signal) even for
    pairs that never end up sending anything to Telegram.

    Deliberately kept fully separate from analyze_candles() - that
    function's stricter signal-generation contract (only returns
    something when a real signal qualifies) is never touched by this.
    """
    if len(candles) < 50 or trend_4h not in ("BUY", "SELL"):
        return None

    closes = [c["close"] for c in candles]
    ema_fast = calculate_ema(closes, 9)
    ema_slow = calculate_ema(closes, 21)
    rsi = calculate_rsi(closes, 9)
    atr = calculate_atr(candles)

    if None in (ema_fast, ema_slow, rsi, atr):
        if isinstance(diagnostics, dict):
            diagnostics.update({
                "outcome": "ERROR",
                "failed_gate": "indicators",
                "reason": "One or more required indicators could not be calculated",
                "indicator_values": {
                    "ema_fast": ema_fast, "ema_slow": ema_slow,
                    "rsi": rsi, "atr": atr,
                },
            })
        return None

    entry = closes[-1]
    direction = trend_4h

    bos = detect_bos(candles)
    choch = detect_choch(candles)
    liquidity_sweep = detect_liquidity_sweep(candles)
    fvg = detect_fair_value_gap(candles)
    doji = detect_doji_reversal(candles)
    adx = calculate_adx(candles)
    volume_ok = is_volume_above_average(candles)
    atr_healthy = is_atr_healthy(candles)
    strong_candle_ok = is_strong_candle_body(candles[-1])
    zone_low, zone_high = detect_order_block(candles)
    order_block_ok = inside_order_block(entry, zone_low, zone_high)
    bollinger_ok = bollinger_confirms(closes, direction)
    htf_ok = htf_structure_confirms(candles, direction)
    ema_distance_ok = is_price_near_ema(entry, ema_slow, atr)
    trend_fresh_ok = is_trend_fresh(candles, direction)

    confidence = calculate_confidence(
        trend_4h, ema_fast, ema_slow, rsi, adx, volume_ok, bollinger_ok,
        bos, choch, liquidity_sweep, order_block_ok, htf_ok,
        ema_distance_ok, trend_fresh_ok, strong_candle_ok, atr_healthy,
        direction,
    )

    confirmed = (
        choch == direction or liquidity_sweep == direction
        or fvg == direction or doji == direction
    )

    if confidence >= 80 and confirmed:
        status = "signal"
    elif confidence >= 60:
        status = "watching"
    else:
        status = "no_setup"

    return {
        "direction": direction,
        "confidence": confidence,
        "status": status,
    }


def analyze_candles(candles, trend_4h=None, diagnostics=None):
    """Analyze candles; optional diagnostics explain why no signal qualified.

    Diagnostics are observability-only. They do not alter signal thresholds,
    confirmations, calculations, or the successful signal payload.
    """
    if isinstance(diagnostics, dict):
        diagnostics.clear()
        diagnostics.update({
            "outcome": "NO_CANDIDATE",
            "candidate_detected": False,
            "candidate_direction": None,
            "failed_gate": "directional_filters",
            "reason": "No directional candidate evaluated",
            "failed_gates": [],
        })

    if len(candles) < 50:
        if isinstance(diagnostics, dict):
            diagnostics.update({
                "outcome": "NO_DATA",
                "failed_gate": "market_data",
                "reason": "Fewer than 50 entry candles",
                "candle_count": len(candles),
            })
        return None

    closes = [c["close"] for c in candles]

    ema_fast = calculate_ema(closes, 9)
    ema_slow = calculate_ema(closes, 21)
    rsi = calculate_rsi(closes, 9)
    atr = calculate_atr(candles)

    if None in (ema_fast, ema_slow, rsi, atr):
        if isinstance(diagnostics, dict):
            diagnostics.update({
                "outcome": "ERROR",
                "failed_gate": "indicators",
                "reason": "One or more required indicators could not be calculated",
                "indicator_values": {
                    "ema_fast": ema_fast, "ema_slow": ema_slow,
                    "rsi": rsi, "atr": atr,
                },
            })
        return None

    entry = closes[-1]

    support, resistance = get_support_resistance(candles)

    bos = detect_bos(candles)
    choch = detect_choch(candles)
    liquidity_sweep = detect_liquidity_sweep(candles)
    fvg = detect_fair_value_gap(candles)
    doji = detect_doji_reversal(candles)
    adx = calculate_adx(candles)
    volume_ok = is_volume_above_average(candles)
    atr_healthy = is_atr_healthy(candles)
    strong_candle_ok = is_strong_candle_body(candles[-1])

    buy_filters = {
        "higher_timeframe_trend": trend_4h == "BUY",
        "ema_alignment": ema_fast > ema_slow,
        "rsi_direction": rsi >= 55,
    }
    sell_filters = {
        "higher_timeframe_trend": trend_4h == "SELL",
        "ema_alignment": ema_fast < ema_slow,
        "rsi_direction": rsi <= 45,
    }
    buy_candidate = all(buy_filters.values())
    sell_candidate = all(sell_filters.values())

    if not buy_candidate and not sell_candidate:
        failed = []
        if trend_4h not in ("BUY", "SELL"):
            failed.append("4H trend has no BUY/SELL bias")
        elif trend_4h == "BUY":
            if not buy_filters["ema_alignment"]:
                failed.append("EMA 9 is not above EMA 21")
            if not buy_filters["rsi_direction"]:
                failed.append("RSI is below the BUY threshold of 55")
        elif trend_4h == "SELL":
            if not sell_filters["ema_alignment"]:
                failed.append("EMA 9 is not below EMA 21")
            if not sell_filters["rsi_direction"]:
                failed.append("RSI is above the SELL threshold of 45")
        if isinstance(diagnostics, dict):
            diagnostics.update({
                "outcome": "NO_CANDIDATE",
                "candidate_detected": False,
                "candidate_direction": None,
                "failed_gate": "directional_filters",
                "reason": "; ".join(failed) or "Directional filters are not aligned",
                "failed_gates": failed,
                "trend_4h": trend_4h,
                "ema_fast": round(ema_fast, 8),
                "ema_slow": round(ema_slow, 8),
                "rsi": round(rsi, 2),
            })
        return None

    # Order Block is now a scored bonus (price reacting from a real
    # zone) rather than a hard requirement that blocks everything else.
    zone_low, zone_high = detect_order_block(candles)
    order_block_ok = inside_order_block(entry, zone_low, zone_high)

    # ================= BUY =================

    if (
        trend_4h == "BUY"
        and ema_fast > ema_slow
        and rsi >= 55
    ):

        bollinger_ok = bollinger_confirms(closes, "BUY")
        htf_ok = htf_structure_confirms(candles, "BUY")
        ema_distance_ok = is_price_near_ema(entry, ema_slow, atr)
        trend_fresh_ok = is_trend_fresh(candles, "BUY")

        confidence = calculate_confidence(
            trend_4h,
            ema_fast,
            ema_slow,
            rsi,
            adx,
            volume_ok,
            bollinger_ok,
            bos,
            choch,
            liquidity_sweep,
            order_block_ok,
            htf_ok,
            ema_distance_ok,
            trend_fresh_ok,
            strong_candle_ok,
            atr_healthy,
            "BUY"
        )

        confirmed = (
            choch == "BUY"
            or liquidity_sweep == "BUY"
            or fvg == "BUY"
            or doji == "BUY"
        )

        confirmation_checks = {
            "choch": choch == "BUY",
            "liquidity_sweep": liquidity_sweep == "BUY",
            "fvg": fvg == "BUY",
            "doji": doji == "BUY",
        }
        if isinstance(diagnostics, dict):
            diagnostics.update({
                "outcome": "REJECTED",
                "candidate_detected": True,
                "candidate_direction": "BUY",
                "failed_gate": None,
                "reason": None,
                "confidence": confidence,
                "confidence_threshold": 80,
                "confirmed": confirmed,
                "confirmation_checks": confirmation_checks,
                "trend_4h": trend_4h,
                "ema_fast": round(ema_fast, 8),
                "ema_slow": round(ema_slow, 8),
                "rsi": round(rsi, 2),
                "order_block_bonus": bool(order_block_ok),
            })

        if confidence >= 80 and confirmed:

            # Late-entry / chasing check: if price has already moved
            # sharply in this direction over the last few candles, the
            # move this confirmation is based on has likely already
            # happened - skip rather than chase it near exhaustion.
            if is_entry_extended(candles, "BUY", atr):
                if isinstance(diagnostics, dict):
                    diagnostics.update({
                        "failed_gate": "entry_freshness",
                        "reason": "BUY entry is extended; refusing to chase the move",
                        "failed_gates": ["entry_freshness"],
                    })
                return None

            sl, tp1, tp2, tp3 = calculate_targets(
                entry,
                atr,
                "BUY",
                support=support,
                resistance=resistance,
            )

            # Sanity floor only - catches genuinely broken cases where
            # the wall-adjustment left almost no reward at all. Not a
            # strict RR requirement, since TP1 is intentionally close.
            risk = entry - sl
            reward = tp1 - entry

            if risk <= 0 or reward < risk * 0.25:
                if isinstance(diagnostics, dict):
                    diagnostics.update({
                        "failed_gate": "risk_reward_sanity",
                        "reason": "BUY risk/reward sanity floor not met",
                        "failed_gates": ["risk_reward_sanity"],
                        "risk": risk,
                        "tp1_reward": reward,
                    })
                return None

            if isinstance(diagnostics, dict):
                diagnostics.update({
                    "outcome": "SIGNAL",
                    "candidate_detected": True,
                    "candidate_direction": "BUY",
                    "failed_gate": None,
                    "reason": "Signal qualified",
                    "failed_gates": [],
                })

            return {
                "direction": "🟢 BUY",
                "entry": round(entry, 6),
                "sl": sl,
                "tp1": tp1,
                "tp2": tp2,
                "tp3": tp3,
                "confidence": confidence,
                "risk": calculate_risk(entry, atr),
                "atr": round(atr, 6),
                "factors": build_confirmation_factors(
                    "BUY", trend_4h, ema_fast, ema_slow, rsi, adx, volume_ok,
                    bollinger_ok, bos, choch, liquidity_sweep, fvg, doji,
                    order_block_ok, htf_ok, ema_distance_ok, trend_fresh_ok,
                    strong_candle_ok, atr_healthy,
                ),
                "support": round(support, 6),
                "resistance": round(resistance, 6),
            }
        else:
            failed = []
            if confidence < 80:
                failed.append("confidence %s%% is below the 80%% threshold" % confidence)
            if not confirmed:
                failed.append("missing BUY confirmation (CHOCH, liquidity sweep, FVG, or doji)")
            if isinstance(diagnostics, dict):
                diagnostics.update({
                    "failed_gate": "confidence" if confidence < 80 else "confirmation",
                    "reason": "; ".join(failed),
                    "failed_gates": [
                        gate for gate, failed_condition in (
                            ("confidence", confidence < 80),
                            ("confirmation", not confirmed),
                        ) if failed_condition
                    ],
                })
            return None

    # ================= SELL =================

    if (
        trend_4h == "SELL"
        and ema_fast < ema_slow
        and rsi <= 45
    ):

        bollinger_ok = bollinger_confirms(closes, "SELL")
        htf_ok = htf_structure_confirms(candles, "SELL")
        ema_distance_ok = is_price_near_ema(entry, ema_slow, atr)
        trend_fresh_ok = is_trend_fresh(candles, "SELL")

        confidence = calculate_confidence(
            trend_4h,
            ema_fast,
            ema_slow,
            rsi,
            adx,
            volume_ok,
            bollinger_ok,
            bos,
            choch,
            liquidity_sweep,
            order_block_ok,
            htf_ok,
            ema_distance_ok,
            trend_fresh_ok,
            strong_candle_ok,
            atr_healthy,
            "SELL"
        )

        confirmed = (
            choch == "SELL"
            or liquidity_sweep == "SELL"
            or fvg == "SELL"
            or doji == "SELL"
        )

        confirmation_checks = {
            "choch": choch == "SELL",
            "liquidity_sweep": liquidity_sweep == "SELL",
            "fvg": fvg == "SELL",
            "doji": doji == "SELL",
        }
        if isinstance(diagnostics, dict):
            diagnostics.update({
                "outcome": "REJECTED",
                "candidate_detected": True,
                "candidate_direction": "SELL",
                "failed_gate": None,
                "reason": None,
                "confidence": confidence,
                "confidence_threshold": 80,
                "confirmed": confirmed,
                "confirmation_checks": confirmation_checks,
                "trend_4h": trend_4h,
                "ema_fast": round(ema_fast, 8),
                "ema_slow": round(ema_slow, 8),
                "rsi": round(rsi, 2),
                "order_block_bonus": bool(order_block_ok),
            })

        if confidence >= 80 and confirmed:

            # Late-entry / chasing check: same as the BUY side above.
            if is_entry_extended(candles, "SELL", atr):
                if isinstance(diagnostics, dict):
                    diagnostics.update({
                        "failed_gate": "entry_freshness",
                        "reason": "SELL entry is extended; refusing to chase the move",
                        "failed_gates": ["entry_freshness"],
                    })
                return None

            sl, tp1, tp2, tp3 = calculate_targets(
                entry,
                atr,
                "SELL",
                support=support,
                resistance=resistance,
            )

            risk = sl - entry
            reward = entry - tp1

            if risk <= 0 or reward < risk * 0.25:
                if isinstance(diagnostics, dict):
                    diagnostics.update({
                        "failed_gate": "risk_reward_sanity",
                        "reason": "SELL risk/reward sanity floor not met",
                        "failed_gates": ["risk_reward_sanity"],
                        "risk": risk,
                        "tp1_reward": reward,
                    })
                return None

            if isinstance(diagnostics, dict):
                diagnostics.update({
                    "outcome": "SIGNAL",
                    "candidate_detected": True,
                    "candidate_direction": "SELL",
                    "failed_gate": None,
                    "reason": "Signal qualified",
                    "failed_gates": [],
                })

            return {
                "direction": "🔴 SELL",
                "entry": round(entry, 6),
                "sl": sl,
                "tp1": tp1,
                "tp2": tp2,
                "tp3": tp3,
                "confidence": confidence,
                "risk": calculate_risk(entry, atr),
                "atr": round(atr, 6),
                "factors": build_confirmation_factors(
                    "SELL", trend_4h, ema_fast, ema_slow, rsi, adx, volume_ok,
                    bollinger_ok, bos, choch, liquidity_sweep, fvg, doji,
                    order_block_ok, htf_ok, ema_distance_ok, trend_fresh_ok,
                    strong_candle_ok, atr_healthy,
                ),
                "support": round(support, 6),
                "resistance": round(resistance, 6),
            }
        else:
            failed = []
            if confidence < 80:
                failed.append("confidence %s%% is below the 80%% threshold" % confidence)
            if not confirmed:
                failed.append("missing SELL confirmation (CHOCH, liquidity sweep, FVG, or doji)")
            if isinstance(diagnostics, dict):
                diagnostics.update({
                    "failed_gate": "confidence" if confidence < 80 else "confirmation",
                    "reason": "; ".join(failed),
                    "failed_gates": [
                        gate for gate, failed_condition in (
                            ("confidence", confidence < 80),
                            ("confirmation", not confirmed),
                        ) if failed_condition
                    ],
                })
            return None

    return None

"""
==========================================================
 SmartFX Signal Bot
 Main Application (app.py) - Version 2.1.0
==========================================================

Reads live market data (Kraken for crypto, TwelveData for forex),
detects 4H trend, finds 1H/15M SMC entries using smc_analysis.py
(with multi-timeframe confirmation: 15M only fires if 1H agrees),
sends trading signals and trade updates to a private Telegram group,
keeps the public channel for announcements, and sends bot health /
statistics / morning & evening / weekly reports to a private Telegram chat. Tracks trade outcomes and per-pair performance.

Deployment note: run with a SINGLE worker (e.g. `gunicorn -w 1 app:app`)
since background threads and in-memory state are not shared across
multiple worker processes.

All state (active trades, statistics, last signals) is kept in memory.
If the process restarts, that state is lost. Add a database if you need
it to survive restarts/redeploys.
"""

import os
import json
import io
import json
import time
import logging
import threading
import math
import random
import hashlib
from datetime import datetime, timedelta, timezone

from flask import Flask, jsonify
import requests
from PIL import Image, ImageDraw, ImageFont, ImageFilter
import psycopg
from dotenv import load_dotenv

load_dotenv()

try:
    from pywebpush import webpush, WebPushException
    PUSH_AVAILABLE = True
except ImportError:
    PUSH_AVAILABLE = False

import news_engine
import pandas as pd

# Gold Reversal Scalper (paper-only, isolated)
try:
    from scalper import runner as gold_runner
    GOLD_SCALPER_AVAILABLE = True
except Exception as _gold_import_err:
    gold_runner = None
    GOLD_SCALPER_AVAILABLE = False
    print("Gold scalper import skipped:", _gold_import_err)



# ==========================================================
# VERSION
# ==========================================================
# Bump this every time a real batch of changes ships - makes it easy
# to know which version is running on Render and match it against
# the deployed build and its change notes.

# 2.51.0 - Gold TP1-TP5 milestone stop ladder; no time-based expiry; dedicated dashboard tracker.
# 2.46.0 - AutoBot finalization is idempotent and transactional: trade closure,
#          shared/strategy portfolio P/L and balance snapshots commit together.
#          Final P/L respects 50%/20%/30% position allocation at TP1/TP2/TP3;
#          repeated close calls cannot apply the same P/L twice. Additive
#          migrations ensure the lifecycle accounting columns exist.
#
# 2.45.0 - Trade lifecycle repair: removed the unintended post-TP1
#          entry-reversal/break-even auto-finalization. After TP1 the
#          monitor now continues toward TP2/TP3 until TP3 or the existing
#          tracking expiry; expiry finalizes at the highest confirmed TP.
#          Activity feed entries now clearly distinguish TP milestones,
#          continued tracking, and final expiry. Added risk-based GBP/JPY
#          sizing with JPY->USD conversion via USD/JPY; if conversion data
#          is unavailable, the trade is skipped rather than mis-sized.
#
# 2.10.0 - Same-candle ambiguity resolution: when a forex 1H/15M candle
#          shows both SL and TP1 in range (GBP/USD #0043 case), the bot
#          now fetches 1-minute candles for that exact hour and checks
#          them in order to determine which was actually hit first,
#          instead of always defaulting to LOSS. Paired with
#          smc_analysis 1.1.0's entry-freshness gate (blocks chasing
#          entries that fire after the confirming move already ran).
#
# 2.11.0 - Forex-scan-stall detection: Signal #0058 (GBP/USD) revealed
#          that forex scanning could silently stop advancing for over
#          an hour with nothing logged at all, because crypto scanning
#          kept succeeding and masked it from the existing combined
#          "analysis" heartbeat. Added a forex-only heartbeat
#          (forex_scan_heartbeat) that only updates when a full pass
#          over FOREX_PAIRS actually completes, a watchdog check that
#          alerts your private Telegram if it goes stale for 50+
#          minutes while the forex market is open, and a
#          [FOREX-SCAN-GATE] diagnostic log line on every
#          run_forex_analysis call so a repeat is immediately
#          diagnosable instead of guessed at from an absence of logs.
# 2.12.0 - Fixed the delayed public-group broadcast: the public
#          channel's branded result card now goes out immediately when
#          TP1 hits, same as the private alerts message, instead of
#          waiting until the trade fully closes (TP2/TP3/breakeven/
#          expiry) which could be hours later (Signal #0060 case).
#          Updated cards are sent the same way when TP2 or TP3 hit
#          too, so the public card always reflects the best level
#          reached so far. The breakeven and expiry paths no longer
#          send their own card, since by the time either fires the
#          card for the actual highest level reached has already gone
#          out - sending another there would just be a duplicate.
# 2.13.0 - Push notifications: New Signal, Signal Result (WIN/LOSS/
#          EXPIRED), and Bot Status (general loop stall + forex-scan
#          stall, both directions) now send real browser push
#          notifications via VAPID/webpush, on top of the existing
#          Telegram alerts. A separate Supabase Edge Function +
#          pg_cron job (bot-watchdog, runs every 5 min) handles true
#          "Render itself is down" detection independently of this
#          process, since an in-process watchdog can't alert about its
#          own process being dead.
# 2.14.0 - Auto-trading: users can opt in (Settings → Auto-Trading,
#          off by default) with a chosen risk % of their real Portfolio
#          balance. Position size = (balance x risk%) / |entry - SL|,
#          computed per user from their own real balance at signal
#          time - always uses SmartFX's own Entry/SL/TP, never a
#          separate sizing strategy. On the same real closure points
#          the bot already uses for cards/DB status (LOSS, TP1-final,
#          TP2, TP3, breakeven-reversal, expiry), the real $ P/L is
#          applied straight to that user's portfolio.balance and
#          logged to portfolio_balance_log, so the dashboard's
#          Today/Week/Month P/L picks it up automatically with no
#          separate dashboard logic needed. One auto-trade per
#          user+signal enforced by a DB unique constraint.
# 2.14.1 - Bugfix: auto-trades were never actually closing. Postgres
#          returns the `numeric` position_size column as a Python
#          Decimal, while entry/sl/tp1/tp2/tp3 (double precision) come
#          back as float - multiplying Decimal x float raised a
#          TypeError that was silently swallowed by a broad except,
#          so every close attempt failed quietly and auto_trades rows
#          stayed stuck OPEN forever even after their signal resolved.
#          Fixed by casting position_size to float right after fetch.
# 2.15.0 - Forex auto-trading now sizes in lots (MT5-style) instead of
#          a raw balance*risk%/SL-distance quantity: lot size starts
#          from balance (round(balance/10000, 2), floored at 0.01),
#          then shrinks in 0.01 steps - or skips the trade entirely if
#          even 0.01 is too much - to keep the real dollar risk under
#          the existing Risk % setting for that signal's actual SL
#          distance. Risk % keeps its job as the safety ceiling, not
#          the primary sizing calculation. Crypto auto-trading is
#          unchanged (still balance*risk%/SL-distance quantity sizing -
#          "lots" aren't a crypto concept).
# 2.16.0 - News Engine V1 scaffolding: added news_engine.py, a fully
#          independent module (own DB connection, own logging, no
#          imports from app.py or smc_analysis.py) that runs as its
#          own background thread and writes a real heartbeat every 5
#          minutes to news_engine_state. No news provider is
#          configured yet - fetch_news_events() is a clear placeholder
#          returning nothing, by design, until a provider is chosen
#          and connected after the current 30-day strategy trial ends
#          (Sept 19). app.py's existing watchdog gained one small
#          read-only health check on that heartbeat, reusing the same
#          alert/recovery pattern as everything else - this and
#          starting the thread are the ONLY two places app.py touches
#          this module. Nothing here can affect a signal's confidence,
#          block a signal, or touch the strategy - signals.news_tag /
#          news_event_id / news_context columns exist but nothing
#          writes to them yet.
# 2.17.0 - Fixed trades getting permanently stuck OPEN forever after a
#          restart: active_trades (the in-memory dict trade_monitor_loop
#          uses to keep watching a trade for TP2/TP3/breakeven/expiry)
#          starts empty every process restart - a deploy, a crash, a
#          Wispbyte hiccup - with nothing to reload it. Any trade mid-
#          tracking at that exact moment (TP1 already hit, still
#          watching for more) was silently wiped from memory and never
#          checked again - it just sat "OPEN" forever in both the
#          dashboard and (for auto-trading users) the real Portfolio,
#          since close_auto_trades_for_signal never got called for it
#          either. Added resume_open_trades_from_db(), called once at
#          startup before the trade-monitor loop begins: rebuilds
#          active_trades from every signals row where closed_at IS
#          NULL, so trade_monitor_loop picks up exactly where the
#          previous process left off instead of losing anything.
# 2.19.0 - Forex Auto Bot lot sizing fix: replaced the balance/10000
#          starting-lot + shrink-to-fit approach (which could skip valid
#          trades or behave unlike true risk% sizing) with pure
#          risk-based lot calculation: lot = floor(
#          (balance * risk%) / dollar_risk_per_1_lot ) to the symbol's
#          volume_step, using SmartFX's existing Entry/SL only. If the
#          safe lot is below the symbol min_volume, the trade is skipped
#          for that user rather than forcing the minimum (which would
#          exceed the configured risk). Crypto sizing unchanged.
# 2.30.0 - Strategy-specific cooldown/active-trade; dual portfolio balances.
# 2.29.1 - Strategy switch control: refresh flags before each analysis cycle;
#          dashboard verifies bot_status write persistence.
# 2.29.0 - Stage F10: strategy_version on auto_trades + resume recovery.
# 2.28.0 - Stage F9: strategy-aware Telegram (signals/captions/reports).
# 2.27.0 - Stage F8: normalized signal contract; mandatory strategy_version;
#          core level validation before shared emit.
# 2.26.0 - Stage F7: shared scanner executes V2 then V3 independently
#          in one loop; isolated try/except; V3 still OFF by default.
# 2.25.0 - Stage F6: shared OHLC cache for V3 4h/1h/15m/5m pipeline;
#          get_candles reuses cache; V3 bundle failure isolated from V2.
#          V3 remains OFF via is_strategy_enabled. No strategy logic change.
# 2.24.0 - Stage F5: persistent strategy control on bot_status
#          (strategy_v2_enabled / strategy_v3_enabled). Defaults
#          V2=ON V3=OFF. is_strategy_enabled(); fail-safe never
#          enables V3 on read error. ENABLE_V3 constant removed.
# 2.23.0 - Stage F4: strategy-aware last_signals (pair_TF_strategy);
#          is_duplicate/store_last_signal take strategy_version.
#          Pair cooldown + active-trade remain pair-wide (V2 safety).
#          ENABLE_V3 remains False. No dual open risk auto-allow.
# 2.22.0 - Stage F3: connect smc_analysis_v3 as second engine behind
#          ENABLE_V3=False (default OFF). Thin adapter fetches 4h/1h/15m/5m
#          and calls analyze_v3; V2 path unchanged. V3 signal timeframe="5m".
# 2.21.0 - Stage F2: shared 5m candle support (Kraken + TwelveData maps)
#          for future V3 use only — V3 not connected. db_insert_signal now
#          writes strategy_version (V2 path passes "V2") so new signals are
#          never NULL. V2 analyze_candles path and Auto Bot unchanged.
# 2.20.0 - Forex Auto Bot: when the risk-based lot floors below the
#          broker min_volume (0.01), use 0.01 instead of skipping — as
#          long as the account balance can cover the dollar risk of
#          that minimum lot. Still respects volume_step and max_volume.
#          Crypto sizing unchanged; SmartFX Entry/SL/TP still pass-through.
# 2.39.4 - Gold V2 SIGNAL mapping safeguard: db_insert_signal forces
#          strategy_variant=GOLD_SCALPING for XAU V2 when variant missing.
# 2.39.3 - ALCR Telegram fully disabled again (research mode). Strategy
#          logic, research log, dashboard DB path kept; no channel/private.
# 2.39.2 - ALCR Telegram restored: public channel signals + public result/expiry
#          cards. Private chat stays silent for ALCR. News filter kept.
# 2.39.1 - ALCR research-trade expiry aligned to 12h (same as V2/V3).
# 2.39.0 - ALCR dashboard connection: qualifying SIGNAL rows write to the
#          main signals table with strategy_version=ALCR, get sequential IDs,
#          open_trade monitoring, optional AutoBot. Public channel Telegram
#          restored for ALCR (no private chat). Research log unchanged.
#
# 2.38.0 - Added ALCR v1 research strategy as an isolated third strategy.
#          ALCR uses the shared get_candles()/OHLC cache, writes research to
#          alcr_research_log; qualifying SIGNAL rows also enter the dashboard
#          signals table (no Telegram). AutoBot optional.
#          pipeline, and has its own persistent ON/OFF switch. News Engine
#          High Impact alerts now use the public channel callback instead of
#          the private Telegram chat.
# 2.37.0 - New news engine: replaced deleted news_engine.py with a full
#          SmartFS Forex Calendar Service integration. Reuses news_filter.py
#          (High Impact only, 30 min before / 15 min after). Blocks NEW
#          signals only via emit_signal_from_result. Own heartbeat on
#          news_engine_state, upcoming + protection-ended graphic cards
#          to private Telegram, activity_log events. Fail-safe blocks
#          when calendar data is unavailable. V2/V3 strategy logic,
#          scan cadence, and signal/result/expiry behavior unchanged.
# 2.42.11 - Cleanup Step 4: remove ALCR from live strategy switches and new-signal contracts.
#           Preserve historical ALCR table/schema and read-side compatibility; no data is deleted.
# 2.50.3 - Preserve Engine B's actual paper exit price/reason in Signal History and
#          AutoBot P&L, including reversal/time-limit/breakeven closes; keep 2.50.2
#          scanner progress, separate V3 AutoBot settings, and close-before-open linkage.
# 2.50.2 - Engine B writes real setup-gate progress to scanner/activity diagnostics,
#          adds safe V3 AutoBot settings columns (still opt-in), and closes reversal
#          signals before opening the next one so History/AutoBot IDs stay aligned.
# 2.50.1 - Fully disable news engine startup and watchdog alerts at user's request;
#          keep signal delivery and scanner-status fixes from 2.50.0.
# 2.55.0 - Daily 24h group recap + public recap/outlook + Sunday public performance card; news engine untouched.
VERSION = "2.56.0"  # Defensive Forex candle checks + issue lifecycle recovery
# 2.44.0 - Reconnect original multi-market V2 through smc_analysis.py; exclude
#          Gold from new V2 scanning, use persistent dashboard switch, log scan
#          rejections, and apply 15m/24h + 1h/48h trade-tracking windows. Public
#          Telegram remains disabled during validation.
# 2.42.18 - Cleanup Step 11: decouple V3 dashboard signal creation from public Telegram.
#           Send new signal notifications privately; Telegram delivery failure does not
#           prevent database/dashboard history, monitoring, or auto-trade processing.
# 2.42.17 - Cleanup Step 10: enforce V3-only policy at new auto-trade creation.
#           Retired V2 auto-trade settings remain stored for compatibility, but
#           cannot create new automated positions. Existing trades are untouched.
# 2.42.16 - Cleanup Step 9: fail closed in the shared signal-emission boundary.
#           New live signals may be emitted by V3 only; V2/ALCR history and
#           legacy trade-management/formatting compatibility remain untouched.
# 2.42.15 - Cleanup Step 8: clarify legacy Gold trade-management compatibility.
#           Remove the unused V2_SIGNAL_TIMEFRAME constant after verifying no references.
#           Keep helpers required to manage already-open GOLD_SCALPING trades; no strategy logic changed.
# 2.42.14 - Cleanup Step 7: correct stale runtime comments/log wording after retiring V2/ALCR signal generation.
#           No strategy, database, market-data, or trade-management behavior changed.
# 2.42.13 - Cleanup Step 6: remove V2 from live strategy-switch loading.
#          V3 remains independently controlled; V2 DB column is left in place
#          for compatibility and historical records/trade management.
# 2.42.12 - Cleanup Step 5: remove Gold V2 signal-generation implementation
#          and smc_analysis_v2 import. Keep Gold trade-management helpers,
#          shared market data, and historical V2 compatibility intact.

# 2.42.10 - Cleanup Step 3: remove the ALCR Python adapter, analysis, and research-trade runtime implementation.
#           Retain historical ALCR tables/schema and compatibility references; no data is deleted.
# 2.42.9 - Cleanup Step 2: disconnect Gold V2 from the shared live scanner.
#          Keep V2 definitions and historical/trade-management compatibility
#          temporarily; V3 and shared market-data infrastructure are unchanged.
# 2.42.8 - Cleanup Step 1: remove ALCR from the active scanner and background
#          trade-monitor loop. ALCR definitions and historical-data handling
#          remain temporarily for a later, separately tested cleanup step.
# 2.42.5 - Strategy-specific post-entry tracking: V3 receives 24 hours, V2
#          remains at 12 hours, and ALCR research expiry stays independent.
# 2.40.0 - Production market universe narrowed to EUR/USD, BTCUSDT, XAU/USD, GBP/JPY.
#          V2 production = Gold (XAU/USD) only. V3 production = EUR/USD, GBP/JPY, BTCUSDT.
#          Shared OHLC cache remains the single market-data owner; no 5-minute API hammer.
#          Research (ALCR) stays isolated and does not control production timing.
# 2.40.1 - Removed fixed 1200s FOREX_SCAN_INTERVAL gate. Forex production scans are
#          cache-TTL + rate-limit driven via get_candles / twelvedata_rate_limit.
# 2.40.2 - Timeframe-aware OHLC TTLs (4h/1h/15m/5m/1m) for <800 Twelve Data credits/day;
#          in-flight dedupe lock on get_candles; sparse [DATA-SCHEDULER] refresh logs.
# 2.41.0 - Gold V2 repair deployment batch: V2 keeps the shared Twelve Data
#          cache/rate-limit layer unchanged, but its 1M entry path now uses
#          a controlled 10-minute freshness/refresh window. This prevents V2
#          from evaluating a 15-minute-old 1M snapshot while keeping the
#          theoretical forex budget at about 780 Twelve Data calls/day with
#          the current production universe.
# 2.42.1 - V3 freshness bugfix: support Kraken Unix-epoch candle timestamps
#          so BTCUSDT 4H/1H/15M/5M snapshots can be aged correctly.
# 2.42.2 - V3 1H freshness repair: controlled 60-minute 1H refresh slot
#          keeps BTC/forex 1H structure inside the existing hourly data budget.
# 2.42.4 - ALCR V1.2 closed-candle selection + ALCR-only research expiry. use the repaired ALCR version, preserve
#          BTCUSDT naming, pass real UTC now for ALCR freshness, and keep ALCR
#          on the shared get_candles()/OHLC cache without changing V2/V3 timing.
# 2.42.0 - V3 data-freshness repair: strategy-aware 5M/15M snapshot checks
#          with controlled refresh slots, while preserving the shared cache,
#          60-second scanner cadence, V2 Gold path, and ~780/day budget.
# 2.43.1 - Step 1 cleanup: remove dead trend helper, strategy-specific expiry
#          branches, and retired Gold-only trade-management runtime after verifying
#          no legacy production signal rows remain open. Keep historical strategy
#          tags for DB compatibility and preserve shared AutoBot/trade lifecycle,
#          OHLC cache, request dedupe, and Twelve Data request-budget controls.
BOT_NAME = "SmartFX Signal Bot"
PUBLIC_MODE = True  # Public Telegram signal publishing restored at user request.

# ==========================================================
# LEGACY RECORD NORMALIZATION
# ==========================================================
def _normalize_strategy_version(strategy_version):
    """Normalize stored legacy tags without enabling any retired engine."""
    value = str(strategy_version or "").strip().upper()
    if value in ("V2", "2"):
        return "V2"
    if value in ("V3", "3"):
        return "V3"
    if value == "ALCR" or value.startswith("ALCR_V1"):
        return "ALCR"
    return value or None


def _pair_stat_key(pair, strategy_version="CORE"):
    """Use one pair-level stats bucket; retired tags are not exposed as labels."""
    return str(pair)


def _daily_bucket(strategy_version="CORE"):
    key = _normalize_strategy_version(strategy_version) or "CORE"
    if key not in daily_stats:
        daily_stats[key] = _empty_daily_bucket()
    return daily_stats[key]


def _global_bucket(strategy_version="CORE"):
    key = _normalize_strategy_version(strategy_version) or "CORE"
    if key not in global_stats:
        global_stats[key] = _empty_global_bucket()
    return global_stats[key]


def _record_signal_stats(pair, direction, market_type, timeframe, strategy_version="CORE"):
    key = _normalize_strategy_version(strategy_version) or "CORE"
    with state_lock:
        daily = _daily_bucket(key)
        overall = _global_bucket(key)
        overall["signals_sent"] += 1
        daily["signals"] += 1
        daily["timeframe_counts"][timeframe] = daily["timeframe_counts"].get(timeframe, 0) + 1
        if direction and "BUY" in str(direction).upper():
            daily["buy_count"] += 1
        else:
            daily["sell_count"] += 1
        if market_type == "crypto":
            overall["crypto_signals"] += 1
            daily["crypto_signals"] += 1
        else:
            overall["forex_signals"] += 1
            daily["forex_signals"] += 1
        pair_key = _pair_stat_key(pair, key)
        stats = pair_stats.setdefault(pair_key, {"signals": 0, "wins": 0, "losses": 0, "expired": 0})
        stats["signals"] += 1


def _record_outcome_stats(pair, outcome, strategy_version="CORE"):
    key = _normalize_strategy_version(strategy_version) or "CORE"
    with state_lock:
        daily = _daily_bucket(key)
        overall = _global_bucket(key)
        if outcome == "WIN":
            daily["wins"] += 1
            overall["wins"] += 1
        elif outcome == "LOSS":
            daily["losses"] += 1
            overall["losses"] += 1
        elif outcome == "EXPIRED":
            daily["expired"] += 1
            overall["expired"] += 1
        pair_key = _pair_stat_key(pair, key)
        stats = pair_stats.setdefault(pair_key, {"signals": 0, "wins": 0, "losses": 0, "expired": 0})
        if outcome in ("WIN", "LOSS", "EXPIRED"):
            field = outcome.lower() + ("s" if outcome != "EXPIRED" else "")
            stats[field] = stats.get(field, 0) + 1


# ==========================================================
# CONFIG
# ==========================================================

TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN")
TELEGRAM_PUBLIC_CHANNEL_ID = os.environ.get("TELEGRAM_PUBLIC_CHANNEL_ID")
TELEGRAM_SIGNALS_GROUP_ID = os.environ.get("TELEGRAM_SIGNALS_GROUP_ID", "-1003579394687")
# Falls back to your personal Telegram user ID if the env var isn't set,
# so bot health / stats / daily summaries always reach you privately
# and never end up in the public channel.
TELEGRAM_PRIVATE_USER_ID = os.environ.get("TELEGRAM_PRIVATE_USER_ID", "8662582348")
# Gold is private by default while its strategy is being redesigned. Set to true later to publish Gold lifecycle messages in SmartFXVIP.
GOLD_GROUP_PUBLISH_ENABLED = os.environ.get("GOLD_GROUP_PUBLISH_ENABLED", "false").strip().lower() in {"1", "true", "yes", "on"}
TWELVEDATA_API_KEY = os.environ.get("TWELVEDATA_API_KEY")
DATABASE_URL = os.environ.get("DATABASE_URL")

# Web push (browser notifications) - VAPID identifies this app to push
# services (Chrome/Firefox/etc). The private key must stay a secret env
# var; the public key is safe to also live in dashboard.html since
# browsers are meant to see it.
VAPID_PRIVATE_KEY = os.environ.get("VAPID_PRIVATE_KEY")
VAPID_PUBLIC_KEY = "BMJesWLDIi3yXX-s0cj5nM7VIlwBZvpyHwaJuxNTLfBrbQCAGiiw-krYs5Z4Vykov_a-p8-Hg3W4tA_Ao7vpjIo"
VAPID_CLAIMS_EMAIL = os.environ.get("VAPID_CLAIMS_EMAIL", "mailto:admin@smartfx.app")

TELEGRAM_API_URL = "https://api.telegram.org/bot{token}/sendMessage"
TELEGRAM_API_PHOTO_URL = "https://api.telegram.org/bot{token}/sendPhoto"

REQUEST_TIMEOUT = 10

# Active original LV2 scanner universe: BTCUSDT, EUR/USD, GBP/JPY.
# Gold remains excluded from LV2 and belongs to the separate Gold-only strategy.
CRYPTO_PAIRS = ["BTCUSDT"]
FOREX_PAIRS = ["EUR/USD", "GBP/JPY"]

# Kraken uses different symbols than Binance. We keep the friendly names
# above (for messages/stats/dedupe keys) and map them to Kraken's symbols
# only when calling Kraken's API.
CRYPTO_SYMBOL_MAP = {
    "BTCUSDT": "XBTUSD",
    "ETHUSDT": "ETHUSD",
    "SOLUSDT": "SOLUSD",
}

TREND_TIMEFRAME = "4h"
ENTRY_TIMEFRAMES = ["1h", "15m"]

# Kraken OHLC "interval" is in minutes.
KRAKEN_INTERVAL_MAP = {"4h": 240, "1h": 60, "15m": 15, "5m": 5, "1m": 1}
TWELVEDATA_INTERVAL_MAP = {"4h": "4h", "1h": "1h", "15m": "15min", "5m": "5min", "1m": "1min"}

# Duration (in minutes) each entry-timeframe candle spans - used when
# resolving same-candle SL/TP1 ambiguity, to know how wide a window of
# 1-minute candles to check.
TIMEFRAME_MINUTES = {"1h": 60, "15m": 15, "5m": 5, "1m": 1}

ANALYSIS_LOOP_SECONDS = 60       # full scan every 1 minute (was 5 minutes)
TRADE_MONITOR_SECONDS = 20       # check active trades every 20 seconds (was 1 minute)
SUMMARY_CHECK_SECONDS = 30       # check clock every 30 seconds
TREND_CACHE_SECONDS = 3600       # reuse the 4H trend for 1 hour instead of refetching every scan
# Shared timeframe-aware OHLC cache TTLs. Any connected strategy and trade monitor
# must use get_candles() so concurrent callers share requests and API-credit controls.
# Forex requests are rate-limited and paced; crypto BTC data uses Kraken.
OHLC_CACHE_SECONDS = {
    "4h": 14400,  # ~4 hours — one refresh per 4H bar
    "1h": 3600,   # ~1 hour  — one refresh per 1H bar
    "15m": 900,   # ~15 min  — one refresh per 15M bar
    "5m": 900,    # shared cached snapshot TTL
    "1m": 900,    # shared cached snapshot TTL
}

PAIR_COOLDOWN_SECONDS = 1800     # minimum gap between ANY two signals for the same pair (30 minutes)
# Maximum trade tracking windows requested for the original V2 entry timeframes.
# SL/TP can still resolve a trade earlier. After TP1, tracking continues for
# TP2/TP3 until this same timeframe-specific deadline.
TRADE_TRACKING_MAX_SECONDS = 48 * 3600
SIGNAL_EXPIRY_SECONDS = {
    "15m": 24 * 3600,
    "1h": 48 * 3600,
    # Compatibility for legacy records outside the current V2 timeframe set.
    "1m": 12 * 3600,
    "5m": 12 * 3600,
}


def get_trade_expiry_seconds(trade):
    """Return the timeframe-specific tracking deadline for a live or resumed trade."""
    return SIGNAL_EXPIRY_SECONDS.get(
        str(trade.get("timeframe") or ""),
        TRADE_TRACKING_MAX_SECONDS,
    )

# How much extra (read-only, non-authoritative) time to keep watching
# an already-expired signal, purely to log whether it would have hit
# TP1/SL if we'd kept waiting. Does not affect the real WIN/LOSS/
# EXPIRED result, which is already final by the time this runs.
EXPIRY_FOLLOWUP_WINDOW_HOURS = 48

# TwelveData's free plan allows only 8 API calls/minute AND 800/day.
# These settings are sized so forex stays comfortably under 800/day
# even with active trades open all day:
# Twelve Data budget (Basic ~8 credits/min, ~800/day). Scheduling is NOT a
# fixed 20-minute global gate. Production forex is driven by:
#   1) ANALYSIS_LOOP calling run_forex_analysis when the market is open
#   2) get_candles() + OHLC_CACHE_SECONDS (per-timeframe TTL) — API only on miss
#   3) twelvedata_rate_limit() hard cap at 8 calls/minute
#   4) FOREX_PAIR_DELAY / FOREX_INNER_CALL_DELAY to avoid burst collisions
# Steady-state with 3 forex pairs (EUR/USD, XAU/USD, GBP/JPY) and cache TTLs
# stays well under 800/day; cold-start is paced by the rate limiter + delays.
# Do NOT reintroduce a fixed 1200s "scan only every 20 min" gate.

# How long forex_scan_heartbeat can go without updating (while forex is open)
# before the watchdog alerts. With cache-driven scans, a full pass should
# complete every analysis cycle (~1 min + pair delays). 15 minutes is enough
# margin for slow cycles without waiting half an hour to notice a stall.
FOREX_SCAN_STALL_SECONDS = 15 * 60

# News Engine writes its own heartbeat every 5 minutes (see
# news_engine.py's NEWS_ENGINE_LOOP_SECONDS) - allow a few missed
# cycles before alerting, same margin-of-safety reasoning as the
# other stall thresholds above.
NEWS_ENGINE_STALL_SECONDS = 20 * 60
FOREX_PAIR_DELAY_SECONDS = 3        # delay between forex pairs so Twelve Data calls aren't bursty
FOREX_INNER_CALL_DELAY_SECONDS = 2  # delay between TF fetches within one pair on cache miss
FOREX_PRICE_CACHE_SECONDS = 300     # monitoring may reuse recent scan prices briefly

CANDLE_LIMIT = 300

RISK_DISCLAIMER = "⚠️ Risk only 1-2% of your account on any single trade. Trade with discipline."


# ==========================================================
# LOGGING
# ==========================================================

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[logging.StreamHandler()],
)
logger = logging.getLogger("SmartFX")


# ==========================================================
# IN-MEMORY STATE
# ==========================================================

last_signals = {}      # key: "PAIR_TF_STRATEGY" -> "BUY" | "SELL" (F4 strategy-aware)
last_pair_signal_time = {}   # key: pair -> unix timestamp of last signal sent (any timeframe)
active_trades = {}     # key: trade_id -> trade dict
pair_stats = {}        # key: "PAIR_STRATEGY" -> counters
trend_cache = {}       # key: "PAIR_MARKETTYPE" -> {"trend": str, "fetched_at": float}
forex_price_cache = {} # key: pair -> {"price": float, "fetched_at": float}
forex_price_inflight = {}  # key: pair -> shared in-flight price refresh state
forex_price_inflight_lock = threading.Lock()
forex_candle_cache = {} # key: "PAIR_TIMEFRAME" -> list of recent candles (for high/low-based monitoring)
ohlc_cache = {}  # Stage F6: key "PAIR_TF_MARKET" -> {"candles": list, "fetched_at": float}
ohlc_inflight = {}  # key -> threading.Event; prevents duplicate concurrent Twelve Data fetches
ohlc_inflight_lock = threading.Lock()

last_forex_scan_time = 0.0  # unix timestamp of the last time forex pairs were actually scanned
signal_id_counter = 0  # incrementing unique ID given to every signal sent
loop_heartbeats = {}   # key: loop name -> unix timestamp it last completed an iteration

# Separate from loop_heartbeats["analysis"]: that heartbeat updates once
# per analysis_loop iteration regardless of whether forex actually did
# anything that cycle, so a forex-only stall (run_forex_analysis
# silently doing nothing every cycle while crypto keeps succeeding)
# never shows up there - crypto's success masks it completely. This
# heartbeat only updates when run_forex_analysis actually finishes
# scanning all FOREX_PAIRS, so a real forex stall can be caught even
# while the general analysis loop looks perfectly healthy.
forex_scan_heartbeat = 0.0

def _empty_daily_bucket():
    return {
        "signals": 0, "buy_count": 0, "sell_count": 0,
        "wins": 0, "losses": 0, "expired": 0,
        "crypto_signals": 0, "forex_signals": 0,
        "timeframe_counts": {"15m": 0, "1h": 0, "5m": 0},
    }

def _empty_global_bucket():
    return {
        "signals_sent": 0, "crypto_signals": 0, "forex_signals": 0,
        "wins": 0, "losses": 0, "expired": 0, "errors": 0,
    }

# Stats buckets are created on demand for legacy records or a connected strategy.
daily_stats = {"CORE": _empty_daily_bucket()}
global_stats = {"CORE": _empty_global_bucket()}
_ops_errors = 0

state_lock = threading.Lock()

_threads_started = False


# ==========================================================
# STARTUP CHECKS
# ==========================================================

def check_env():
    missing = []
    for name, value in [
        ("TELEGRAM_BOT_TOKEN", TELEGRAM_BOT_TOKEN),
        ("TELEGRAM_PRIVATE_USER_ID", TELEGRAM_PRIVATE_USER_ID),
        ("TWELVEDATA_API_KEY", TWELVEDATA_API_KEY),
    ]:
        if not value:
            missing.append(name)

    if missing:
        logger.warning(
            "Missing environment variables: %s. Related features will fail until they are set.",
            ", ".join(missing),
        )


# ==========================================================
# TELEGRAM
# ==========================================================

def send_telegram_message(chat_id, text):
    if not TELEGRAM_BOT_TOKEN or not chat_id:
        log_error("Telegram send skipped: missing bot token or chat id.")
        return False

    url = TELEGRAM_API_URL.format(token=TELEGRAM_BOT_TOKEN)
    payload = {
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "Markdown",
    }

    last_exception = None

    for attempt in range(2):  # 1 retry
        try:
            resp = requests.post(url, json=payload, timeout=REQUEST_TIMEOUT)
            if resp.status_code != 200:
                if attempt == 0:
                    time.sleep(2)
                    continue
                log_error(f"Telegram error {resp.status_code}: {resp.text}")
                return False
            return True

        except Exception as e:
            last_exception = e
            if attempt == 0:
                time.sleep(2)

    log_error(f"Telegram send failed after retry: {last_exception}")
    return False


def send_telegram_photo(chat_id, image_bytes, caption=None):
    if not TELEGRAM_BOT_TOKEN or not chat_id:
        log_error("Telegram photo send skipped: missing bot token or chat id.")
        return False

    url = TELEGRAM_API_PHOTO_URL.format(token=TELEGRAM_BOT_TOKEN)
    files = {"photo": ("result.png", image_bytes, "image/png")}
    data = {"chat_id": chat_id}

    if caption:
        data["caption"] = caption
        data["parse_mode"] = "Markdown"

    last_exception = None

    for attempt in range(2):  # 1 retry
        try:
            resp = requests.post(url, data=data, files=files, timeout=REQUEST_TIMEOUT)
            if resp.status_code != 200:
                if attempt == 0:
                    time.sleep(2)
                    continue
                log_error(f"Telegram photo error {resp.status_code}: {resp.text}")
                return False
            return True

        except Exception as e:
            last_exception = e
            if attempt == 0:
                time.sleep(2)

    log_error(f"Telegram photo send failed after retry: {last_exception}")
    return False


# Robot mascot assets live in a dedicated folder, not embedded in
# source - this is deliberate: the artwork can be swapped out later
# (a redesign, a different pose, etc.) without touching any code here.
ASSETS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets")

_mascot_cache = {}


def load_mascot(outcome):
    """
    Loads the WIN or LOSS mascot image from the assets folder, based
    on the exact same `outcome` value already used everywhere else in
    generate_result_card() - this is not a second win/loss system,
    just a filename lookup keyed off the existing result.

    Checks assets/<file> first (the intended location), then falls
    back to the repo root (where these two files actually ended up
    on the first deploy) - so it works with what's already live
    without needing another git push just to move two files.

    Returns an RGBA PIL Image, or None if neither location has the
    file or it's unreadable - callers must treat None as "skip the
    mascot, render the card exactly as before", never as an error to
    surface to the user. Results are cached in memory since the same
    two files are reused for every card - avoids re-reading disk on
    every trade.
    """
    filename = "smartfx_win.png" if outcome == "WIN" else "smartfx_loss.png"

    if filename in _mascot_cache:
        return _mascot_cache[filename]

    repo_root = os.path.dirname(os.path.abspath(__file__))
    candidate_paths = [
        os.path.join(ASSETS_DIR, filename),   # intended: assets/<file>
        os.path.join(repo_root, filename),     # fallback: repo root
    ]

    for path in candidate_paths:
        try:
            mascot = Image.open(path).convert("RGBA")
            _mascot_cache[filename] = mascot
            return mascot
        except Exception:
            continue

    log_error(f"Could not load mascot asset '{filename}' from assets/ or repo root")
    _mascot_cache[filename] = None
    return None


def _card_font(size, bold=False):
    path = (
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf" if bold
        else "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"
    )
    try:
        return ImageFont.truetype(path, size)
    except Exception:
        return ImageFont.load_default()


def _card_glow_border(img, color, radius=36, thickness=3, glow_blur=18, glow_alpha=140):
    """Soft glow behind a crisp border, simulating a neon outline
    without needing a real glow-capable renderer."""
    glow_layer = Image.new("RGBA", img.size, (0, 0, 0, 0))
    gd = ImageDraw.Draw(glow_layer)
    gd.rounded_rectangle([10, 10, img.size[0] - 11, img.size[1] - 11],
                          radius=radius, outline=color + (glow_alpha,), width=10)
    glow_layer = glow_layer.filter(ImageFilter.GaussianBlur(glow_blur))
    img.alpha_composite(glow_layer)

    crisp = ImageDraw.Draw(img)
    crisp.rounded_rectangle([10, 10, img.size[0] - 11, img.size[1] - 11],
                             radius=radius, outline=color + (255,), width=thickness)


def _card_glow_text(img, draw, pos, text, font, fill, glow_color, blur=10, glow_alpha=180):
    """Text with a soft colored glow behind it - fakes the neon-heading
    look from the reference design."""
    glow_layer = Image.new("RGBA", img.size, (0, 0, 0, 0))
    gd = ImageDraw.Draw(glow_layer)
    gd.text(pos, text, font=font, fill=glow_color + (glow_alpha,))
    glow_layer = glow_layer.filter(ImageFilter.GaussianBlur(blur))
    img.alpha_composite(glow_layer)
    draw.text(pos, text, font=font, fill=fill)


# ---- Custom vector icons, deliberately NOT emoji - the server's font
# has no emoji glyphs (confirmed separately: they render as empty
# boxes), so every icon here is drawn from lines/circles/polygons,
# which renders identically regardless of what fonts exist on the
# host. ----

def _icon_badge(draw, cx, cy, r, color):
    draw.ellipse([cx - r, cy - r, cx + r, cy + r], outline=color + (255,), width=3)


def _icon_checkmark(draw, cx, cy, r, color):
    _icon_badge(draw, cx, cy, r, color)
    draw.line([cx - r * 0.45, cy, cx - r * 0.1, cy + r * 0.4], fill=color + (255,), width=5)
    draw.line([cx - r * 0.1, cy + r * 0.4, cx + r * 0.5, cy - r * 0.35], fill=color + (255,), width=5)


def _icon_warning(draw, cx, cy, r, color):
    pts = [(cx, cy - r), (cx - r * 0.95, cy + r * 0.8), (cx + r * 0.95, cy + r * 0.8)]
    draw.polygon(pts, outline=color + (255,), width=3)
    draw.line([cx, cy - r * 0.3, cx, cy + r * 0.15], fill=color + (255,), width=4)
    draw.ellipse([cx - 2.5, cy + r * 0.4, cx + 2.5, cy + r * 0.45 + 5], fill=color + (255,))


def _icon_coin(draw, cx, cy, r, color, font_small):
    _icon_badge(draw, cx, cy, r, color)
    draw.text((cx, cy), "$", font=font_small, fill=color + (255,), anchor="mm")


def _icon_target(draw, cx, cy, r, color):
    _icon_badge(draw, cx, cy, r, color)
    draw.ellipse([cx - r * 0.55, cy - r * 0.55, cx + r * 0.55, cy + r * 0.55], outline=color + (255,), width=2)
    draw.ellipse([cx - r * 0.18, cy - r * 0.18, cx + r * 0.18, cy + r * 0.18], fill=color + (255,))


def _icon_clock(draw, cx, cy, r, color):
    _icon_badge(draw, cx, cy, r, color)
    draw.line([cx, cy, cx, cy - r * 0.5], fill=color + (255,), width=3)
    draw.line([cx, cy, cx + r * 0.35, cy + r * 0.15], fill=color + (255,), width=3)


def _icon_link(draw, cx, cy, r, color):
    draw.rounded_rectangle([cx - r * 0.9, cy - r * 0.35, cx + r * 0.1, cy + r * 0.35],
                            radius=int(r * 0.35), outline=color + (255,), width=3)
    draw.rounded_rectangle([cx - r * 0.1, cy - r * 0.35, cx + r * 0.9, cy + r * 0.35],
                            radius=int(r * 0.35), outline=color + (255,), width=3)


def _icon_arrow(draw, cx, cy, r, color, up=True):
    if up:
        pts = [(cx, cy - r), (cx - r * 0.6, cy + r * 0.4), (cx + r * 0.6, cy + r * 0.4)]
    else:
        pts = [(cx, cy + r), (cx - r * 0.6, cy - r * 0.4), (cx + r * 0.6, cy - r * 0.4)]
    draw.polygon(pts, fill=color + (255,))


def _icon_trophy(draw, cx, cy, r, color):
    bowl = [
        (cx - r * 0.55, cy - r * 0.6), (cx + r * 0.55, cy - r * 0.6),
        (cx + r * 0.25, cy + r * 0.15), (cx - r * 0.25, cy + r * 0.15),
    ]
    draw.polygon(bowl, outline=color + (255,), width=3)
    draw.line([cx, cy + r * 0.15, cx, cy + r * 0.45], fill=color + (255,), width=3)
    draw.line([cx - r * 0.35, cy + r * 0.5, cx + r * 0.35, cy + r * 0.5], fill=color + (255,), width=3)


def _icon_shield(draw, cx, cy, r, color):
    pts = [(cx, cy - r), (cx + r * 0.8, cy - r * 0.5), (cx + r * 0.8, cy + r * 0.2),
           (cx, cy + r), (cx - r * 0.8, cy + r * 0.2), (cx - r * 0.8, cy - r * 0.5)]
    draw.polygon(pts, outline=color + (255,), width=3)


def _draw_candlestick_bg(img, x0, y0, x1, y1, color, rng, count=9):
    layer = Image.new("RGBA", img.size, (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    step = (x1 - x0) / count
    for i in range(count):
        cx = x0 + step * i + step / 2
        h = rng.uniform(0.25, 1.0) * (y1 - y0)
        top = rng.uniform(y0, y1 - h)
        w = step * 0.4
        alpha = rng.randint(30, 60)
        d.rectangle([cx - w / 2, top, cx + w / 2, top + h], fill=color + (alpha,))
        d.line([cx, top - 12, cx, top + h + 12], fill=color + (alpha,), width=2)
    img.alpha_composite(layer)


def _draw_confetti(img, x0, y0, x1, y1, colors, rng, density):
    layer = Image.new("RGBA", img.size, (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    for _ in range(density):
        x, y = rng.uniform(x0, x1), rng.uniform(y0, y1)
        c = rng.choice(colors)
        size = rng.uniform(4, 10)
        if rng.random() < 0.5:
            d.rectangle([x, y, x + size, y + size * 0.4], fill=c + (rng.randint(160, 230),))
        else:
            d.ellipse([x, y, x + size * 0.6, y + size * 0.6], fill=c + (rng.randint(160, 230),))
    img.alpha_composite(layer)


def _draw_falling_shards(img, x0, y0, x1, y1, color, rng, density):
    layer = Image.new("RGBA", img.size, (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    for _ in range(density):
        x, y = rng.uniform(x0, x1), rng.uniform(y0, y1)
        length = rng.uniform(14, 30)
        angle = rng.uniform(60, 80)
        dx = length * math.cos(math.radians(angle))
        dy = length * math.sin(math.radians(angle))
        d.line([x, y, x + dx, y + dy], fill=color + (rng.randint(90, 160),), width=2)
    img.alpha_composite(layer)



def _strategy_tag_from_trade(trade):
    """No retired strategy labels are shown in user-facing result messages."""
    return ""


def _icon_link(draw, cx, cy, r, color):
    c = color if (isinstance(color, tuple) and len(color) >= 4) else tuple(list(color)[:3]) + (255,)
    draw.ellipse([cx - r, cy - r, cx + r, cy + r], outline=c, width=2)


def _draw_instrument_badge(draw, cx, cy, r, pair, accent=None):
    """Local vector instrument badge — no external assets."""
    p = str(pair or "").upper().replace(" ", "")
    fill, ring, label = (40, 40, 40, 255), (180, 180, 180, 255), "?"
    if "BTC" in p:
        fill, ring, label = (247, 147, 26, 255), (255, 200, 80, 255), "B"
    elif "ETH" in p:
        fill, ring, label = (98, 126, 234, 255), (160, 180, 255, 255), "E"
    elif "SOL" in p:
        fill, ring, label = (0, 200, 180, 255), (120, 255, 230, 255), "S"
    elif "XAU" in p or "GOLD" in p:
        fill, ring, label = (212, 175, 55, 255), (255, 220, 120, 255), "Au"
    elif "EUR" in p or "GBP" in p or "JPY" in p or "/" in str(pair or ""):
        fill, ring, label = (50, 90, 140, 255), (140, 180, 220, 255), "FX"
    draw.ellipse([cx - r, cy - r, cx + r, cy + r], fill=fill, outline=ring, width=2)
    draw.text((cx, cy), label, font=_card_font(18 if len(label) < 2 else 14, bold=True),
              fill=(255, 255, 255, 255), anchor="mm")


def generate_result_card(trade, outcome, final_tp_label=None):
    """
    Generates the branded result card for a finished trade - only
    called for genuinely final outcomes (a LOSS, or a full TP3 win).
    Uses PIL directly (no external image APIs, no extra network calls).

    Redesigned layout (v2) - same function signature and same return
    type (a PNG bytes buffer) as before, so send_result_card() and
    every other caller needs zero changes. WIN/LOSS determination
    itself is untouched: this function only ever reads the `outcome`
    and `final_tp_label` it's given, never decides them.
    """
    rng = random.Random()
    is_win = outcome == "WIN"

    W, H = 1000, 900
    accent = (60, 230, 130) if is_win else (235, 70, 80)
    # Deep pure black background — no green/red wash
    img = Image.new("RGBA", (W, H), (0, 0, 0, 255))
    for y in range(H):
        g = int(10 * (y / H))
        ImageDraw.Draw(img).line([(0, y), (W, y)], fill=(g, g, g, 255))

    # Neutral gray candles (not accent-colored wash)
    try:
        _draw_candlestick_bg(img, 640, 160, 960, 520, (90, 90, 90), rng, count=7)
    except Exception:
        pass

    draw = ImageDraw.Draw(img)
    signal_id = trade.get("signal_id", "N/A")

    # ---- Header ----
    _icon_badge(draw, 90, 95, 40, (70, 70, 70))
    draw.text((90, 95), "SFX", font=_card_font(22, bold=True), fill=(245, 245, 245, 255), anchor="mm")
    draw.text((150, 75), "SmartFX", font=_card_font(34, bold=True), fill=(240, 240, 240, 255))
    draw.text((150, 118), f"Signal #{signal_id}", font=_card_font(20), fill=(150, 150, 150, 255))

    # ---- Big heading with glow ----
    heading = "TRADE WON" if is_win else "STOP LOSS"
    heading_font = _card_font(64, bold=True)
    _card_glow_text(img, draw, (60, 190), heading, heading_font, accent + (255,), accent, blur=14, glow_alpha=160)

    icon_x = 60 + draw.textlength(heading, font=heading_font) + 45
    if is_win:
        _icon_checkmark(draw, icon_x, 222, 28, accent)
    else:
        _icon_warning(draw, icon_x, 222, 28, accent)

    sub = "TARGET REACHED" if is_win else "TRADE CLOSED"
    sub_font = _card_font(20, bold=True)
    draw.line([60, 280, 130, 280], fill=accent + (150,), width=2)
    draw.text((145, 268), sub, font=sub_font, fill=accent + (200,))
    sub_w = draw.textlength(sub, font=sub_font)
    draw.line([155 + sub_w, 280, 225 + sub_w, 280], fill=accent + (150,), width=2)

    # ---- Pair / direction / entry / target rows - all real trade
    # data, nothing hard-coded. ----
    row_y = 350
    _draw_instrument_badge(draw, 90, row_y, 26, trade.get("pair"))
    draw.text((135, row_y - 22), trade["pair"], font=_card_font(38, bold=True), fill=(245, 245, 245, 255))

    row_y = 415
    _icon_arrow(draw, 90, row_y, 14, (200, 200, 200), up=(trade["direction"] == "BUY"))
    dir_font = _card_font(24, bold=True)
    draw.text((120, row_y - 15), trade["direction"], font=dir_font, fill=(245, 245, 245, 255))
    dir_w = draw.textlength(trade["direction"], font=dir_font)
    draw.text((130 + dir_w, row_y - 15), f"| {trade['timeframe']}", font=_card_font(24), fill=(190, 190, 190, 255))

    row_y = 480
    _icon_coin(draw, 90, row_y, 22, accent, _card_font(16, bold=True))
    draw.text((130, row_y - 16), f"Entry: {trade['entry']}", font=_card_font(26), fill=(220, 220, 220, 255))

    row_y = 535
    _icon_target(draw, 90, row_y, 22, accent)
    if is_win:
        label_text = "Target Reached: "
        value_text = final_tp_label or "TP"
    else:
        label_text = "Stop Loss: "
        value_text = str(trade.get("sl", ""))
    label_font = _card_font(26)
    draw.text((130, row_y - 16), label_text, font=label_font, fill=(220, 220, 220, 255))
    label_w = draw.textlength(label_text, font=label_font)
    draw.text((130 + label_w, row_y - 16), value_text, font=_card_font(26, bold=True), fill=accent + (255,))

    # ---- Pill-shaped info bar ----
    pill_y0, pill_y1 = 610, 700
    draw.rounded_rectangle([60, pill_y0, W - 60, pill_y1], radius=24, outline=accent + (180,), width=2)

    col_w = (W - 120) / 3
    result_time = datetime.now().strftime("%-I:%M %p")
    cells = [
        ("target", f"Signal #{signal_id}"),
        ("clock", result_time),
        ("link", trade["pair"]),
    ]
    for i, (icon_name, text) in enumerate(cells):
        cx = 60 + col_w * i + 55
        cy = (pill_y0 + pill_y1) // 2
        if icon_name == "target":
            _icon_target(draw, cx, cy, 16, accent)
        elif icon_name == "clock":
            _icon_clock(draw, cx, cy, 16, accent)
        else:
            _icon_link(draw, cx, cy, 16, accent)
        draw.text((cx + 30, cy - 12), text, font=_card_font(20, bold=True), fill=(230, 230, 230, 255))
        if i < 2:
            x_div = 60 + col_w * (i + 1)
            draw.line([x_div, pill_y0 + 15, x_div, pill_y1 - 15], fill=(255, 255, 255, 40), width=1)

    # ---- Footer motivational bar ----
    foot_y0, foot_y1 = 730, 810
    draw.rounded_rectangle([60, foot_y0, W - 60, foot_y1], radius=20, outline=accent + (120,), width=2)

    if is_win:
        messages = {
            "TP1": "First target secured.\nKeep focused.",
            "TP2": "Momentum confirmed.\nStay disciplined.",
            "TP3": "Full target achieved.\nExcellent execution!",
        }
        msg = messages.get(final_tp_label, "Target reached.\nWell played.")
        _icon_trophy(draw, 100, (foot_y0 + foot_y1) // 2, 22, accent)
    else:
        # Fixed message, per spec - not randomized per loss.
        msg = "Loss accepted.\nDiscipline comes first."
        _icon_shield(draw, 100, (foot_y0 + foot_y1) // 2, 22, accent)

    lines = msg.split("\n")
    line_h = 26
    start_y = (foot_y0 + foot_y1) // 2 - (len(lines) * line_h) // 2
    for i, line in enumerate(lines):
        draw.text((135, start_y + i * line_h), line, font=_card_font(22, bold=True), fill=accent + (255,))

    # ---- Mascot ----
    # Reuses the exact same load_mascot(outcome) already in place -
    # same assets/-then-root-fallback lookup, same fail-safe (a
    # missing/broken file just means no mascot, never a crash).
    # Sized and positioned so it CANNOT reach the text column on the
    # left or down into the pill bar - verified against real text
    # widths during testing, not just eyeballed.
    try:
        mascot = load_mascot(outcome)
        if mascot is not None:
            target_h = 380
            ratio = target_h / mascot.height
            mascot = mascot.resize((int(mascot.width * ratio), target_h), Image.LANCZOS)

            alpha = mascot.getchannel("A").point(lambda a: int(a * 0.92))
            mascot.putalpha(alpha)

            mx = W - mascot.width - 30
            my = 175
            img.alpha_composite(mascot, (mx, my))

            if is_win:
                density = {"TP1": 16, "TP2": 28, "TP3": 44}.get(final_tp_label, 22)
                _draw_confetti(img, mx - 50, my - 15, mx + mascot.width + 35, my + mascot.height + 30,
                                [(60, 230, 130), (255, 210, 60), (255, 255, 255)], rng, density)
            else:
                _draw_falling_shards(img, mx - 35, my - 10, mx + mascot.width + 25, my + mascot.height + 15,
                                      accent, rng, 20)
    except Exception as e:
        log_error(f"Mascot rendering skipped for Signal #{signal_id}: {e}")

    # ---- Closing tagline ----
    tagline = "SmartFX  •  Risk · Plan · Grow"
    tagline_font = _card_font(16)
    tw = draw.textlength(tagline, font=tagline_font)
    draw.text((W - 60 - tw, H - 45), tagline, font=tagline_font, fill=(140, 140, 140, 200))

    _card_glow_border(img, accent)

    buffer = io.BytesIO()
    img.convert("RGB").save(buffer, format="PNG")
    buffer.seek(0)
    return buffer


def send_result_card(trade, outcome, final_tp_label=None):
    try:
        image_bytes = generate_result_card(trade, outcome, final_tp_label=final_tp_label)
    except Exception as e:
        log_error(f"Failed to generate result card for Signal #{trade.get('signal_id')}: {e}")
        return False
    caption = f"Signal #{trade.get('signal_id', 'N/A')} - {trade['pair']} {trade['direction']} — {outcome}"
    return send_trade_photo(trade, image_bytes, caption=caption)


def send_public_signal(text):
    if not PUBLIC_MODE:
        log_info("Public Telegram posting is disabled during strategy validation.")
        return False
    return send_telegram_message(TELEGRAM_PUBLIC_CHANNEL_ID, text)


def send_public_photo(image_bytes, caption=None):
    if not PUBLIC_MODE:
        log_info("Public Telegram photo posting is disabled during strategy validation.")
        return False
    return send_telegram_photo(TELEGRAM_PUBLIC_CHANNEL_ID, image_bytes, caption=caption)


def send_signal_group_message(text):
    """Send a trading signal or trade-lifecycle update to the signals group."""
    if not TELEGRAM_SIGNALS_GROUP_ID:
        log_error("Signals group delivery skipped: TELEGRAM_SIGNALS_GROUP_ID is missing.")
        return False
    return send_telegram_message(TELEGRAM_SIGNALS_GROUP_ID, text)


def send_signal_group_photo(image_bytes, caption=None):
    """Send a branded trade-result card to the signals group."""
    if not TELEGRAM_SIGNALS_GROUP_ID:
        log_error("Signals group photo delivery skipped: TELEGRAM_SIGNALS_GROUP_ID is missing.")
        return False
    return send_telegram_photo(TELEGRAM_SIGNALS_GROUP_ID, image_bytes, caption=caption)


def send_private_message(text):
    return send_telegram_message(TELEGRAM_PRIVATE_USER_ID, text)


def send_private_photo(image_bytes, caption=None):
    """Send a photo to the private Telegram chat (news alerts, etc.)."""
    return send_telegram_photo(TELEGRAM_PRIVATE_USER_ID, image_bytes, caption=caption)


def _is_gold_trade(trade=None, pair=None, strategy_variant=None, strategy_version=None):
    """Identify Gold trades without changing strategy generation or outcome logic."""
    trade = trade or {}
    pair_text = str(pair or trade.get("pair") or "").upper()
    variant_text = str(strategy_variant or trade.get("strategy_variant") or "").upper()
    version_text = str(strategy_version or trade.get("strategy_version") or "").upper()
    return ("XAU" in pair_text or "GOLD" in pair_text or
            "GOLD" in variant_text or "GOLD" in version_text)


def send_trade_message(trade, text):
    """Route Gold lifecycle messages privately until group publishing is enabled."""
    if _is_gold_trade(trade) and not GOLD_GROUP_PUBLISH_ENABLED:
        return send_private_message(text)
    return send_signal_group_message(text)


def send_trade_photo(trade, image_bytes, caption=None):
    """Route Gold result cards privately until group publishing is enabled."""
    if _is_gold_trade(trade) and not GOLD_GROUP_PUBLISH_ENABLED:
        return send_private_photo(image_bytes, caption=caption)
    return send_signal_group_photo(image_bytes, caption=caption)


# ==========================================================
# LOGGING HELPERS
# ==========================================================

def _issue_component_for_message(message):
    text = str(message).lower()
    if any(x in text for x in ("telegram", "push send", "notification")): return "Telegram / Notifications"
    if any(x in text for x in ("biquote", "twelve", "kraken", "candle", "data-scheduler", "price fetch", "market data")): return "Market Data"
    if any(x in text for x in ("database", "database_url", "sql", "postgres", "persist", "db_", "supabase")): return "Database"
    if "gold" in text or "engine b" in text: return "Gold Strategy"
    if "v2" in text or "lv2" in text or "scanner" in text or "analysis" in text: return "V2 Strategy / Scanner"
    if "watchdog" in text or "heartbeat" in text or "stuck" in text: return "Background Services"
    return "Backend"


def auto_resolve_quiet_system_issues():
    """Resolve 24h-quiet issues only when core loops and DB are healthy."""
    if not DATABASE_URL:
        return False

    now_ts = time.time()
    # Match the dashboard health endpoint's freshness thresholds.
    required_heartbeats = {
        "analysis": 900,       # 15 minutes
        "trade_monitor": 600,  # 10 minutes
        "daily_summary": 90000,  # daily loop can be quiet for long stretches
    }
    with state_lock:
        heartbeat_snapshot = dict(loop_heartbeats)
        forex_last = forex_scan_heartbeat

    for name, max_age in required_heartbeats.items():
        last = heartbeat_snapshot.get(name)
        if not last or now_ts - last > max_age:
            return False

    # When the forex market is open, require evidence that forex scanning
    # itself is progressing; the general analysis heartbeat alone is not enough.
    try:
        if is_forex_open() and (not forex_last or now_ts - forex_last > FOREX_SCAN_STALL_SECONDS):
            return False
    except Exception:
        return False

    conn = None
    try:
        conn = get_db_connection()  # A successful connection is part of the health gate.
        with conn:
            with conn.cursor() as cur:
                cur.execute("""UPDATE system_issues
                    SET status='RESOLVED', resolved_at=NOW()
                    WHERE status='OPEN'
                      AND last_seen <= NOW() - INTERVAL '24 hours'""")
                resolved_count = cur.rowcount
        if resolved_count:
            logger.info("Auto-resolved %s issue(s) quiet for 24h while core services were healthy.", resolved_count)
        return True
    except Exception as exc:
        logger.warning("Could not auto-resolve quiet system issues: %s", exc)
        return False
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def db_record_system_issue(title, message, component=None, strategy_version=None,
                           severity="error", issue_key=None, details=None):
    """Persist/deduplicate an operational issue without ever breaking the bot path."""
    if not DATABASE_URL: return False
    component = component or _issue_component_for_message(message)
    raw_key = issue_key or (component + "|" + str(message)[:700])
    key = hashlib.sha256(raw_key.encode("utf-8", "replace")).hexdigest()
    try:
        conn = get_db_connection()
        with conn:
            with conn.cursor() as cur:
                # Serialize writes for this key, including the first insert. This
                # prevents simultaneous loops from creating duplicate issue rows.
                cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (key,))
                cur.execute("SELECT id FROM system_issues WHERE issue_key=%s ORDER BY id DESC LIMIT 1 FOR UPDATE", (key,))
                existing = cur.fetchone()
                if existing:
                    # Reuse the same historical row if a resolved issue returns.
                    cur.execute("""UPDATE system_issues SET status='OPEN', resolved_at=NULL,
                        last_seen=NOW(), occurrence_count=occurrence_count+1,
                        severity=%s, title=%s, message=%s, details=%s::jsonb,
                        component=%s, strategy_version=COALESCE(%s,strategy_version)
                        WHERE id=%s""",
                        (severity, str(title)[:180], str(message)[:2500], json.dumps(details or {}),
                         component, strategy_version, existing[0]))
                else:
                    cur.execute("""INSERT INTO system_issues
                        (issue_key,component,strategy_version,severity,status,title,message,details,first_seen,last_seen,occurrence_count)
                        VALUES (%s,%s,%s,%s,'OPEN',%s,%s,%s::jsonb,NOW(),NOW(),1)""",
                        (key, component, strategy_version, severity, str(title)[:180], str(message)[:2500], json.dumps(details or {})))
        conn.close()
        return True
    except Exception as exc:
        # Do not call log_error here: issue persistence must not recurse.
        logger.warning("Could not persist system issue: %s", exc)
        return False


def db_resolve_system_issue(issue_key):
    if not DATABASE_URL: return False
    key = hashlib.sha256(str(issue_key).encode("utf-8", "replace")).hexdigest()
    try:
        conn = get_db_connection()
        with conn:
            with conn.cursor() as cur:
                cur.execute("UPDATE system_issues SET status='RESOLVED', resolved_at=NOW(), last_seen=NOW() WHERE issue_key=%s AND status='OPEN'", (key,))
        conn.close()
        return True
    except Exception as exc:
        logger.warning("Could not resolve system issue: %s", exc)
        return False


def log_error(msg, issue_key=None, severity="error"):
    global _ops_errors
    logger.error(msg)
    with state_lock:
        _ops_errors += 1
    text = str(msg)
    component = _issue_component_for_message(text)
    strategy = "V3" if component == "Gold Strategy" else ("V2" if component == "V2 Strategy / Scanner" else None)
    db_record_system_issue("System error · " + component, text, component=component,
                           strategy_version=strategy, severity=severity,
                           issue_key=issue_key)


def log_info(msg):
    logger.info(msg)


def update_heartbeat(name):
    with state_lock:
        loop_heartbeats[name] = time.time()


# ==========================================================
# DATABASE (permanent signal history for the dashboard app)
# ==========================================================
# This is a persistent, permanent log kept ALONGSIDE the existing
# in-memory state above - it doesn't replace any of it. The bot's
# real-time decisions (cooldowns, active-trade checks, etc.) still
# run entirely off the fast in-memory data, exactly as before. Every
# time something meaningful happens to a signal, we ALSO write a
# permanent record here, purely for the future dashboard app to read.
# If the database is ever unreachable, the bot itself must keep
# running normally - these calls are wrapped so a DB hiccup never
# breaks a signal from sending or a trade from being tracked.

def get_db_connection():
    if not DATABASE_URL:
        return None
    return psycopg.connect(DATABASE_URL, connect_timeout=10)


def init_db():
    if not DATABASE_URL:
        log_info("DATABASE_URL not set - skipping database setup (signal history won't be persisted).")
        return

    try:
        conn = get_db_connection()
        with conn:
            with conn.cursor() as cur:
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS system_issues (
                        id BIGSERIAL PRIMARY KEY,
                        issue_key TEXT NOT NULL,
                        component TEXT NOT NULL,
                        strategy_version TEXT,
                        severity TEXT NOT NULL DEFAULT 'error',
                        status TEXT NOT NULL DEFAULT 'OPEN',
                        title TEXT NOT NULL,
                        message TEXT NOT NULL,
                        details JSONB NOT NULL DEFAULT '{}'::jsonb,
                        first_seen TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                        last_seen TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                        resolved_at TIMESTAMPTZ,
                        occurrence_count INTEGER NOT NULL DEFAULT 1
                    )
                """)
                cur.execute("CREATE INDEX IF NOT EXISTS system_issues_status_last_seen_idx ON system_issues (status, last_seen DESC)")
                cur.execute("CREATE INDEX IF NOT EXISTS system_issues_component_idx ON system_issues (component, last_seen DESC)")
                cur.execute("GRANT SELECT, INSERT, UPDATE ON TABLE system_issues TO authenticated")
                cur.execute("GRANT USAGE, SELECT ON SEQUENCE system_issues_id_seq TO authenticated")
                cur.execute("""
                    DO $gold_lifecycle$
                    BEGIN
                      IF to_regclass('public.gold_paper_trades') IS NOT NULL THEN
                        ALTER TABLE public.gold_paper_trades ADD COLUMN IF NOT EXISTS remaining_quantity DOUBLE PRECISION;
                        ALTER TABLE public.gold_paper_trades ADD COLUMN IF NOT EXISTS partial_realized_pnl DOUBLE PRECISION NOT NULL DEFAULT 0;
                        ALTER TABLE public.gold_paper_trades ADD COLUMN IF NOT EXISTS tp1_closed BOOLEAN NOT NULL DEFAULT FALSE;
                        ALTER TABLE public.gold_paper_trades ADD COLUMN IF NOT EXISTS tp1_partial_quantity DOUBLE PRECISION NOT NULL DEFAULT 0;
                        ALTER TABLE public.gold_paper_trades ADD COLUMN IF NOT EXISTS tp1_partial_price DOUBLE PRECISION;
                        ALTER TABLE public.gold_paper_trades ADD COLUMN IF NOT EXISTS trailing_stop_activated BOOLEAN NOT NULL DEFAULT FALSE;
                        ALTER TABLE public.gold_paper_trades ADD COLUMN IF NOT EXISTS last_trailing_swing DOUBLE PRECISION;
                        ALTER TABLE public.gold_paper_trades ADD COLUMN IF NOT EXISTS exit_method TEXT;
                        ALTER TABLE public.gold_paper_trades ADD COLUMN IF NOT EXISTS remaining_quantity_at_exit DOUBLE PRECISION;
                        UPDATE public.gold_paper_trades SET remaining_quantity=quantity WHERE remaining_quantity IS NULL AND status='OPEN';
                      END IF;
                    END
                    $gold_lifecycle$;
                """)
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS signals (
                        signal_id TEXT PRIMARY KEY,
                        pair TEXT NOT NULL,
                        market_type TEXT NOT NULL,
                        timeframe TEXT NOT NULL,
                        direction TEXT NOT NULL,
                        entry DOUBLE PRECISION NOT NULL,
                        sl DOUBLE PRECISION NOT NULL,
                        tp1 DOUBLE PRECISION NOT NULL,
                        tp2 DOUBLE PRECISION NOT NULL,
                        tp3 DOUBLE PRECISION NOT NULL,
                        confidence INTEGER,
                        risk TEXT,
                        status TEXT NOT NULL DEFAULT 'OPEN',
                        final_level TEXT,
                        sent_at TIMESTAMP NOT NULL,
                        closed_at TIMESTAMP
                    )
                """)
                # Safe to run every startup - only adds the column if it's
                # not already there, so this works whether the table is
                # brand new or already exists from an earlier deploy.
                cur.execute("""
                    ALTER TABLE signals
                    ADD COLUMN IF NOT EXISTS trigger_info TEXT
                """)
                # Stores the actual ATR value used to calculate this
                # signal's SL/TP distances - lets us verify directly from
                # the database whether a pair's ATR looks abnormal (like
                # the XAU/USD case) instead of guessing from screenshots.
                cur.execute("""
                    ALTER TABLE signals
                    ADD COLUMN IF NOT EXISTS atr_at_signal DOUBLE PRECISION
                """)
                # Stores the pass/fail breakdown of every confirmation
                # factor (EMA, RSI, BOS, CHOCH, liquidity sweep, order
                # block, etc.) for the dashboard's strategy confirmation
                # checklist - shows WHY a signal was accepted, not just
                # its final confidence number.
                cur.execute("""
                    ALTER TABLE signals
                    ADD COLUMN IF NOT EXISTS confirmation_factors JSONB
                """)
                # Persist the start of the current tracking window separately
                # from sent_at. This allows an intentionally reactivated signal
                # to receive a fresh tracking window without rewriting its history.
                cur.execute("""
                    ALTER TABLE signals
                    ADD COLUMN IF NOT EXISTS tracking_started_at TIMESTAMP
                """)
                cur.execute("""
                    UPDATE signals
                    SET tracking_started_at = sent_at
                    WHERE tracking_started_at IS NULL
                """)
                # Market scanner table: one row per watched pair,
                # overwritten every scan cycle regardless of whether a
                # signal actually fires - lets the dashboard show what
                # the bot is currently seeing on every pair (trend,
                # confidence, status), not just pairs that produced a
                # signal.
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS pair_scan_status (
                        pair TEXT NOT NULL,
                        strategy_version TEXT NOT NULL DEFAULT 'V2',
                        market_type TEXT NOT NULL,
                        trend TEXT,
                        status TEXT NOT NULL,
                        confidence INTEGER,
                        direction TEXT,
                        progress_pct INTEGER,
                        scan_stage TEXT,
                        scan_reason TEXT,
                        scan_details JSONB,
                        updated_at TIMESTAMP NOT NULL,
                        PRIMARY KEY (pair, strategy_version)
                    )
                """)
                try:
                    cur.execute("ALTER TABLE pair_scan_status ADD COLUMN IF NOT EXISTS strategy_version TEXT DEFAULT 'V2'")
                    cur.execute("ALTER TABLE pair_scan_status ADD COLUMN IF NOT EXISTS progress_pct INTEGER")
                    cur.execute("ALTER TABLE pair_scan_status ADD COLUMN IF NOT EXISTS scan_stage TEXT")
                    cur.execute("ALTER TABLE pair_scan_status ADD COLUMN IF NOT EXISTS scan_reason TEXT")
                    cur.execute("ALTER TABLE pair_scan_status ADD COLUMN IF NOT EXISTS scan_details JSONB")
                    cur.execute("UPDATE pair_scan_status SET strategy_version = 'V2' WHERE strategy_version IS NULL")
                    # Drop legacy single-column PK so (pair, strategy_version) can coexist
                    cur.execute("""
                        DO $migrate$
                        BEGIN
                          IF EXISTS (
                            SELECT 1 FROM information_schema.table_constraints
                            WHERE table_name = 'pair_scan_status'
                              AND constraint_type = 'PRIMARY KEY'
                              AND constraint_name = 'pair_scan_status_pkey'
                          ) THEN
                            ALTER TABLE pair_scan_status DROP CONSTRAINT pair_scan_status_pkey;
                          END IF;
                          BEGIN
                            ALTER TABLE pair_scan_status
                              ADD CONSTRAINT pair_scan_status_pkey PRIMARY KEY (pair, strategy_version);
                          EXCEPTION WHEN OTHERS THEN
                            NULL;
                          END;
                          BEGIN
                            CREATE UNIQUE INDEX IF NOT EXISTS pair_scan_status_pair_strategy_uidx
                              ON pair_scan_status (pair, strategy_version);
                          EXCEPTION WHEN OTHERS THEN
                            NULL;
                          END;
                        END
                        $migrate$;
                    """)
                except Exception as e:
                    log_error(f"pair_scan_status strategy_version migrate: {e}")
                # Engine B has its own opt-in AutoBot controls. Defaults remain OFF;
                # use a PL/pgSQL exception subtransaction so a missing/locked settings
                # table cannot poison the rest of this database initialization.
                cur.execute("""
                    DO $settings_migrate$
                    BEGIN
                      IF to_regclass('public.user_settings') IS NOT NULL THEN
                        BEGIN
                          ALTER TABLE public.user_settings
                            ADD COLUMN IF NOT EXISTS auto_trading_v3_enabled BOOLEAN DEFAULT FALSE;
                          ALTER TABLE public.user_settings
                            ADD COLUMN IF NOT EXISTS auto_trading_v3_risk_pct DOUBLE PRECISION DEFAULT 1.0;
                        EXCEPTION WHEN OTHERS THEN
                          RAISE NOTICE 'Engine B AutoBot settings migration skipped: %', SQLERRM;
                        END;
                      END IF;
                    END
                    $settings_migrate$;
                """)
                # Single-row table the dashboard reads to show a live
                # "bot online / last scan Xs ago" indicator. Always the
                # same row (id=1), overwritten every scan cycle rather
                # than growing - this is current status, not history.
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS bot_status (
                        id INTEGER PRIMARY KEY DEFAULT 1,
                        last_scan_at TIMESTAMP,
                        bot_version TEXT,
                        CONSTRAINT single_row CHECK (id = 1)
                    )
                """)
                cur.execute("""
                    ALTER TABLE bot_status
                    ADD COLUMN IF NOT EXISTS smc_version TEXT
                """)
                cur.execute("""
                    ALTER TABLE bot_status
                    ADD COLUMN IF NOT EXISTS bot_started_at TIMESTAMPTZ
                """)
                # Persistent V2 enable/disable switch shared with the dashboard.
                # Default OFF so a fresh deployment cannot emit signals before validation.
                cur.execute("""
                    ALTER TABLE bot_status
                    ADD COLUMN IF NOT EXISTS strategy_v2_enabled BOOLEAN DEFAULT FALSE
                """)
                cur.execute("""
                    INSERT INTO bot_status (id, strategy_v2_enabled)
                    VALUES (1, FALSE)
                    ON CONFLICT (id) DO NOTHING
                """)
                try:
                    # Strategy metadata migrations are additive and idempotent.
                    cur.execute("ALTER TABLE auto_trades ADD COLUMN IF NOT EXISTS strategy_version TEXT")
                    cur.execute("ALTER TABLE auto_trades ADD COLUMN IF NOT EXISTS strategy_variant TEXT")
                    # Additive lifecycle fields. These migrations preserve all
                    # existing trade rows and never recalculate historical P/L.
                    cur.execute("ALTER TABLE auto_trades ADD COLUMN IF NOT EXISTS management_stage TEXT")
                    cur.execute("ALTER TABLE auto_trades ADD COLUMN IF NOT EXISTS outcome_type TEXT")
                    cur.execute("ALTER TABLE auto_trades ADD COLUMN IF NOT EXISTS tp1_hit_at TIMESTAMPTZ")
                    cur.execute("ALTER TABLE auto_trades ADD COLUMN IF NOT EXISTS protected_stop NUMERIC")
                    cur.execute("ALTER TABLE auto_trades ADD COLUMN IF NOT EXISTS tp1_realized_pl NUMERIC NOT NULL DEFAULT 0")
                    cur.execute("ALTER TABLE auto_trades ADD COLUMN IF NOT EXISTS tp1_pl_applied BOOLEAN NOT NULL DEFAULT FALSE")
                    cur.execute("ALTER TABLE auto_trades ADD COLUMN IF NOT EXISTS final_pl_applied BOOLEAN NOT NULL DEFAULT FALSE")
                    cur.execute("ALTER TABLE auto_trades ADD COLUMN IF NOT EXISTS partial_pct NUMERIC NOT NULL DEFAULT 0")
                except Exception as e:
                    log_error(f"auto_trades strategy metadata migration: {e}")

                try:
                    cur.execute("ALTER TABLE portfolio_balance_log ADD COLUMN IF NOT EXISTS strategy_version TEXT")
                except Exception as e:
                    log_error(f"portfolio balance log compatibility migration: {e}")
                # Live activity feed - only meaningful events get a row
                # here (a pair's scan status actually changing, a signal
                # firing, a trade closing, a bot restart), not every scan
                # cycle for every pair - keeps this cheap even running
                # 24/7. Old rows get pruned on insert so this never grows
                # unbounded.
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS activity_log (
                        id SERIAL PRIMARY KEY,
                        event_type TEXT NOT NULL,
                        message TEXT NOT NULL,
                        strategy_version TEXT,
                        created_at TIMESTAMP NOT NULL
                    )
                """)
                try:
                    cur.execute("ALTER TABLE activity_log ADD COLUMN IF NOT EXISTS strategy_version TEXT")
                except Exception as e:
                    log_error(f"activity_log strategy_version: {e}")
                # Persistent scanner diagnostics consumed by the dashboard's
                # Bot Activity -> LV2 Scanner Diagnostics panel. Additive and
                # safe for existing databases; this app previously inserted
                # into this table without ensuring it existed.
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS strategy_scan_log (
                        id BIGSERIAL PRIMARY KEY,
                        pair TEXT NOT NULL,
                        market_type TEXT NOT NULL,
                        strategy_version TEXT NOT NULL,
                        timeframe TEXT NOT NULL,
                        scanned_at TIMESTAMP NOT NULL,
                        candidate_direction TEXT,
                        candidate_detected BOOLEAN NOT NULL DEFAULT FALSE,
                        outcome TEXT NOT NULL,
                        failed_gate TEXT,
                        reason TEXT,
                        gate_results JSONB NOT NULL DEFAULT '[]'::jsonb,
                        details JSONB NOT NULL DEFAULT '{}'::jsonb
                    )
                """)
                cur.execute("""
                    CREATE INDEX IF NOT EXISTS strategy_scan_log_scanned_at_idx
                    ON strategy_scan_log (scanned_at DESC)
                """)
                cur.execute("""
                    CREATE INDEX IF NOT EXISTS strategy_scan_log_strategy_scanned_at_idx
                    ON strategy_scan_log (strategy_version, scanned_at DESC)
                """)
        conn.close()
        # Existing retired research tables, if present, are left untouched; this app no longer manages them.
        log_info("Database ready: shared signals, status, activity, and trade services initialized; existing legacy tables left untouched.")
    except Exception as e:
        log_error(f"Database setup failed (bot will keep running without persistence): {e}")


def ensure_bot_started_at():
    """
    Sets bot_status.bot_started_at to NOW() if and only if it's
    currently NULL. On every later call (i.e. every future restart),
    it's already set, so this does nothing - the real original start
    date is never overwritten by a later redeploy or restart.
    Purely additive: doesn't touch any other column or table.
    """
    if not DATABASE_URL:
        return
    try:
        conn = get_db_connection()
        with conn:
            with conn.cursor() as cur:
                cur.execute("""
                    UPDATE bot_status
                    SET bot_started_at = NOW()
                    WHERE id = 1 AND bot_started_at IS NULL
                """)
        conn.close()
    except Exception as e:
        log_error(f"Failed to set bot_started_at: {e}")


def db_create_gold_paper_trade(payload):
    """Atomically allocate Gold's independent signal number and save its paper trade."""
    if not DATABASE_URL:
        raise RuntimeError("DATABASE_URL is not configured")
    conn = get_db_connection()
    try:
        with conn:
            with conn.cursor() as cur:
                cur.execute("UPDATE gold_signal_counter SET last_number = last_number + 1 WHERE id = 1 RETURNING last_number")
                row = cur.fetchone()
                if not row:
                    raise RuntimeError("Gold signal counter row is missing; run the supplied SQL migration")
                number = int(row[0])
                profit_lock_r = payload.get("profit_lock_r")
                if profit_lock_r is None: profit_lock_r = 0.0
                take_profit_r = payload.get("take_profit_r")
                if take_profit_r is None: take_profit_r = 5.0
                cur.execute("""
                    INSERT INTO gold_paper_trades (
                        trade_id, signal_number, strategy_name, pair, direction,
                        entry_time, entry_price, stop_loss, risk_amount, risk_percent,
                        quantity, point_value, initial_risk_per_unit, initial_balance,
                        balance_after, status, hold_bars, active_stop_loss, take_profit,
                        profit_lock_r, take_profit_r, breakeven_activated,
                        remaining_quantity, partial_realized_pnl, tp1_closed,
                        tp1_partial_quantity, tp1_partial_price, trailing_stop_activated,
                        last_trailing_swing
                    ) VALUES (%s,%s,'Gold Reversal Scalper',%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,
                              'OPEN',%s,%s,%s,%s,%s,FALSE,%s,0,FALSE,0,NULL,FALSE,NULL)
                """, (
                    payload["trade_id"], number, payload.get("pair", "XAU/USD"), payload["direction"],
                    payload.get("entry_time"), payload["entry"], payload["sl"], payload.get("risk_amount"),
                    payload.get("risk_percent"), payload.get("quantity"), payload.get("point_value"),
                    payload.get("initial_risk_per_unit"), payload.get("balance_before"),
                    payload.get("balance_before"), payload.get("hold_bars", 0),
                    payload.get("active_stop_loss", payload.get("sl")), payload.get("take_profit"),
                    profit_lock_r, take_profit_r, payload.get("quantity"),
                ))
        return number
    finally:
        conn.close()


def db_update_gold_paper_progress(payload):
    if not DATABASE_URL:
        return {"newly_reached": [], "signal_number": None}
    conn = get_db_connection()
    try:
        with conn:
            with conn.cursor() as cur:
                cur.execute("SELECT signal_number, reached_milestones FROM gold_paper_trades WHERE trade_id=%s AND status='OPEN' FOR UPDATE",
                            (payload.get("trade_id"),))
                old = cur.fetchone()
                if not old:
                    return {"newly_reached": [], "signal_number": None}
                old_milestones = set(old[1] or [])
                milestone_values = payload.get("reached_milestones")
                new_milestones = set(milestone_values or [])
                milestones_to_store = sorted(new_milestones) if milestone_values is not None else None
                cur.execute("""
                    UPDATE gold_paper_trades SET current_price=COALESCE(%s,current_price), unrealized_pnl=COALESCE(%s,unrealized_pnl),
                        current_rr=COALESCE(%s,current_rr), max_favorable_r=GREATEST(max_favorable_r,COALESCE(%s,0)),
                        reached_milestones=COALESCE(%s,reached_milestones), hold_bars=COALESCE(%s,hold_bars),
                        last_processed_bar=COALESCE(%s,last_processed_bar),
                        active_stop_loss=COALESCE(%s,active_stop_loss),
                        take_profit=COALESCE(%s,take_profit),
                        breakeven_activated=COALESCE(%s,breakeven_activated),
                        breakeven_time=COALESCE(%s,breakeven_time),
                        remaining_quantity=COALESCE(%s,remaining_quantity),
                        partial_realized_pnl=COALESCE(%s,partial_realized_pnl),
                        tp1_closed=COALESCE(%s,tp1_closed),
                        tp1_partial_quantity=COALESCE(%s,tp1_partial_quantity),
                        tp1_partial_price=COALESCE(%s,tp1_partial_price),
                        trailing_stop_activated=COALESCE(%s,trailing_stop_activated),
                        last_trailing_swing=COALESCE(%s,last_trailing_swing),
                        balance_after=COALESCE(%s,balance_after), updated_at=NOW()
                    WHERE trade_id=%s AND status='OPEN'
                """, (
                    payload.get("current_price"), payload.get("unrealized_pnl"), payload.get("current_rr"),
                    payload.get("max_favorable_r"), milestones_to_store, payload.get("hold_bars"),
                    payload.get("bar_time"), payload.get("active_stop_loss"), payload.get("take_profit"),
                    payload.get("breakeven_activated"), payload.get("breakeven_time"),
                    payload.get("remaining_quantity"), payload.get("partial_realized_pnl"),
                    payload.get("tp1_closed"), payload.get("tp1_partial_quantity"),
                    payload.get("tp1_partial_price"), payload.get("trailing_stop_activated"),
                    payload.get("last_trailing_swing"), payload.get("balance_after"), payload.get("trade_id"),
                ))
                return {"signal_number": int(old[0]), "newly_reached": sorted(new_milestones-old_milestones)}
    finally:
        conn.close()


def db_update_gold_last_processed_bar(payload):
    if not DATABASE_URL: return
    conn=get_db_connection()
    try:
        with conn:
            with conn.cursor() as cur:
                cur.execute("UPDATE gold_signal_counter SET last_processed_bar=%s WHERE id=1", (payload.get("bar_time"),))
    finally: conn.close()


def db_close_gold_paper_trade(payload):
    if not DATABASE_URL: return False
    conn=get_db_connection()
    try:
        with conn:
            with conn.cursor() as cur:
                cur.execute("""
                    UPDATE gold_paper_trades SET status=%s, exit_time=%s, exit_price=%s,
                        exit_reason=%s, result=%s, pnl=%s, realized_rr=%s,
                        max_favorable_r=GREATEST(max_favorable_r,%s), reached_milestones=%s,
                        hold_bars=%s, balance_after=%s, active_stop_loss=COALESCE(%s,active_stop_loss),
                        take_profit=COALESCE(%s,take_profit), breakeven_activated=COALESCE(%s,breakeven_activated),
                        breakeven_time=COALESCE(%s,breakeven_time),
                        remaining_quantity=COALESCE(%s,remaining_quantity),
                        partial_realized_pnl=COALESCE(%s,partial_realized_pnl),
                        tp1_closed=COALESCE(%s,tp1_closed), tp1_partial_quantity=COALESCE(%s,tp1_partial_quantity),
                        tp1_partial_price=COALESCE(%s,tp1_partial_price),
                        trailing_stop_activated=COALESCE(%s,trailing_stop_activated),
                        last_trailing_swing=COALESCE(%s,last_trailing_swing),
                        exit_method=COALESCE(%s,exit_method),
                        remaining_quantity_at_exit=COALESCE(%s,remaining_quantity_at_exit), updated_at=NOW()
                    WHERE trade_id=%s AND status='OPEN' RETURNING signal_number
                """, (
                    payload.get("result", "BREAKEVEN"), payload.get("exit_time"), payload.get("exit_price"),
                    payload.get("exit_reason"), payload.get("result"), payload.get("pnl", 0),
                    payload.get("realized_rr", payload.get("pnl_r", 0)), payload.get("max_favorable_r", 0),
                    payload.get("reached_milestones") or [], payload.get("hold_bars", 0), payload.get("balance_after"),
                    payload.get("active_stop_loss"), payload.get("take_profit"), payload.get("breakeven_activated"),
                    payload.get("breakeven_time"), payload.get("remaining_quantity_at_exit", payload.get("remaining_quantity")),
                    payload.get("partial_realized_pnl"), payload.get("tp1_closed"), payload.get("tp1_partial_quantity"),
                    payload.get("tp1_partial_price"), payload.get("trailing_stop_activated"), payload.get("last_trailing_swing"),
                    payload.get("exit_method"), payload.get("remaining_quantity_at_exit"), payload.get("trade_id"),
                ))
                row=cur.fetchone()
                if row: return True
                # Idempotent recovery path for a trade whose opening row was not persisted.
                cur.execute("SELECT signal_number,status FROM gold_paper_trades WHERE trade_id=%s FOR UPDATE", (payload.get("trade_id"),))
                existing=cur.fetchone()
                if existing: return str(existing[1]).upper()!="OPEN"
                cur.execute("UPDATE gold_signal_counter SET last_number=last_number+1 WHERE id=1 RETURNING last_number")
                counter=cur.fetchone()
                if not counter: raise RuntimeError("Gold signal counter row is missing during close recovery")
                number=int(counter[0]); result=str(payload.get("result") or "BREAKEVEN").upper()
                if result not in ("WIN","LOSS","BREAKEVEN"): result="BREAKEVEN"
                cur.execute("""
                    INSERT INTO gold_paper_trades (
                        trade_id,signal_number,strategy_name,pair,direction,entry_time,entry_price,stop_loss,
                        risk_amount,risk_percent,quantity,point_value,initial_risk_per_unit,initial_balance,balance_after,
                        status,current_price,unrealized_pnl,current_rr,max_favorable_r,reached_milestones,hold_bars,
                        exit_time,exit_price,exit_reason,result,pnl,realized_rr,active_stop_loss,take_profit,
                        profit_lock_r,take_profit_r,breakeven_activated,breakeven_time,remaining_quantity,
                        partial_realized_pnl,tp1_closed,tp1_partial_quantity,tp1_partial_price,trailing_stop_activated,
                        last_trailing_swing,exit_method,remaining_quantity_at_exit
                    ) VALUES (
                        %s,%s,'Gold Reversal Scalper',%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,
                        %s,%s,0,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,0,5,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s
                    )
                """, (
                    payload.get("trade_id"),number,payload.get("pair","XAU/USD"),payload.get("direction"),
                    payload.get("entry_time"),payload.get("entry_price"),payload.get("stop_loss"),payload.get("risk_amount"),
                    payload.get("risk_percent"),payload.get("quantity"),payload.get("point_value"),payload.get("initial_risk_per_unit"),
                    payload.get("initial_balance"),payload.get("balance_after"),result,payload.get("exit_price"),
                    payload.get("current_rr",0),payload.get("max_favorable_r",0),payload.get("reached_milestones") or [],
                    payload.get("hold_bars",0),payload.get("exit_time"),payload.get("exit_price"),payload.get("exit_reason"),
                    result,payload.get("pnl",0),payload.get("realized_rr",payload.get("pnl_r",0)),
                    payload.get("active_stop_loss",payload.get("stop_loss")),payload.get("take_profit"),
                    payload.get("breakeven_activated",False),payload.get("breakeven_time"),payload.get("remaining_quantity_at_exit",0),
                    payload.get("partial_realized_pnl",0),payload.get("tp1_closed",False),payload.get("tp1_partial_quantity",0),
                    payload.get("tp1_partial_price"),payload.get("trailing_stop_activated",False),payload.get("last_trailing_swing"),
                    payload.get("exit_method"),payload.get("remaining_quantity_at_exit",0),
                ))
                log_error(f"Gold paper trade {payload.get('trade_id')} was missing its open row; recovered completed ledger entry as Signal #{number}.")
                return True
    finally: conn.close()


def db_get_gold_open_state():
    """Return persisted balance/open position, including TP1 partial-close state."""
    if not DATABASE_URL: return {}
    conn=get_db_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("""SELECT trade_id,direction,entry_time,entry_price,stop_loss,risk_amount,quantity,
                initial_risk_per_unit,initial_balance,balance_after,hold_bars,current_price,unrealized_pnl,current_rr,
                max_favorable_r,reached_milestones,last_processed_bar,active_stop_loss,take_profit,
                breakeven_activated,breakeven_time,remaining_quantity,partial_realized_pnl,tp1_closed,
                tp1_partial_quantity,tp1_partial_price,trailing_stop_activated,last_trailing_swing
                FROM gold_paper_trades WHERE status='OPEN' ORDER BY signal_number DESC LIMIT 1""")
            row=cur.fetchone()
            cur.execute("SELECT balance_after FROM gold_paper_trades WHERE status <> 'OPEN' ORDER BY signal_number DESC LIMIT 1")
            balance_row=cur.fetchone()
            cur.execute("SELECT direction,exit_time,exit_reason FROM gold_paper_trades WHERE status <> 'OPEN' ORDER BY signal_number DESC LIMIT 1")
            closed_row=cur.fetchone()
            cur.execute("SELECT last_processed_bar FROM gold_signal_counter WHERE id=1")
            last_row=cur.fetchone(); last_bar=last_row[0] if last_row else None
            if row and row[2] is not None and (last_bar is None or row[2]>last_bar): last_bar=row[2]
            if row and row[16] is not None and (last_bar is None or row[16]>last_bar): last_bar=row[16]
            if closed_row and closed_row[1] is not None and (last_bar is None or closed_row[1]>last_bar): last_bar=closed_row[1]
            balance=float(row[9] if row[9] is not None else row[8]) if row else (float(balance_row[0]) if balance_row and balance_row[0] is not None else 1000.0)
            names=["trade_id","direction","entry_time","entry_price","stop_loss","risk_amount","quantity",
                "initial_risk_per_unit","initial_balance","balance_after","hold_bars","current_price","unrealized_pnl","current_rr",
                "max_favorable_r","reached_milestones","last_processed_bar","active_stop_loss","take_profit",
                "breakeven_activated","breakeven_time","remaining_quantity","partial_realized_pnl","tp1_closed",
                "tp1_partial_quantity","tp1_partial_price","trailing_stop_activated","last_trailing_swing"]
            position=dict(zip(names,row)) if row else None
            if position: position["reached_milestones"]=list(position.get("reached_milestones") or [])
            last_closed={"direction":closed_row[0],"exit_time":closed_row[1],"exit_reason":closed_row[2]} if closed_row else None
            return {"balance":balance,"position":position,"last_processed_bar":last_bar,"last_closed_trade":last_closed}
    finally: conn.close()


def db_get_gold_paper_trades(limit=100):
    if not DATABASE_URL:
        return []
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("""SELECT trade_id, signal_number, strategy_name, pair, direction,
                entry_time, entry_price, stop_loss, risk_amount, risk_percent, quantity,
                point_value, status, current_price, unrealized_pnl, current_rr,
                max_favorable_r, reached_milestones, hold_bars, exit_time, exit_price,
                exit_reason, result, pnl, realized_rr, balance_after,
                active_stop_loss, take_profit, breakeven_activated, profit_lock_r,
                take_profit_r, breakeven_time, remaining_quantity, partial_realized_pnl,
                tp1_closed, tp1_partial_quantity, tp1_partial_price, trailing_stop_activated,
                last_trailing_swing, exit_method, remaining_quantity_at_exit
                FROM gold_paper_trades ORDER BY signal_number DESC LIMIT %s""", (int(limit),))
            names = [d[0] for d in cur.description]
            return [dict(zip(names, row)) for row in cur.fetchall()]
    finally:
        conn.close()



def db_insert_signal(pair, market_type, timeframe, direction, result, signal_id, strategy_version="CORE", strategy_variant=None):
    """Persist a validated signal using the shared signal schema."""
    strategy_version = _normalize_strategy_version(strategy_version) or "CORE"
    variant = strategy_variant
    if variant is None and isinstance(result, dict):
        variant = result.get("strategy_variant")
    variant = str(variant).strip() or None if variant is not None else None
    if not DATABASE_URL:
        return
    try:
        conn = get_db_connection()
        with conn:
            with conn.cursor() as cur:
                factors = result.get("factors") or result.get("confirmation_factors")
                try:
                    factors_json = json.dumps(factors) if factors is not None else None
                except Exception:
                    factors_json = None
                cur.execute(
                    """INSERT INTO signals
                       (signal_id, pair, market_type, timeframe, direction, entry, sl, tp1, tp2, tp3,
                        confidence, risk, atr_at_signal, confirmation_factors, status, sent_at,
                        strategy_version, strategy_variant)
                       VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,'OPEN',%s,%s,%s)
                       ON CONFLICT (signal_id) DO NOTHING""",
                    (signal_id, pair, market_type, timeframe, direction, result["entry"], result["sl"],
                     result["tp1"], result.get("tp2"), result.get("tp3"), result.get("confidence"),
                     result.get("risk"), result.get("atr"), factors_json, datetime.utcnow(), strategy_version, variant),
                )
        conn.close()
    except Exception as e:
        log_error("Failed to insert signal #%s into database: %s" % (signal_id, e))



def db_update_signal_status(signal_id, status, final_level=None, closed=False, trigger_info=None):
    if not DATABASE_URL:
        return

    try:
        conn = get_db_connection()
        with conn:
            with conn.cursor() as cur:
                cur.execute("""
                    UPDATE signals
                    SET status = %s,
                        final_level = COALESCE(%s, final_level),
                        closed_at = CASE WHEN %s THEN %s ELSE closed_at END,
                        trigger_info = COALESCE(%s, trigger_info)
                    WHERE signal_id = %s
                    RETURNING strategy_version
                """, (status, final_level, closed, datetime.utcnow(), trigger_info, signal_id))

                # Do not emit a success/activity event if the signal row did not
                # actually exist or the UPDATE matched nothing.
                sv_row = cur.fetchone()
                if not sv_row:
                    log_error(f"Database outcome update matched no row for Signal #{signal_id}")
                else:
                    level_text = f" ({final_level})" if final_level else ""
                    outcome_sv = _normalize_strategy_version(sv_row[0]) if sv_row[0] else None
                    normalized_level = str(final_level or "").upper()
                    if status == "WIN" and normalized_level in ("TP1", "TP2", "TP3"):
                        if normalized_level == "TP1" and not closed:
                            message = f"Signal #{signal_id} reached TP1 — tracking continues toward TP2/TP3."
                        elif normalized_level == "TP2" and not closed:
                            message = f"Signal #{signal_id} reached TP2 — tracking continues toward TP3."
                        elif normalized_level == "TP3":
                            message = f"Signal #{signal_id} reached TP3 — tracking complete; final result WIN."
                        else:
                            message = f"Signal #{signal_id} tracking finished at {normalized_level} — final result WIN."
                        event_type = "trade_milestone"
                    elif status == "EXPIRED" and normalized_level in ("TP1", "TP2"):
                        message = f"Signal #{signal_id} tracking expired after {normalized_level} — final result WIN at {normalized_level}."
                        event_type = "trade_milestone"
                    else:
                        message = f"Signal #{signal_id} → {status}{level_text}"
                        event_type = "trade_outcome"
                    cur.execute("""
                        INSERT INTO activity_log (event_type, message, strategy_version, created_at)
                        VALUES (%s, %s, %s, %s)
                    """, (event_type, message, outcome_sv, datetime.utcnow()))
        conn.close()
    except Exception as e:
        log_error(f"Database update failed for Signal #{signal_id}: {e}")


def db_update_bot_status():
    """
    Overwrites the single bot_status row with the current time and
    version. Called at the end of every analysis scan cycle so the
    dashboard can show a real "online / last scan Xs ago" indicator -
    if this stops updating, the dashboard can tell the bot actually
    stopped rather than just showing a static "online" label that
    would lie if the bot process stopped unexpectedly.
    """
    if not DATABASE_URL:
        return

    try:
        conn = get_db_connection()
        with conn:
            with conn.cursor() as cur:
                cur.execute("""
                    INSERT INTO bot_status (id, last_scan_at, bot_version, smc_version)
                    VALUES (1, %s, %s, %s)
                    ON CONFLICT (id) DO UPDATE
                    SET last_scan_at = EXCLUDED.last_scan_at,
                        bot_version = EXCLUDED.bot_version,
                        smc_version = EXCLUDED.smc_version
                """, (datetime.utcnow(), VERSION, None))
        conn.close()
    except Exception as e:
        log_error(f"Failed to update bot_status: {e}")


def db_update_pair_status(pair, market_type, trend, status, confidence=None, direction=None, strategy_version="CORE"):
    """
    Overwrites this pair's single row in pair_scan_status - called at
    the end of every analyze_pair() run, regardless of whether a signal
    fired. This is what powers the dashboard's market scanner (showing
    every watched pair's current trend/confidence/status, not just the
    ones that produced a signal).

    Also logs to the activity feed, but only when the status actually
    CHANGES (e.g. WATCHING -> SETUP_READY) - not every scan cycle,
    which would be way too noisy and expensive to log continuously.
    """
    if not DATABASE_URL:
        return

    try:
        conn = get_db_connection()
        with conn:
            with conn.cursor() as cur:
                cur.execute("SELECT status FROM pair_scan_status WHERE pair = %s AND COALESCE(strategy_version,'V2') = %s", (pair, _normalize_strategy_version(strategy_version) or "V2"))
                row = cur.fetchone()
                previous_status = row[0] if row else None

                sv = _normalize_strategy_version(strategy_version) or "V2"
                cur.execute("""
                    INSERT INTO pair_scan_status
                        (pair, strategy_version, market_type, trend, status, confidence, direction, updated_at)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (pair, strategy_version) DO UPDATE
                    SET market_type = EXCLUDED.market_type,
                        trend = EXCLUDED.trend,
                        status = EXCLUDED.status,
                        confidence = EXCLUDED.confidence,
                        direction = EXCLUDED.direction,
                        updated_at = EXCLUDED.updated_at
                """, (pair, sv, market_type, trend, status, confidence, direction, datetime.utcnow()))
                if status in ("MARKET_CLOSED", "DISABLED", "NO_DATA"):
                    stage_map = {
                        "MARKET_CLOSED": ("Market closed", "Waiting for the next market session"),
                        "DISABLED": ("Strategy disabled", "Engine A V2 is switched off"),
                        "NO_DATA": ("Waiting for market data", "Required higher-timeframe candles are unavailable"),
                    }
                    stage_text, reason_text = stage_map[status]
                    cur.execute("UPDATE pair_scan_status SET scan_stage=%s, scan_reason=%s, scan_details=NULL WHERE pair=%s AND strategy_version=%s",
                                (stage_text, reason_text, pair, sv))

                if previous_status is not None and previous_status != status:
                    conf_text = f" ({confidence}%)" if confidence is not None else ""
                    cur.execute("""
                        INSERT INTO activity_log (event_type, message, strategy_version, created_at)
                        VALUES (%s, %s, %s, %s)
                    """, (
                        "scan_status_change",
                        f"{pair} moved from {previous_status} → {status}{conf_text}",
                        sv,
                        datetime.utcnow(),
                    ))
        conn.close()
    except Exception as e:
        log_error(f"Failed to update pair_scan_status for {pair}: {e}")


def db_update_gold_scan_status(payload):
    """Persist Gold's real setup-progress state without overloading signal confidence."""
    if not DATABASE_URL:
        return False
    pair = "XAU/USD"
    sv = "V3"
    status = str(payload.get("status") or "NO_SETUP").upper()
    progress = payload.get("progress_pct")
    try:
        progress = max(0, min(100, int(progress))) if progress is not None else None
    except (TypeError, ValueError):
        progress = None
    stage = str(payload.get("stage") or "Waiting for Gold scan")[:160]
    reason = str(payload.get("reason") or "")[:500] or None
    direction = str(payload.get("direction") or "").upper() or None
    if direction not in ("BUY", "SELL"):
        direction = None
    htf = payload.get("higher_timeframe") or {}
    trend = str(htf.get("bias") or direction or "").upper() or None
    if trend not in ("BUY", "SELL"):
        trend = None
    scan_details = {"higher_timeframe": htf, "data": payload.get("data_details") or {},
                    "bias_timeframe": payload.get("bias_timeframe", "15m")}
    changed = False
    try:
        conn = get_db_connection()
        with conn:
            with conn.cursor() as cur:
                cur.execute("""
                    SELECT status, scan_stage, scan_reason, scan_details
                    FROM pair_scan_status
                    WHERE pair = %s AND COALESCE(strategy_version, 'V2') = %s
                """, (pair, sv))
                old = cur.fetchone()
                old_details = (old[3] or {}) if old else {}
                old_htf = old_details.get("higher_timeframe", {}) if isinstance(old_details, dict) else {}
                changed = old is None or old[0] != status or old[1] != stage or old[2] != reason or old_htf != htf
                cur.execute("""
                    INSERT INTO pair_scan_status
                        (pair, strategy_version, market_type, trend, status, confidence,
                         direction, progress_pct, scan_stage, scan_reason, scan_details, updated_at)
                    VALUES (%s, %s, 'forex', %s, %s, NULL, %s, %s, %s, %s, %s::jsonb, %s)
                    ON CONFLICT (pair, strategy_version) DO UPDATE SET
                        market_type = EXCLUDED.market_type,
                        trend = EXCLUDED.trend,
                        status = EXCLUDED.status,
                        confidence = NULL,
                        direction = EXCLUDED.direction,
                        progress_pct = EXCLUDED.progress_pct,
                        scan_stage = EXCLUDED.scan_stage,
                        scan_reason = EXCLUDED.scan_reason,
                        scan_details = EXCLUDED.scan_details,
                        updated_at = EXCLUDED.updated_at
                """, (pair, sv, trend, status, direction, progress, stage, reason, json.dumps(scan_details), datetime.utcnow()))
                if changed:
                    cur.execute("""
                        INSERT INTO activity_log (event_type, message, strategy_version, created_at)
                        VALUES (%s, %s, %s, %s)
                    """, (
                        "scan_status_change",
                        f"Gold Reversal Scalper · {status.replace('_', ' ')} · {progress if progress is not None else 0}% — {stage}",
                        sv,
                        datetime.utcnow(),
                    ))
        conn.close()
    except Exception as e:
        log_error(f"Failed to update Gold scanner status: {e}")
        return False
    return changed


def db_log_activity(event_type, message, strategy_version=None):
    """
    Writes one row to the live activity feed the dashboard shows. Only
    called at genuinely meaningful moments (a pair's status changing,
    a signal firing, a trade closing, a bot restart) - not on every
    scan cycle - so this stays cheap even running 24/7.

    Also prunes anything older than 7 days on every insert, so the
    table never grows unbounded over months of runtime.
    """
    if not DATABASE_URL:
        return

    try:
        conn = get_db_connection()
        with conn:
            with conn.cursor() as cur:
                cur.execute("""
                    INSERT INTO activity_log (event_type, message, strategy_version, created_at)
                    VALUES (%s, %s, %s, %s)
                """, (event_type, message,
                      (_normalize_strategy_version(strategy_version) if strategy_version else None),
                      datetime.utcnow()))
                cur.execute("""
                    DELETE FROM activity_log
                    WHERE created_at < NOW() - INTERVAL '7 days'
                """)
        conn.close()
    except Exception as e:
        log_error(f"Failed to write activity_log entry: {e}")


def get_push_targets(alert_type):
    """
    Returns [(subscription_id, endpoint, p256dh, auth), ...] for every
    device that should receive this category of alert - i.e. the
    person has the master Push Notifications switch on AND the specific
    alert_type column (new_signal_alerts / signal_result_alerts /
    bot_status_alerts) on, joined against their registered device(s).
    A person with no row in user_settings yet (never opened Settings)
    gets nothing, rather than assuming they want alerts they never
    actually turned on.
    """
    if not DATABASE_URL or not PUSH_AVAILABLE:
        return []

    valid_columns = {"new_signal_alerts", "signal_result_alerts", "bot_status_alerts"}
    if alert_type not in valid_columns:
        log_error(f"get_push_targets called with unknown alert_type: {alert_type}")
        return []

    try:
        conn = get_db_connection()
        with conn:
            with conn.cursor() as cur:
                cur.execute(f"""
                    SELECT ps.id, ps.endpoint, ps.p256dh, ps.auth
                    FROM push_subscriptions ps
                    JOIN user_settings us ON us.user_id = ps.user_id
                    WHERE us.push_notifications = true AND us.{alert_type} = true
                """)
                rows = cur.fetchall()
        conn.close()
        return rows
    except Exception as e:
        log_error(f"Failed to fetch push targets for {alert_type}: {e}")
        return []


def delete_push_subscription(subscription_id):
    try:
        conn = get_db_connection()
        with conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM push_subscriptions WHERE id = %s", (subscription_id,))
        conn.close()
    except Exception as e:
        log_error(f"Failed to delete stale push_subscription {subscription_id}: {e}")



def get_portfolio_balance(user_id, strategy_version=None):
    """Read portfolio balance. V3/Gold uses balance_v3; V2 uses balance_v2; else legacy balance."""
    if not DATABASE_URL:
        return 0.0
    sv = _normalize_strategy_version(strategy_version) if strategy_version else None
    try:
        conn = get_db_connection()
        with conn:
            with conn.cursor() as cur:
                if sv == "V3":
                    cur.execute(
                        "SELECT COALESCE(balance_v3, 0) FROM portfolio WHERE user_id = %s",
                        (user_id,),
                    )
                elif sv == "V2":
                    cur.execute(
                        "SELECT COALESCE(balance_v2, balance, 0) FROM portfolio WHERE user_id = %s",
                        (user_id,),
                    )
                else:
                    cur.execute(
                        "SELECT COALESCE(balance, 0) FROM portfolio WHERE user_id = %s",
                        (user_id,),
                    )
                row = cur.fetchone()
        conn.close()
        return float(row[0]) if row else 0.0
    except Exception as e:
        log_error("get_portfolio_balance failed: %s" % e)
        return 0.0


def apply_portfolio_pl(user_id, pl_amount, strategy_version=None):
    """Apply AutoBot P/L to the shared balance and the matching engine balance.

    The shared balance supports an overall portfolio view. Engine-specific
    balances and tagged snapshots keep the Portfolio charts and daily/weekly
    P/L in sync. Legacy/unknown strategy labels still update the shared balance
    and are logged as LEGACY/neutral rather than being misattributed.
    """
    if not DATABASE_URL:
        return
    try:
        sv = _normalize_strategy_version(strategy_version)
        conn = get_db_connection()
        with conn:
            with conn.cursor() as cur:
                cur.execute(
                    """INSERT INTO portfolio (user_id, balance, balance_v2, balance_v3, updated_at)
                       VALUES (%s, 0, 0, 0, NOW())
                       ON CONFLICT (user_id) DO UPDATE SET updated_at = NOW()""",
                    (user_id,),
                )
                if sv == "V2":
                    cur.execute(
                        """UPDATE portfolio SET
                             balance = COALESCE(balance, 0) + %s,
                             balance_v2 = COALESCE(balance_v2, balance, 0) + %s,
                             updated_at = NOW()
                           WHERE user_id = %s""",
                        (pl_amount, pl_amount, user_id),
                    )
                    log_sv = "V2"
                elif sv == "V3":
                    cur.execute(
                        """UPDATE portfolio SET
                             balance = COALESCE(balance, 0) + %s,
                             balance_v3 = COALESCE(balance_v3, 0) + %s,
                             updated_at = NOW()
                           WHERE user_id = %s""",
                        (pl_amount, pl_amount, user_id),
                    )
                    log_sv = "V3"
                else:
                    cur.execute(
                        """UPDATE portfolio SET balance = COALESCE(balance, 0) + %s,
                             updated_at = NOW() WHERE user_id = %s""",
                        (pl_amount, user_id),
                    )
                    log_sv = None

                if log_sv:
                    cur.execute(
                        f"SELECT COALESCE(balance_{'v2' if log_sv == 'V2' else 'v3'}, 0) FROM portfolio WHERE user_id = %s",
                        (user_id,),
                    )
                else:
                    cur.execute("SELECT COALESCE(balance, 0) FROM portfolio WHERE user_id = %s", (user_id,))
                row = cur.fetchone()
                new_balance = row[0] if row else 0
                cur.execute(
                    "INSERT INTO portfolio_balance_log (user_id, balance, strategy_version) VALUES (%s, %s, %s)",
                    (user_id, new_balance, log_sv),
                )
        conn.close()
    except Exception as e:
        log_error("apply_portfolio_pl failed: %s" % e)


def get_auto_trading_users(strategy_version=None):
    """Return AutoBot users for the legacy Engine A execution path only.

    Gold Reversal Scalper is managed by its independent Gold paper-trading
    runner and must never create generic auto_trades rows. Engine B AutoBot
    execution is retired; legacy settings columns remain in the database only
    for backward compatibility and are deliberately ignored here.
    """
    if not DATABASE_URL:
        return []
    sv = _normalize_strategy_version(strategy_version) if strategy_version else None
    if sv == "V3":
        return []
    try:
        conn = get_db_connection()
        with conn:
            with conn.cursor() as cur:
                if sv == "V2":
                    try:
                        cur.execute("""
                            SELECT user_id,
                                   COALESCE(auto_trading_v2_risk_pct, auto_trading_risk_pct, 1.0),
                                   0
                            FROM user_settings
                            WHERE COALESCE(auto_trading_v2_enabled, auto_trading_enabled, false) = true
                        """)
                        rows = cur.fetchall()
                    except Exception:
                        cur.execute("""
                            SELECT user_id, COALESCE(auto_trading_risk_pct, 1.0), 0
                            FROM user_settings
                            WHERE COALESCE(auto_trading_enabled, false) = true
                        """)
                        rows = cur.fetchall()
                else:
                    cur.execute("""
                        SELECT user_id, COALESCE(auto_trading_risk_pct, 1.0), 0
                        FROM user_settings
                        WHERE COALESCE(auto_trading_enabled, false) = true
                    """)
                    rows = cur.fetchall()
        conn.close()
        return rows
    except Exception as e:
        log_error("Failed to fetch AutoBot users (sv=%s): %s" % (sv, e))
        return []


# ==========================================================
# FOREX LOT SIZING (MT5-style)
# ==========================================================
# Reference data needed to turn a lot size into a real dollar figure.
# pip_size: the price movement that counts as "1 pip" for this pair.
# contract_size: units per 1.00 (standard) lot.
# quote_is_usd: True when the quote currency IS USD (EUR/USD, XAU/USD -
# gold priced in USD) so price differences are already in USD terms.
# False means the quote currency is JPY. Convert JPY P/L/risk to USD
# using a USD/JPY quote fetched at sizing time; if unavailable, skip sizing
# instead of using the traded pair's entry price as the wrong conversion.
# min_volume / volume_step / max_volume: MT5-style volume constraints.
# Do not force a fixed micro-lot (e.g. 0.001); size from risk%, then
# validate against these rules.
FOREX_CONTRACT_INFO = {
    "EUR/USD": {
        "pip_size": 0.0001, "contract_size": 100000, "quote_is_usd": True,
        "quote_currency": "USD", "min_volume": 0.01, "volume_step": 0.01, "max_volume": 100.0,
    },
    "GBP/USD": {
        "pip_size": 0.0001, "contract_size": 100000, "quote_is_usd": True,
        "quote_currency": "USD", "min_volume": 0.01, "volume_step": 0.01, "max_volume": 100.0,
    },
    "GBP/JPY": {
        "pip_size": 0.01, "contract_size": 100000, "quote_is_usd": False,
        "quote_currency": "JPY", "min_volume": 0.01, "volume_step": 0.01, "max_volume": 100.0,
    },
    "USD/JPY": {
        "pip_size": 0.01, "contract_size": 100000, "quote_is_usd": False,
        "quote_currency": "JPY", "min_volume": 0.01, "volume_step": 0.01, "max_volume": 100.0,
    },
    "XAU/USD": {
        "pip_size": 0.01, "contract_size": 100, "quote_is_usd": True,
        "quote_currency": "USD", "min_volume": 0.01, "volume_step": 0.01, "max_volume": 100.0,
    },
}


def compute_lot_sizing(pair, entry, sl, balance, risk_pct, quote_to_usd_rate=None):
    """
    Returns {"lot_size", "position_size", "risk_amount"} for a forex
    pair, or None if this pair isn't forex (caller falls back to the
    existing risk%-only sizing for crypto) or the trade can't be sized
    safely at all.

    Pure risk-based lot sizing using SmartFX's existing Entry and SL
    only — never invents levels:

      risk_amount = balance * (risk_pct / 100)
      dollar_risk_per_1_lot = f(contract_size, |entry - SL|, quote currency)
      raw_lot = risk_amount / dollar_risk_per_1_lot
      lot = floor(raw_lot to volume_step)

    If the risk-safe lot is below broker min_volume, use min_volume only
    when that minimum lot's dollar risk is still within the user's
    risk budget (balance * risk_pct/100). Otherwise skip the trade —
    never increase risk just to meet the broker minimum.
    Still respects volume_step and max_volume.
    """
    info = FOREX_CONTRACT_INFO.get(pair)
    if not info:
        return None

    try:
        entry = float(entry)
        sl = float(sl)
        balance = float(balance)
        risk_pct = float(risk_pct)
    except (TypeError, ValueError):
        return None

    sl_distance = abs(entry - sl)
    if sl_distance <= 0 or balance <= 0 or risk_pct <= 0:
        return None

    contract_size = float(info["contract_size"])
    quote_is_usd = bool(info["quote_is_usd"])
    # For JPY-quoted pairs, the quote-currency risk must be converted
    # with USD/JPY (JPY per USD), not the traded pair's entry price.
    if not quote_is_usd:
        try:
            quote_to_usd_rate = float(quote_to_usd_rate)
        except (TypeError, ValueError):
            return None
        if quote_to_usd_rate <= 0:
            return None
    min_volume = float(info.get("min_volume", 0.01))
    volume_step = float(info.get("volume_step", 0.01))
    max_volume = float(info.get("max_volume", 100.0))

    if volume_step <= 0 or min_volume <= 0:
        return None

    def dollar_risk_for_lot(lot):
        units = lot * contract_size
        risk_in_quote_ccy = units * sl_distance
        return risk_in_quote_ccy if quote_is_usd else risk_in_quote_ccy / quote_to_usd_rate

    risk_ceiling = balance * (risk_pct / 100.0)
    risk_per_full_lot = dollar_risk_for_lot(1.0)
    if risk_per_full_lot <= 0:
        return None

    # Ideal lot from risk budget, then floor to a valid volume step.
    raw_lot = risk_ceiling / risk_per_full_lot
    steps = math.floor(raw_lot / volume_step + 1e-12)
    lot = round(steps * volume_step, 8)

    # Below broker minimum: use min_volume if the account can cover
    # the dollar risk of that minimum lot; otherwise skip.
    if lot < min_volume:
        min_lot_risk = dollar_risk_for_lot(min_volume)
        # Never force min lot if it would exceed the user's risk budget
        if min_lot_risk > risk_ceiling + 1e-9:
            return None
        # Also require balance can cover that risk
        if min_lot_risk > balance + 1e-9:
            return None
        lot = min_volume

    if lot > max_volume:
        lot = max_volume

    # Final guard: floor/step rounding must not exceed risk budget
    final_risk = dollar_risk_for_lot(lot)
    if final_risk > risk_ceiling + 1e-6:
        # Step down one volume_step if possible
        stepped = round(max(lot - volume_step, 0.0), 8)
        if stepped >= min_volume and dollar_risk_for_lot(stepped) <= risk_ceiling + 1e-6:
            lot = stepped
            final_risk = dollar_risk_for_lot(lot)
        else:
            return None

    units = lot * contract_size
    # Folding the USD-conversion into position_size here means the
    # existing close-price P/L formula (position_size * price_diff)
    # keeps working completely unchanged for forex too - no separate
    # P/L math needed per pair at close time.
    position_size = units if quote_is_usd else units / quote_to_usd_rate

    return {
        "lot_size": lot,
        "position_size": position_size,
        "risk_amount": dollar_risk_for_lot(lot),
    }



# ==========================================================
# SHARED AUTOBOT ENTRY / EXIT MANAGEMENT
# ==========================================================

def open_auto_trades_for_signal(pair, market_type, direction, entry, sl, tp1, tp2, tp3, signal_id, strategy_version="CORE", strategy_variant=None):
    """
    Shared position-sizing and persistence path for a connected strategy. New
    auto-trade entries remain paused until the strategy-neutral AutoBot settings
    contract is reconnected; existing positions continue through close management.

    Forex pairs (see FOREX_CONTRACT_INFO) are sized in lots via pure
    risk-based calculation: (balance * risk%) / dollar risk per 1.00 lot
    from SmartFX's Entry/SL, floored to volume_step. If that is below
    min_volume (0.01), the broker minimum is used when balance can cover
    that lot's risk. Crypto pairs keep the original balance*risk% /
    SL-distance sizing, since "lots" aren't a crypto concept.
    """
    if not DATABASE_URL:
        return

    strategy_version = _normalize_strategy_version(strategy_version) or "CORE"

    sl_distance = abs(entry - sl)
    if sl_distance <= 0:
        log_error(f"Auto-trade skipped for Signal #{signal_id}: SL distance is zero.")
        return

    users = get_auto_trading_users(strategy_version=strategy_version)
    if not users:
        return

    try:
        conn = get_db_connection()
        with conn:
            with conn.cursor() as cur:
                for user_id, risk_pct, _legacy_balance in users:
                    balance = get_portfolio_balance(user_id, strategy_version=strategy_version)
                    if not balance or balance <= 0:
                        # Risk is a % of balance - a $0 or unset
                        # balance has nothing meaningful to risk, so
                        # skip rather than open a zero-size position.
                        continue

                    balance = float(balance)
                    risk_pct = float(risk_pct)
                    quote_to_usd_rate = None
                    contract_info = FOREX_CONTRACT_INFO.get(pair, {})
                    if not contract_info.get("quote_is_usd", True):
                        try:
                            quote_to_usd_rate = get_current_price("USD/JPY", "forex")
                        except Exception as conversion_error:
                            log_error(
                                f"Skipping {pair} AutoBot sizing for user {user_id}: "
                                f"USD/JPY conversion unavailable ({conversion_error})"
                            )
                            continue
                    lot_sizing = compute_lot_sizing(
                        pair, entry, sl, balance, risk_pct,
                        quote_to_usd_rate=quote_to_usd_rate,
                    )

                    if lot_sizing:
                        lot_size = lot_sizing["lot_size"]
                        position_size = lot_sizing["position_size"]
                        risk_amount = lot_sizing["risk_amount"]
                    elif pair in FOREX_CONTRACT_INFO:
                        # Forex pair but sizing returned None (e.g. invalid
                        # levels, or balance too small for min_volume risk).
                        continue
                    else:
                        # Crypto - unchanged balance*risk%/SL-distance sizing.
                        lot_size = None
                        risk_amount = balance * (risk_pct / 100.0)
                        position_size = risk_amount / sl_distance

                    cur.execute("""
                        INSERT INTO auto_trades
                            (user_id, signal_id, pair, market_type, direction,
                             entry, sl, tp1, tp2, tp3, risk_pct, risk_amount,
                             position_size, lot_size, strategy_version, strategy_variant)
                        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                        ON CONFLICT (user_id, signal_id) DO NOTHING
                    """, (
                        user_id, signal_id, pair, market_type, direction,
                        entry, sl, tp1, tp2, tp3, risk_pct, risk_amount,
                        position_size, lot_size, strategy_version, strategy_variant,
                    ))
        conn.close()
    except Exception as e:
        log_error(f"Failed to open auto-trades for Signal #{signal_id}: {e}")


def close_auto_trades_for_signal(signal_id, outcome, final_level=None, exit_price=None):
    """Finalize AutoBot positions exactly once, atomically with portfolio P/L.

    Legacy multi-target positions retain their TP allocation rules. Engine B
    supplies its actual paper-engine exit price, so reversal/time-limit closes
    are booked at the real exit rather than being misreported as TP1 or SL.
    A true breakeven or expiry has zero P/L. The row lock + OPEN predicate prevents
    concurrent/repeated monitor calls from applying the same P/L twice.

    Historical balances are not recalculated or rewritten by this function.
    """
    if not DATABASE_URL:
        return

    outcome = str(outcome or "").upper()
    if outcome not in ("WIN", "LOSS", "EXPIRED", "BREAKEVEN"):
        log_error("Auto-trade close ignored for Signal #%s: invalid outcome %s" % (signal_id, outcome))
        return

    try:
        conn = get_db_connection()
        with conn:
            with conn.cursor() as cur:
                cur.execute("""
                    SELECT id, user_id, direction, entry, sl, tp1, tp2, tp3,
                           position_size, strategy_version
                    FROM auto_trades
                    WHERE signal_id = %s AND status = 'OPEN'
                    FOR UPDATE
                """, (signal_id,))
                open_trades = cur.fetchall()

                for row in open_trades:
                    (trade_id, user_id, direction, entry, sl, tp1, tp2, tp3,
                     position_size, trade_sv) = row
                    entry = float(entry or 0)
                    position_size = float(position_size or 0)
                    direction = str(direction or "BUY").upper()
                    trade_sv = _normalize_strategy_version(trade_sv) or "V2"

                    def pnl_at(price):
                        if price is None:
                            return 0.0
                        delta = float(price) - entry
                        return position_size * (delta if direction == "BUY" else -delta)

                    if outcome in ("EXPIRED", "BREAKEVEN"):
                        pl_amount = 0.0
                    elif exit_price is not None:
                        # Engine B's paper runner can close at a reversal or time limit,
                        # not only at the original SL/TP. Mirror its actual exit price.
                        pl_amount = pnl_at(exit_price)
                    elif outcome == "LOSS":
                        pl_amount = pnl_at(sl)
                    else:
                        level = str(final_level or "TP1").upper()
                        if level == "TP3" and tp3 is not None:
                            pl_amount = 0.50 * pnl_at(tp1) + 0.20 * pnl_at(tp2) + 0.30 * pnl_at(tp3)
                        elif level == "TP2" and tp2 is not None:
                            pl_amount = 0.50 * pnl_at(tp1) + 0.50 * pnl_at(tp2)
                        else:
                            # TP1 reached; any still-open allocation is
                            # finalized at TP1 when the tracking window ends.
                            pl_amount = pnl_at(tp1)
                            level = "TP1"
                        final_level = level

                    # Claim this row before changing the portfolio. Because
                    # the status predicate is repeated in UPDATE, retries and
                    # concurrent workers cannot apply P/L twice.
                    cur.execute("""
                        UPDATE auto_trades
                        SET status = %s, final_level = %s, pl_amount = %s,
                            closed_at = NOW(), final_pl_applied = TRUE,
                            outcome_type = %s,
                            management_stage = %s,
                            partial_pct = CASE WHEN %s = 'WIN' THEN
                                CASE WHEN strategy_version = 'V3' THEN 100
                                     WHEN %s IN ('TP3', 'REVERSAL', 'TIMEOUT') THEN 100
                                     WHEN %s = 'TP2' THEN 70 ELSE 50 END
                                ELSE 0 END
                        WHERE id = %s AND status = 'OPEN'
                        RETURNING id
                    """, (outcome, final_level, pl_amount, outcome,
                          "FINALIZED", outcome, final_level, final_level, trade_id))
                    if not cur.fetchone():
                        continue

                    # Keep portfolio balance, strategy balance and snapshot
                    # in the same transaction as the trade closure.
                    if pl_amount:
                        cur.execute("""
                            INSERT INTO portfolio (user_id, balance, balance_v2, balance_v3, updated_at)
                            VALUES (%s, 0, 0, 0, NOW())
                            ON CONFLICT (user_id) DO NOTHING
                        """, (user_id,))
                        if trade_sv == "V2":
                            cur.execute("""
                                UPDATE portfolio SET
                                    balance = COALESCE(balance, 0) + %s,
                                    balance_v2 = COALESCE(balance_v2, balance, 0) + %s,
                                    updated_at = NOW()
                                WHERE user_id = %s RETURNING balance_v2
                            """, (pl_amount, pl_amount, user_id))
                            log_sv = "V2"
                        elif trade_sv == "V3":
                            cur.execute("""
                                UPDATE portfolio SET
                                    balance = COALESCE(balance, 0) + %s,
                                    balance_v3 = COALESCE(balance_v3, 0) + %s,
                                    updated_at = NOW()
                                WHERE user_id = %s RETURNING balance_v3
                            """, (pl_amount, pl_amount, user_id))
                            log_sv = "V3"
                        else:
                            cur.execute("""
                                UPDATE portfolio SET balance = COALESCE(balance, 0) + %s,
                                    updated_at = NOW()
                                WHERE user_id = %s RETURNING balance
                            """, (pl_amount, user_id))
                            log_sv = None
                        balance_row = cur.fetchone()
                        new_balance = balance_row[0] if balance_row else 0
                        cur.execute("""
                            INSERT INTO portfolio_balance_log
                                (user_id, balance, strategy_version)
                            VALUES (%s, %s, %s)
                        """, (user_id, new_balance, log_sv))
        conn.close()
    except Exception as e:
        log_error("Failed to close AutoBot trades for Signal #%s: %s" % (signal_id, e))


def send_push_to_all(alert_type, title, body, url="dashboard.html"):
    """
    Sends one push notification to every device subscribed to this
    alert_type. A subscription that comes back expired/invalid (the
    browser unsubscribed, or the person cleared site data) is deleted
    right away instead of being retried forever.
    """
    if not PUSH_AVAILABLE:
        log_info("Push notification skipped: pywebpush not installed.")
        return
    if not VAPID_PRIVATE_KEY:
        log_info("Push notification skipped: VAPID_PRIVATE_KEY not set.")
        return

    targets = get_push_targets(alert_type)
    if not targets:
        return

    payload = json.dumps({"title": title, "body": body, "url": url})

    for sub_id, endpoint, p256dh, auth in targets:
        try:
            webpush(
                subscription_info={
                    "endpoint": endpoint,
                    "keys": {"p256dh": p256dh, "auth": auth},
                },
                data=payload,
                vapid_private_key=VAPID_PRIVATE_KEY,
                vapid_claims={"sub": VAPID_CLAIMS_EMAIL},
            )
        except WebPushException as e:
            status = e.response.status_code if e.response is not None else None
            if status in (404, 410):
                # Subscription no longer valid on the browser's end -
                # clean it up so we stop trying it every time.
                delete_push_subscription(sub_id)
            else:
                log_error(f"Push send failed ({alert_type}) to subscription {sub_id}: {e}")
        except Exception as e:
            log_error(f"Unexpected push error ({alert_type}) to subscription {sub_id}: {e}")


def request_with_retry(method, url, retries=1, backoff_seconds=2, timeout=REQUEST_TIMEOUT, **kwargs):
    """
    Makes an HTTP request and retries once (by default) before giving up.
    This stops a single slow/blip API response from immediately counting
    as a logged error - only a failure that persists through the retry
    gets logged.
    """
    last_exception = None

    for attempt in range(retries + 1):
        try:
            # Limit every actual Twelve Data HTTP attempt, including retries.
            # This keeps retry attempts inside the same rolling-window limit.
            if "api.twelvedata.com" in str(url).lower():
                twelvedata_rate_limit()
                twelvedata_daily_budget_guard()
            resp = requests.request(method, url, timeout=timeout, **kwargs)
            resp.raise_for_status()
            return resp
        except Exception as e:
            last_exception = e
            if attempt < retries:
                time.sleep(backoff_seconds)

    raise last_exception


# ==========================================================
# MARKET DATA - KRAKEN (CRYPTO)
# ==========================================================
# Kraken's public endpoints need no API key and aren't blocked on
# cloud hosts the way Binance is.

def fetch_kraken_ohlc(symbol, interval_minutes):
    url = "https://api.kraken.com/0/public/OHLC"
    params = {"pair": symbol, "interval": interval_minutes}

    resp = request_with_retry("GET", url, params=params)
    data = resp.json()

    if data.get("error"):
        raise ValueError(f"Kraken error for {symbol}: {data['error']}")

    result = data["result"]
    pair_key = next(k for k in result.keys() if k != "last")
    rows = result[pair_key]

    candles = []
    for row in rows:
        candles.append({
            "time": row[0],
            "open": float(row[1]),
            "high": float(row[2]),
            "low": float(row[3]),
            "close": float(row[4]),
            "volume": float(row[6]),
        })

    return candles


def fetch_kraken_price(symbol):
    url = "https://api.kraken.com/0/public/Ticker"
    params = {"pair": symbol}

    resp = request_with_retry("GET", url, params=params)
    data = resp.json()

    if data.get("error"):
        raise ValueError(f"Kraken ticker error for {symbol}: {data['error']}")

    result = data["result"]
    pair_key = next(iter(result.keys()))
    return float(result[pair_key]["c"][0])


# ==========================================================
# MARKET DATA - TWELVEDATA (FOREX)
# ==========================================================

TWELVEDATA_MAX_CALLS_PER_MINUTE = 8
# Leave a safety margin below the nominal 800-credit/day allowance. Override
# only if the account's actual plan/credit allowance is known.
try:
    TWELVEDATA_MAX_CALLS_PER_DAY = max(1, int(os.environ.get("TWELVEDATA_MAX_CALLS_PER_DAY", "760")))
except (TypeError, ValueError):
    TWELVEDATA_MAX_CALLS_PER_DAY = 760

_twelvedata_call_times = []
_twelvedata_daily_call_times = []
_twelvedata_rate_lock = threading.Lock()
_twelvedata_daily_lock = threading.Lock()


def twelvedata_daily_budget_guard():
    """Conservatively cap outbound Twelve Data attempts over a rolling 24 hours.

    The guard counts retries as outbound attempts. It is process-local; durable
    cross-restart accounting can be added alongside the Supabase cleanup, once
    the usage-log schema is agreed.
    """
    now = time.time()
    with _twelvedata_daily_lock:
        cutoff = now - 86400
        while _twelvedata_daily_call_times and _twelvedata_daily_call_times[0] <= cutoff:
            _twelvedata_daily_call_times.pop(0)
        if len(_twelvedata_daily_call_times) >= TWELVEDATA_MAX_CALLS_PER_DAY:
            raise RuntimeError(
                "Twelve Data daily safety budget reached (%s attempts / rolling 24h); "
                "request blocked to preserve remaining API credits." % TWELVEDATA_MAX_CALLS_PER_DAY
            )
        _twelvedata_daily_call_times.append(now)


def twelvedata_rate_limit():
    """
    Guarantees no more than TWELVEDATA_MAX_CALLS_PER_MINUTE calls go out
    to TwelveData in any rolling 60-second window, blocking (sleeping)
    if needed before letting a call through.

    The fixed delays elsewhere (FOREX_INNER_CALL_DELAY_SECONDS,
    FOREX_PAIR_DELAY_SECONDS) space calls out during a normal scan, but
    they don't actually enforce the limit - right after a restart the
    in-memory trend cache is empty, so all 4 forex pairs need a fresh
    trend + 1H + 15M fetch (12 calls) fired in quick succession, which
    was enough to exceed 8 calls/minute and trigger 429 "Too Many
    Requests" errors. This limiter is a hard backstop that holds true
    regardless of restarts, cache state, or timing changes elsewhere.
    """
    global _twelvedata_call_times

    while True:
        now = time.time()
        with _twelvedata_rate_lock:
            _twelvedata_call_times = [t for t in _twelvedata_call_times if now - t < 60]
            if len(_twelvedata_call_times) < TWELVEDATA_MAX_CALLS_PER_MINUTE:
                _twelvedata_call_times.append(now)
                return
            oldest = _twelvedata_call_times[0]

        wait = 60 - (now - oldest) + 0.5
        time.sleep(max(wait, 0.5))


def fetch_twelvedata_candles(symbol, interval, outputsize=CANDLE_LIMIT):
    url = "https://api.twelvedata.com/time_series"
    params = {
        "symbol": symbol,
        "interval": interval,
        "outputsize": outputsize,
        "apikey": TWELVEDATA_API_KEY,
        # Without this, TwelveData defaults to the exchange's local
        # timezone, not UTC - but parse_candle_time() and the rest of
        # the bot assume every timestamp it receives is already UTC.
        # That mismatch is what caused the "future-timestamped candle"
        # errors (an entire batch of real candles all shifted by a
        # fixed offset looks like it's ahead of "now"), and very likely
        # also fed subtly shifted candle data into ATR calculations -
        # a plausible root cause of the abnormal XAU/USD ATR readings.
        "timezone": "UTC",
    }

    resp = request_with_retry("GET", url, params=params, timeout=REQUEST_TIMEOUT + 5)
    data = resp.json()

    if "values" not in data:
        raise ValueError(f"TwelveData error for {symbol}: {data}")

    values = list(reversed(data["values"]))  # oldest -> newest

    candles = []
    for v in values:
        candles.append({
            "time": v["datetime"],
            "open": float(v["open"]),
            "high": float(v["high"]),
            "low": float(v["low"]),
            "close": float(v["close"]),
            "volume": float(v.get("volume") or 0),
        })

    return candles


def fetch_twelvedata_price(symbol):
    url = "https://api.twelvedata.com/price"
    params = {"symbol": symbol, "apikey": TWELVEDATA_API_KEY}
    resp = request_with_retry("GET", url, params=params)
    data = resp.json()
    return float(data["price"])


# ==========================================================
# MARKET DATA DISPATCH
# ==========================================================

def get_candles(pair, timeframe, market_type, use_cache=True):
    """Shared market-data owner for strategies and trade monitoring.

    Cache hits avoid provider calls; in-flight deduplication prevents concurrent
    duplicate requests; forex fetches use the Twelve Data rate/credit controls.
    Crypto BTC uses Kraken and does not consume Twelve Data credits.
    """
    cache_key = f"{pair}_{timeframe}_{market_type}"
    ttl = OHLC_CACHE_SECONDS.get(timeframe, 900)

    if use_cache:
        with state_lock:
            hit = ohlc_cache.get(cache_key)
        if hit and (time.time() - hit["fetched_at"]) < ttl and hit.get("candles"):
            return hit["candles"]

    # In-flight dedupe: if another thread is already fetching this key, wait
    leader = False
    event = None
    with ohlc_inflight_lock:
        if cache_key in ohlc_inflight:
            event = ohlc_inflight[cache_key]
        else:
            event = threading.Event()
            ohlc_inflight[cache_key] = event
            leader = True

    if not leader:
        event.wait(timeout=60)
        with state_lock:
            hit = ohlc_cache.get(cache_key)
        if hit and hit.get("candles"):
            return hit["candles"]
        return None

    candles = None
    try:
        if market_type == "crypto":
            kraken_symbol = CRYPTO_SYMBOL_MAP[pair]
            interval = KRAKEN_INTERVAL_MAP[timeframe]
            candles = fetch_kraken_ohlc(kraken_symbol, interval)
        else:
            log_info(f"[DATA-SCHEDULER] {pair} {timeframe} refresh due (cache miss)")
            interval = TWELVEDATA_INTERVAL_MAP[timeframe]
            candles = fetch_twelvedata_candles(pair, interval, CANDLE_LIMIT)

        if candles:
            with state_lock:
                ohlc_cache[cache_key] = {"candles": candles, "fetched_at": time.time()}
                if market_type == "forex" and timeframe in ("1h", "15m", "5m", "1m", "4h"):
                    forex_candle_cache[f"{pair}_{timeframe}"] = candles
        else:
            log_error(f"[DATA-SCHEDULER] {pair} {timeframe} fetch returned empty")
    except Exception as e:
        log_error(f"[DATA-SCHEDULER] {pair} {timeframe} fetch failed: {e}")
        # Keep last valid cache if any
        with state_lock:
            hit = ohlc_cache.get(cache_key)
        if hit and hit.get("candles"):
            candles = hit["candles"]
    finally:
        with ohlc_inflight_lock:
            ohlc_inflight.pop(cache_key, None)
        event.set()

    return candles


def get_current_price(pair, market_type):
    if market_type == "crypto":
        return fetch_kraken_price(CRYPTO_SYMBOL_MAP[pair])

    now = time.time()
    with state_lock:
        cached = forex_price_cache.get(pair)

    if cached and (now - cached["fetched_at"] < FOREX_PRICE_CACHE_SECONDS):
        return cached["price"]

    # Coalesce concurrent cache misses: one provider request per pair refresh.
    leader = False
    with forex_price_inflight_lock:
        request_state = forex_price_inflight.get(pair)
        if request_state is None:
            request_state = {
                "event": threading.Event(),
                "price": None,
                "error": None,
            }
            forex_price_inflight[pair] = request_state
            leader = True

    if not leader:
        if not request_state["event"].wait(timeout=REQUEST_TIMEOUT + 30):
            raise TimeoutError(
                f"Timed out waiting for concurrent price refresh for {pair}"
            )
        if request_state["error"] is not None:
            raise RuntimeError(
                f"Concurrent price refresh failed for {pair}"
            ) from request_state["error"]
        if request_state["price"] is not None:
            return request_state["price"]
        raise RuntimeError(
            f"Concurrent price refresh returned no price for {pair}"
        )

    try:
        price = fetch_twelvedata_price(pair)
        with state_lock:
            forex_price_cache[pair] = {
                "price": price,
                "fetched_at": time.time(),
            }
        request_state["price"] = price
        return price
    except Exception as exc:
        request_state["error"] = exc
        raise
    finally:
        with forex_price_inflight_lock:
            if forex_price_inflight.get(pair) is request_state:
                forex_price_inflight.pop(pair, None)
        request_state["event"].set()


def is_forex_open():
    now = datetime.utcnow()
    weekday = now.weekday()  # Monday=0 ... Sunday=6

    if weekday == 5:
        return False  # Saturday: closed all day

    if weekday == 6:
        return now.hour >= 22  # Sunday: opens ~22:00 UTC

    if weekday == 4 and now.hour >= 22:
        return False  # Friday: closes ~22:00 UTC

    return True


# ==========================================================
# SIGNAL ID
# ==========================================================

def get_next_signal_id():
    global signal_id_counter
    with state_lock:
        signal_id_counter += 1
        return f"{signal_id_counter:04d}"


def seed_signal_id_counter():
    """
    On every startup, signal_id_counter used to reset to 0 in memory,
    so IDs always restarted at #0001 after a redeploy - colliding with
    IDs already saved in the database from before that redeploy. Since
    signal_id is the database's PRIMARY KEY and inserts use
    ON CONFLICT (signal_id) DO NOTHING, every one of those colliding
    signals was silently skipped - no error, no log line, it just
    never got saved. This is why the signals table appeared "frozen"
    after a redeploy even though new signals kept posting to Telegram
    fine.

    This reads the highest signal_id already in the database and
    continues counting from there, so IDs stay unique across any
    number of redeploys. Safe to call even if the table is empty or
    the database is temporarily unreachable - falls back to starting
    at 0 (so the first signal sent is #0001), same as before.
    """
    global signal_id_counter

    if not DATABASE_URL:
        return

    try:
        conn = get_db_connection()
        with conn:
            with conn.cursor() as cur:
                cur.execute("""
                    SELECT signal_id FROM signals
                    ORDER BY (signal_id::INTEGER) DESC
                    LIMIT 1
                """)
                row = cur.fetchone()
        conn.close()

        if row:
            with state_lock:
                signal_id_counter = int(row[0])
            log_info(f"Signal ID counter resumed from database at #{row[0]} (next signal will be #{int(row[0]) + 1:04d}).")
        else:
            log_info("No existing signals found in database - signal ID counter starting fresh at #0001.")

    except Exception as e:
        log_error(f"Could not resume signal ID counter from database, starting from 0: {e}")


# ==========================================================
# SIGNAL MESSAGE FORMATTING
# ==========================================================

def format_signal_message(pair, timeframe, result, trend, signal_id, market_type, strategy_version="CORE"):
    """Format a strategy-neutral signal message for private validation alerts."""
    direction = result.get("direction") if isinstance(result.get("direction"), str) else trend
    if isinstance(direction, str) and "BUY" in direction.upper():
        dir_label = "BUY"
    elif isinstance(direction, str) and "SELL" in direction.upper():
        dir_label = "SELL"
    else:
        dir_label = str(direction)
    conf = result.get("confidence")
    lines = [
        f"📡 *SmartFX Signal #{signal_id}*", "",
        f"*{pair}* · {dir_label} · {timeframe}", "",
        f"📍 Entry: `{result['entry']}`", f"🛑 SL: `{result['sl']}`",
        f"🎯 TP1: `{result['tp1']}`", f"🎯 TP2: `{result.get('tp2')}`",
    ]
    tp2, tp3 = result.get("tp2"), result.get("tp3")
    if tp3 is not None and (tp2 is None or abs(float(tp3) - float(tp2)) > 1e-12):
        lines.append(f"🎯 TP3: `{tp3}`")
    lines.extend([""])
    if conf is not None:
        lines.append(f"📊 Confidence: `{conf}%`")
        lines.append("")
    lines.append("_Manage risk. Not financial advice._")
    return "\n".join(lines)



def _signal_state_key(pair, timeframe, strategy_version="CORE"):
    """F4: PAIR_TIMEFRAME_STRATEGY so V2/V3 last_signals do not collide."""
    return f"{pair}_{timeframe}_{strategy_version}"


def is_duplicate_signal(pair, timeframe, direction, strategy_version="CORE"):
    """Strategy-aware duplicate check. Default V2 preserves V2 path behavior."""
    key = _signal_state_key(pair, timeframe, strategy_version)
    with state_lock:
        return last_signals.get(key) == direction


def store_last_signal(pair, timeframe, direction, strategy_version="CORE"):
    key = _signal_state_key(pair, timeframe, strategy_version)
    with state_lock:
        last_signals[key] = direction


def is_pair_in_cooldown(pair, strategy_version=None):
    """Shared pair-wide cooldown; legacy strategy tags do not create separate lanes."""
    now = time.time()
    with state_lock:
        last_time = last_pair_signal_time.get(pair)
        if last_time is None:
            last_time = max((v for k, v in last_pair_signal_time.items() if k.startswith(pair + "_")), default=None)
    return False if last_time is None else (now - last_time) < PAIR_COOLDOWN_SECONDS


def mark_pair_signal_time(pair, strategy_version="CORE"):
    """Record last signal time for this pair+strategy."""
    sv = _normalize_strategy_version(strategy_version) or "V2"
    key = f"{pair}_{sv}"
    with state_lock:
        last_pair_signal_time[key] = time.time()


# ==========================================================
# TRADE TRACKING
# ==========================================================

def parse_candle_time(time_str):
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(time_str, fmt)
        except (ValueError, TypeError):
            continue
    return None


def check_forex_candles_for_hit(trade):
    """
    Checks the most recently cached candles (from the last scan) for
    this trade's pair/timeframe to see if TP1 or the Stop Loss was
    touched by a candle's high/low range since the trade opened - this
    catches real moves that happened and reversed between the 20-minute
    forex price-cache refreshes, which a single cached closing price
    would otherwise miss entirely.

    NOTE: if a single candle's range touches both TP1 and the Stop
    Loss, we can't know which happened first within that candle - we
    conservatively assume the Stop Loss was hit first, so we never
    overstate a win.

    Returns a tuple: (outcome, trigger_info) where outcome is "WIN",
    "LOSS", or None, and trigger_info is a diagnostic string showing
    the matching candle PLUS a few candles immediately around it, plus
    the overall min/max range of the full cached batch - this makes it
    possible to see whether one candle looks like a bad/glitched data
    point sitting among otherwise-normal neighbors, or whether the
    entire cached batch for that pair is shifted/wrong. All of this
    lands in Supabase, not just server logs, so it's easy to check.
    """

    key = f"{trade['pair']}_{trade['timeframe']}"

    with state_lock:
        candles = list(forex_candle_cache.get(key, []))

    if not candles:
        return None, None

    # FRESHNESS CHECK: if the most recent candle in the cache is
    # noticeably older than expected, the whole cached batch may be
    # stale - internally consistent with itself, but reflecting an
    # earlier point in time than "now" (e.g. the market moved a lot
    # since the last scan, but the cache hasn't caught up yet). A
    # stale-but-self-consistent batch is exactly what caused a real
    # incident: an internally coherent set of candles that simply
    # didn't reflect where the market actually was. Rather than trust
    # it, skip the candle check entirely and let monitor_trades fall
    # back to a fresh live price fetch instead.
    last_candle_time = parse_candle_time(candles[-1].get("time"))
    now = datetime.utcnow()

    # Stale if older than 4x the cache TTL for this TF (or 30 min floor)
    _tf = trade.get("timeframe") or "15m"
    _stale_limit = max(OHLC_CACHE_SECONDS.get(_tf, 300) * 4, 1800)
    stale_issue_key = f"forex-stale-candle|{trade['pair']}|{trade['timeframe']}"
    if last_candle_time is None or (now - last_candle_time).total_seconds() > _stale_limit:
        log_error(
            f"[DATA-ANOMALY] Forex candle cache for {trade['pair']} "
            f"{trade['timeframe']} looks stale (last candle="
            f"{last_candle_time.isoformat() if last_candle_time else 'unknown'}, "
            f"now={now.isoformat()}) - skipping candle check, falling back "
            f"to a fresh live price fetch instead.",
            issue_key=stale_issue_key,
            severity="warning",
        )
        return None, None

    # Resolve the single stable issue when this pair/timeframe cache is fresh again.
    db_resolve_system_issue(stale_issue_key)

    opened_at_value = trade.get("opened_at") or trade.get("tracking_started_at") or trade.get("sent_at")
    if not opened_at_value:
        missing_key = (
            f"forex-candle-missing-opened-at|{trade.get('pair', 'unknown')}|"
            f"{trade.get('timeframe', 'unknown')}"
        )
        log_error(
            f"Forex candle check skipped for {trade.get('pair', 'unknown pair')}: "
            "trade record has no opened_at/tracking timestamp; using live-price fallback.",
            issue_key=missing_key,
            severity="warning",
        )
        return None, None

    try:
        if isinstance(opened_at_value, datetime):
            opened_at = opened_at_value
        else:
            opened_at = datetime.fromisoformat(str(opened_at_value).replace("Z", "+00:00"))
        if opened_at.tzinfo is not None:
            opened_at = opened_at.astimezone(timezone.utc).replace(tzinfo=None)
    except (TypeError, ValueError) as parse_error:
        log_error(
            f"Forex candle check skipped for {trade.get('pair', 'unknown pair')}: "
            f"invalid opened_at value ({parse_error}); using live-price fallback.",
            issue_key=f"forex-candle-invalid-opened-at|{trade.get('pair', 'unknown')}|{trade.get('timeframe', 'unknown')}",
            severity="warning",
        )
        return None, None

    direction = trade["direction"]

    for i, c in enumerate(candles):
        candle_time = parse_candle_time(c.get("time"))

        if candle_time is None or candle_time <= opened_at:
            continue

        # SANITY CHECK: a "completed" candle can never represent a time
        # period that hasn't happened yet. If one shows up with a
        # future timestamp, it's bad/mismatched data (whatever the
        # underlying cause) and must never be trusted to decide a
        # trade's outcome - skip it rather than risk a false result.
        if candle_time > now:
            log_error(
                f"[DATA-ANOMALY] Skipped a future-timestamped candle for "
                f"{trade['pair']} {trade['timeframe']}: candle_time="
                f"{candle_time.isoformat()} is after current time={now.isoformat()}"
            )
            continue

        hit_sl = (
            (direction == "BUY" and c["low"] <= trade["sl"])
            or (direction == "SELL" and c["high"] >= trade["sl"])
        )
        hit_tp1 = (
            (direction == "BUY" and c["high"] >= trade["tp1"])
            or (direction == "SELL" and c["low"] <= trade["tp1"])
        )

        if hit_sl or hit_tp1:
            outcome = "LOSS" if hit_sl else "WIN"

            # A single candle only gives us O/H/L/C, not the order price
            # actually moved within that candle - so if BOTH the SL and
            # TP1 levels fall inside the same candle's range, we genuinely
            # can't tell which was touched first. Defaulting to LOSS is
            # the safe assumption (never overstate a win), but this makes
            # that ambiguous case visible in trigger_info instead of
            # silently treating it the same as a clean, unambiguous SL hit.
            both_hit_same_candle = hit_sl and hit_tp1
            ambiguity_tag = ""

            if both_hit_same_candle:
                log_error(
                    f"[AMBIGUOUS-CANDLE] {trade['pair']} {trade['timeframe']} "
                    f"signal touched both SL ({trade['sl']}) and TP1 ({trade['tp1']}) "
                    f"within the same candle (O={c['open']} H={c['high']} L={c['low']} "
                    f"C={c['close']}) - attempting to resolve with 1-minute candles."
                )

                resolved_outcome, resolved_note = resolve_ambiguous_candle_with_finer_data(
                    trade, candle_time
                )

                if resolved_outcome is not None:
                    log_error(
                        f"[AMBIGUOUS-CANDLE] {trade['pair']} {trade['timeframe']} "
                        f"resolved: {resolved_note}"
                    )
                    outcome = resolved_outcome
                    ambiguity_tag = f"AMBIGUOUS_SAME_CANDLE ({resolved_note}) | "
                else:
                    log_error(
                        f"[AMBIGUOUS-CANDLE] {trade['pair']} {trade['timeframe']} "
                        f"couldn't be resolved with 1-minute data - defaulted to LOSS "
                        f"since intrabar order is unknown."
                    )
                    ambiguity_tag = (
                        "AMBIGUOUS_SAME_CANDLE (both SL and TP1 in range - "
                        "1min resolution unavailable, defaulted to LOSS) | "
                    )

            context_start = max(0, i - 3)
            context_end = min(len(candles), i + 4)
            context_candles = candles[context_start:context_end]

            context_str = " || ".join(
                f"[{parse_candle_time(cc.get('time'))}] O={cc['open']} H={cc['high']} "
                f"L={cc['low']} C={cc['close']}"
                + (" <== MATCH" if cc is c else "")
                for cc in context_candles
            )

            all_lows = [cc["low"] for cc in candles]
            all_highs = [cc["high"] for cc in candles]

            trigger = (
                f"{ambiguity_tag}"
                f"forex_candle open={c['open']} high={c['high']} low={c['low']} "
                f"close={c['close']} candle_time={candle_time.isoformat()} "
                f"opened_at={opened_at.isoformat()} | "
                f"CONTEXT: {context_str} | "
                f"FULL_CACHE_RANGE: low={min(all_lows)} high={max(all_highs)} count={len(candles)}"
            )

            return outcome, trigger

    return None, None


def resolve_ambiguous_candle_with_finer_data(trade, candle_time):
    """
    When a single cached 1H/15M candle's range shows both the Stop
    Loss and TP1 as touched, we can't tell which happened first from
    that candle's O/H/L/C alone - this is what caused the GBP/USD
    #0043 case to be logged as a LOSS even though a 1-minute chart
    showed TP1 was actually hit first.

    This fetches 1-minute candles covering that exact candle's time
    window and checks them in order, so the TRUE sequence of events
    can be determined instead of guessing.

    Returns (outcome, note):
      - ("WIN"/"LOSS", note) if resolved (or still ambiguous even at
        1-minute resolution, in which case it stays LOSS by the same
        safe default as before).
      - (None, None) if 1-minute data couldn't be fetched or didn't
        cover the window - caller should fall back to the original
        conservative default.
    """
    window_minutes = TIMEFRAME_MINUTES.get(trade["timeframe"], 60)

    try:
        one_min_candles = fetch_twelvedata_candles(
            trade["pair"], "1min", outputsize=window_minutes + 30
        )
    except Exception as e:
        log_error(
            f"[AMBIGUOUS-CANDLE] Failed to fetch 1-minute candles for "
            f"{trade['pair']} to resolve ambiguity: {e}"
        )
        return None, None

    window_start = candle_time
    window_end = candle_time + timedelta(minutes=window_minutes)
    direction = trade["direction"]

    for c in one_min_candles:
        c_time = parse_candle_time(c.get("time"))

        if c_time is None or c_time < window_start or c_time >= window_end:
            continue

        hit_sl = (
            (direction == "BUY" and c["low"] <= trade["sl"])
            or (direction == "SELL" and c["high"] >= trade["sl"])
        )
        hit_tp1 = (
            (direction == "BUY" and c["high"] >= trade["tp1"])
            or (direction == "SELL" and c["low"] <= trade["tp1"])
        )

        if hit_sl and hit_tp1:
            # Still ambiguous even at 1-minute resolution (rare) - keep
            # the same safe default, but note it was checked further.
            return "LOSS", f"still ambiguous at 1min resolution ({c_time.isoformat()})"

        if hit_sl:
            return "LOSS", f"RESOLVED_VIA_1MIN: SL hit first at {c_time.isoformat()}"

        if hit_tp1:
            return "WIN", f"RESOLVED_VIA_1MIN: TP1 hit first at {c_time.isoformat()}"

    return None, None


def has_active_trade_for_pair(pair, strategy_version=None):
    """Prevent overlapping pre-TP1 risk on the same pair across the shared system."""
    with state_lock:
        return any(t.get("pair") == pair and not t.get("tp1_hit", False) for t in active_trades.values())


def count_active_risk_trades():
    with state_lock:
        return sum(1 for t in active_trades.values() if not t.get("tp1_hit", False))


def resume_open_trades_from_db():
    """
    THE FIX for trades that get stuck OPEN forever after a restart.

    active_trades is a plain in-memory dict - it starts empty every
    time the process restarts (a deploy, a crash, one of Wispbyte's
    free-tier hiccups). Before this fix, any trade that was mid-
    tracking at that moment (TP1 already hit, still watching for
    TP2/TP3/breakeven/expiry) was silently wiped from memory and never
    checked again - it just sat there "OPEN" forever, and its
    auto-trade P/L never applied to the real Portfolio balance either,
    since nothing ever called close_auto_trades_for_signal for it.

    The signals table already has everything needed to rebuild that
    state: `closed_at IS NULL` identifies exactly the set of trades
    that should still be under active tracking, right now, at this
    moment - covering both "hasn't hit TP1 or SL yet" (status=OPEN)
    and "TP1 hit, still watching for TP2/TP3/breakeven/expiry"
    (status=WIN, closed_at still null). tp1_hit/tp2_hit/tp3_hit aren't
    stored as their own columns, but they're fully recoverable from
    status + final_level - a WIN row with closed_at null can only be
    sitting at TP1 or TP2, since a TP3 hit always closes the row
    immediately in the existing close logic.

    Called once, at startup, before the analysis/trade-monitor loops
    start - so trade_monitor_loop picks up exactly where the last
    process left off instead of losing anything.
    """
    if not DATABASE_URL:
        return

    try:
        conn = get_db_connection()
        with conn:
            with conn.cursor() as cur:
                cur.execute("""
                    SELECT signal_id, pair, market_type, timeframe, direction,
                           entry, sl, tp1, tp2, tp3, status, final_level, sent_at,
                           strategy_version, strategy_variant, tracking_started_at
                    FROM signals
                    WHERE closed_at IS NULL
                      AND status IN ('OPEN', 'WIN')
                """)
                rows = cur.fetchall()
        conn.close()
    except Exception as e:
        log_error(f"Failed to resume open trades from database: {e}")
        return

    resumed_count = 0
    for row in rows:
        # New schema returns tracking_started_at separately from original sent_at.
        if len(row) >= 16:
            (signal_id, pair, market_type, timeframe, direction,
             entry, sl, tp1, tp2, tp3, status, final_level, sent_at,
             strategy_version, strategy_variant, tracking_started_at) = row[:16]
        elif len(row) >= 14:
            (signal_id, pair, market_type, timeframe, direction,
             entry, sl, tp1, tp2, tp3, status, final_level, sent_at,
             strategy_version) = row[:14]
            strategy_variant = None
            tracking_started_at = None
        else:
            continue

        tp1_hit = status == "WIN"
        tp2_hit = tp1_hit and final_level == "TP2"

        _sv = _normalize_strategy_version(strategy_version) if strategy_version else None
        # Historical ALCR research rows are not production trades and must not be resumed.
        if _sv == "ALCR":
            continue

        trade = {
            "pair": pair,
            "timeframe": timeframe,
            "market_type": market_type,
            "direction": direction,
            "entry": entry,
            "sl": sl,
            "tp1": tp1,
            "tp2": tp2,
            "tp3": tp3,
            "opened_at": (
                tracking_started_at.isoformat() if hasattr(tracking_started_at, "isoformat")
                else sent_at.isoformat() if hasattr(sent_at, "isoformat")
                else str(tracking_started_at or sent_at)
            ),
            "signal_id": signal_id,
            "strategy_version": _sv,
            "strategy_variant": strategy_variant,
            "tp1_hit": tp1_hit,
            "tp2_hit": tp2_hit,
            "tp3_hit": False,
        }

        trade_id = f"{pair}_{timeframe}_{signal_id}"
        with state_lock:
            active_trades[trade_id] = trade
        resumed_count += 1

    if resumed_count:
        log_info(f"Resumed {resumed_count} still-open trade(s) from the database after restart.")
    else:
        log_info("No open trades to resume from the database.")


def open_trade(pair, timeframe, market_type, direction, result, signal_id, strategy_version="CORE", strategy_variant=None):
    """Track open signal trade; strategy_version stored for dual-engine readiness."""
    trade_id = f"{pair}_{timeframe}_{strategy_version}_{int(time.time() * 1000)}"

    trade = {
        "pair": pair,
        "timeframe": timeframe,
        "market_type": market_type,
        "direction": direction,
        "entry": result["entry"],
        "sl": result["sl"],
        "tp1": result["tp1"],
        "tp2": result["tp2"],
        "tp3": result["tp3"],
        "opened_at": datetime.utcnow().isoformat(),
        "signal_id": signal_id,
        "strategy_version": strategy_version,
        "tp1_hit": False,
        "tp2_hit": False,
        "tp3_hit": False,
        "strategy_variant": strategy_variant or (result.get("strategy_variant") if isinstance(result, dict) else None),
    }

    with state_lock:
        active_trades[trade_id] = trade

    return trade_id


def close_trade(trade_id, trade, outcome, keep_tracking=False, trigger_info=None):
    pair = trade["pair"]

    with state_lock:
        if not keep_tracking:
            active_trades.pop(trade_id, None)

    _sv = _normalize_strategy_version(trade.get("strategy_version")) or "V2"
    _record_outcome_stats(pair, outcome, _sv)

    log_info(f"Trade closed: {pair} {trade['direction']} ({trade['timeframe']}) -> {outcome}")

    # DIAGNOSTIC: exact reason this trade closed, so a repeat of the
    # "instant loss" pattern can be proven from logs instead of
    # reconstructed by hand from screenshots and timestamps.
    try:
        opened_at = datetime.fromisoformat(trade["opened_at"])
        seconds_since_open = (datetime.utcnow() - opened_at).total_seconds()
    except Exception:
        seconds_since_open = None

    log_info(
        f"[DIAGNOSTIC] Signal #{trade.get('signal_id', 'N/A')} closed as {outcome} | "
        f"entry={trade['entry']} sl={trade['sl']} tp1={trade['tp1']} | "
        f"trigger={trigger_info or 'N/A'} | "
        f"closed {seconds_since_open:.0f}s after opening"
        if seconds_since_open is not None else
        f"[DIAGNOSTIC] Signal #{trade.get('signal_id', 'N/A')} closed as {outcome} | "
        f"entry={trade['entry']} sl={trade['sl']} tp1={trade['tp1']} | "
        f"trigger={trigger_info or 'N/A'} | opened_at unavailable"
    )

    signal_id = trade.get("signal_id", "N/A")
    result_emoji = "🏆" if outcome == "WIN" else "❌"
    hit_text = "Hit TP1" if outcome == "WIN" else "Hit Stop Loss"
    _sv_tag = _strategy_tag_from_trade(trade)
    _sv_disp = f" {_sv_tag}" if _sv_tag else ""
    extra_note = "\n\n(Still tracking to see if TP2/TP3 are also reached...)" if keep_tracking else ""
    send_trade_message(trade,
        f"{result_emoji} *Signal #{signal_id}{_sv_disp} Result: {outcome}*\n\n"
        f"{pair} | {trade['timeframe']} | {trade['direction']}\n"
        f"Entry: `{trade['entry']}`\n"
        f"{hit_text}{extra_note}"
    )

    push_emoji = "✅" if outcome == "WIN" else ""
    send_push_to_all(
        "signal_result_alerts",
        f"SmartFX Result {push_emoji}".strip(),
        f"{pair} {trade['direction']} — {outcome}",
        url=f"dashboard.html?signal={signal_id}",
    )

    # A LOSS is always a final outcome (no further tracking happens
    # after a stop loss) - send the branded result card here.
    if outcome == "LOSS":
        send_result_card(trade, "LOSS")
        db_update_signal_status(signal_id, "LOSS", closed=True, trigger_info=trigger_info)
        close_auto_trades_for_signal(signal_id, "LOSS")
    else:
        # TP1 secured - send the public result card right away instead
        # of waiting for the trade to fully close (TP2/TP3/breakeven/
        # expiry), which could be hours later. This is what caused the
        # public group to go quiet on a win for hours while the
        # private alerts chat already knew (Signal #0060 case) - the
        # private message above and the public card now go out
        # together. If TP2/TP3 hit later, an updated card is sent then
        # too (see monitor_trades), so the public card always reflects
        # the best level reached so far.
        send_result_card(trade, "WIN", final_tp_label="TP1")
        db_update_signal_status(signal_id, "WIN", final_level="TP1", closed=not keep_tracking, trigger_info=trigger_info)
        if not keep_tracking:
            # Only truly final here if TP2/TP3 tracking isn't
            # continuing - otherwise the real close happens later at
            # whichever point (TP2, TP3, breakeven reversal, or
            # expiry) actually stops tracking this signal.
            close_auto_trades_for_signal(signal_id, "WIN", final_level="TP1")


def record_expiry_followup(trade):
    """
    Called once, right after a trade is marked EXPIRED. Inserts one
    row into expiry_followups for later (read-only) checking. Wrapped
    in try/except so that if this ever fails, it NEVER blocks or
    breaks the real expire_trade() flow above it - this is purely
    supplementary logging, not a critical path. Never changes any
    existing WIN/LOSS/EXPIRED status.
    """
    if not DATABASE_URL:
        return
    try:
        conn = get_db_connection()
        with conn:
            with conn.cursor() as cur:
                cur.execute("""
                    INSERT INTO expiry_followups
                        (signal_id, pair, market_type, timeframe, direction,
                         entry, tp1, sl, followup_window_hours)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                """, (
                    trade.get("signal_id"), trade["pair"], trade["market_type"],
                    trade["timeframe"], trade["direction"], trade["entry"],
                    trade["tp1"], trade["sl"], EXPIRY_FOLLOWUP_WINDOW_HOURS,
                ))
        conn.close()
    except Exception as e:
        log_error(f"Failed to record expiry follow-up for signal "
                   f"#{trade.get('signal_id')}: {e}")


def expire_trade(trade_id, trade):
    with state_lock:
        active_trades.pop(trade_id, None)
    expiry_seconds = get_trade_expiry_seconds(trade)
    hours = expiry_seconds / 3600
    log_info(f"Trade expired (no TP1/SL hit within {hours:.0f}h): {trade['pair']} {trade['direction']} ({trade['timeframe']})")
    signal_id = trade.get("signal_id", "N/A")
    send_trade_message(trade,
        "⏳ *Signal #" + str(signal_id) + " Expired*\n\n"
        + str(trade["pair"]) + " | " + str(trade["timeframe"]) + " | " + str(trade["direction"]) + "\n"
        + ("No TP1 or Stop Loss hit within %.0fh - closed without a result." % hours)
    )
    direction = trade.get("direction", "")
    dir_icon = "📈" if str(direction).upper() == "BUY" else "📉"
    public_expired = (
        "⏳ *SIGNAL EXPIRED*\n\n" + "🆔 Signal #" + str(signal_id) + "\n\n"
        + "💹 " + str(trade["pair"]) + "\n" + "⏰ " + str(trade["timeframe"]) + "\n"
        + dir_icon + " " + str(direction) + "\n\n" + "🟠 *TIMEOUT — NO RESULT*\n\n"
        + ("No TP1 or Stop Loss was hit within %.0fh. " % hours)
        + "The signal has been closed without a result.\n\n"
        + "💡 Not every setup completes. Stay disciplined and wait for the next opportunity."
    )
    send_trade_message(trade, public_expired)
    send_push_to_all("signal_result_alerts", "SmartFX Result ⏱️",
                     str(trade["pair"]) + " " + str(trade["direction"]) + " — EXPIRED",
                     url=("dashboard.html?signal=%s" % signal_id))
    db_update_signal_status(signal_id, "EXPIRED", closed=True)
    close_auto_trades_for_signal(signal_id, "EXPIRED")
    record_expiry_followup(trade)


def finalize_trade_if_expired(trade_id, trade):
    """Finalize an overdue trade even when a live-price request fails."""
    try:
        opened_at = datetime.fromisoformat(trade["opened_at"])
        age_seconds = (datetime.utcnow() - opened_at).total_seconds()
        expiry_seconds = get_trade_expiry_seconds(trade)
    except Exception as e:
        log_error(f"Could not evaluate expiry for Signal #{trade.get('signal_id')}: {e}")
        return False

    if age_seconds <= expiry_seconds:
        return False

    if trade.get("tp1_hit", False):
        final_label = "TP2" if trade.get("tp2_hit") else "TP1"
        db_update_signal_status(
            trade.get("signal_id"), "WIN", final_level=final_label, closed=True
        )
        close_auto_trades_for_signal(
            trade.get("signal_id"), "WIN", final_level=final_label
        )
        db_log_activity(
            "trade_milestone",
            f"Signal #{trade.get('signal_id')} tracking window expired after "
            f"{final_label} — final result WIN at {final_label}; no break-even stop was applied.",
            strategy_version=trade.get("strategy_version"),
        )
        with state_lock:
            active_trades.pop(trade_id, None)
        log_info(
            f"Stopped tracking Signal #{trade.get('signal_id')} for TP2/TP3 "
            f"because its tracking window expired after a confirmed {final_label}."
        )
    else:
        expire_trade(trade_id, trade)
    return True


def monitor_trades():
    with state_lock:
        trades_snapshot = list(active_trades.items())

    for trade_id, trade in trades_snapshot:
        direction = trade["direction"]
        tp1_hit = trade.get("tp1_hit", False)

        if not tp1_hit:
            outcome = None
            trigger_info = None

            # For forex, first check the cached candle high/low range -
            # this catches a real TP1/SL touch that happened and
            # reversed between the 20-minute price-cache refreshes,
            # which a single point-in-time price would miss.
            if trade["market_type"] == "forex":
                outcome, trigger_info = check_forex_candles_for_hit(trade)

            if outcome is None:
                try:
                    price = get_current_price(trade["pair"], trade["market_type"])
                except Exception as e:
                    log_error(f"Price fetch failed while monitoring {trade['pair']}: {e}")
                    finalize_trade_if_expired(trade_id, trade)
                    continue

                # SANITY CHECK: same guard as the forex candle path -
                # reject an implausible price that's wildly farther from
                # entry than any real move should be, rather than trust
                # it to decide a trade's outcome.
                risk = abs(trade["entry"] - trade["sl"])
                price_is_sane = True
                if risk > 0 and abs(price - trade["entry"]) > risk * 5:
                    price_is_sane = False
                    log_error(
                        f"[DATA-ANOMALY] Ignored an implausible live price for "
                        f"{trade['pair']} {trade['timeframe']}: price={price} is "
                        f"more than 5x the risk distance ({risk:.5f}) away from "
                        f"entry={trade['entry']} - treating as bad data."
                    )

                if price_is_sane:
                    hit_sl = (
                        (direction == "BUY" and price <= trade["sl"])
                        or (direction == "SELL" and price >= trade["sl"])
                    )
                    hit_tp1 = (
                        (direction == "BUY" and price >= trade["tp1"])
                        or (direction == "SELL" and price <= trade["tp1"])
                    )

                    if hit_sl:
                        outcome = "LOSS"
                        trigger_info = f"live_price={price} source={trade['market_type']}"
                    elif hit_tp1:
                        outcome = "WIN"
                        trigger_info = f"live_price={price} source={trade['market_type']}"

            # Stop loss only counts as a real LOSS if TP1 hasn't already
            # been secured - once TP1 hits, the trade is a guaranteed
            # win no matter what happens afterward.
            if outcome == "LOSS":
                close_trade(trade_id, trade, "LOSS", trigger_info=trigger_info)
                continue

            if outcome == "WIN":
                with state_lock:
                    if trade_id in active_trades:
                        active_trades[trade_id]["tp1_hit"] = True
                close_trade(trade_id, trade, "WIN", keep_tracking=True, trigger_info=trigger_info)
                continue

        else:
            # TP1 already secured - now just watching to see how far
            # the move keeps running. This never affects win/loss
            # stats either way, it's purely informational.
            try:
                price = get_current_price(trade["pair"], trade["market_type"])
            except Exception as e:
                log_error(f"Price fetch failed while monitoring {trade['pair']}: {e}")
                finalize_trade_if_expired(trade_id, trade)
                continue

            # Deliberately no entry-reversal/break-even exit here. TP1 is a
            # milestone, not a stop-management instruction. Continue checking
            # TP2 and TP3 even if price revisits entry; the existing tracking
            # expiry remains the fallback finalization point.

            if not trade.get("tp2_hit") and trade.get("tp2") is not None:
                hit_tp2 = (
                    (direction == "BUY" and price >= trade["tp2"])
                    or (direction == "SELL" and price <= trade["tp2"])
                )
                if hit_tp2:
                    with state_lock:
                        if trade_id in active_trades:
                            active_trades[trade_id]["tp2_hit"] = True
                    signal_id = trade.get("signal_id", "N/A")
                    db_update_signal_status(signal_id, "WIN", final_level="TP2", closed=False)
                    send_trade_message(trade,
                        f"🎯 *Signal #{signal_id} also hit TP2!*\n\n"
                        f"{trade['pair']} | {trade['timeframe']} | {trade['direction']}\n"
                        "Strong move - still running."
                    )
                    # Updated public card so the group sees TP2 too,
                    # not just the earlier TP1 card - same reasoning as
                    # the TP1 fix above. Auto-trades stay OPEN here too -
                    # TP2 isn't final, tracking continues for TP3.
                    send_result_card(trade, "WIN", final_tp_label="TP2")
                    continue

            if not trade.get("tp3_hit") and trade.get("tp3") is not None:
                hit_tp3 = (
                    (direction == "BUY" and price >= trade["tp3"])
                    or (direction == "SELL" and price <= trade["tp3"])
                )
                if hit_tp3:
                    signal_id = trade.get("signal_id", "N/A")
                    send_trade_message(trade,
                        f"🚀 *Signal #{signal_id} ran all the way to TP3!*\n\n"
                        f"{trade['pair']} | {trade['timeframe']} | {trade['direction']}\n"
                        "Very strong move - final target reached."
                    )
                    # TP3 is the biggest win milestone - a genuinely
                    # final outcome, so this is where the branded
                    # result card is sent.
                    send_result_card(trade, "WIN", final_tp_label="TP3")
                    db_update_signal_status(signal_id, "WIN", final_level="TP3", closed=True)
                    close_auto_trades_for_signal(signal_id, "WIN", final_level="TP3")
                    with state_lock:
                        active_trades.pop(trade_id, None)
                    continue

        finalize_trade_if_expired(trade_id, trade)


# ==========================================================
# ANALYSIS PIPELINE
# ==========================================================

# ==========================================================
# STRATEGY SCAN DIAGNOSTICS (observability only — no gate changes)
# ==========================================================


def db_insert_strategy_scan_log(
    pair, market_type, strategy_version, timeframe, candidate_direction,
    candidate_detected, outcome, failed_gate=None, reason=None,
    gate_results=None, details=None,
):
    """Insert one observability row. Never raises into scanner path."""
    if not DATABASE_URL:
        return
    try:
        sv = _normalize_strategy_version(strategy_version) or strategy_version
        conn = get_db_connection()
        with conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO strategy_scan_log (
                        pair, market_type, strategy_version, timeframe, scanned_at,
                        candidate_direction, candidate_detected, outcome,
                        failed_gate, reason, gate_results, details
                    ) VALUES (
                        %s, %s, %s, %s, %s,
                        %s, %s, %s,
                        %s, %s, %s::jsonb, %s::jsonb
                    )
                    """,
                    (
                        pair, market_type, sv, timeframe, datetime.utcnow(),
                        candidate_direction, bool(candidate_detected), outcome,
                        failed_gate, reason,
                        json.dumps(gate_results or []),
                        json.dumps(details or {}),
                    ),
                )
                if sv == "V2":
                    stage = str(failed_gate or outcome or "Scanning")[:160]
                    reason_text = str(reason or "")[:500] or None
                    cur.execute("""UPDATE pair_scan_status SET scan_stage=%s, scan_reason=%s, scan_details=%s::jsonb,
                        updated_at=%s WHERE pair=%s AND strategy_version='V2'""",
                        (stage, reason_text, json.dumps(details or {}), datetime.utcnow(), pair))
        conn.close()
    except Exception as e:
        log_error("strategy_scan_log insert failed for %s %s: %s" % (pair, strategy_version, e))


def _log_scan_activity(strategy_label, pair, outcome, candidate_direction=None, failed_gate=None, strategy_version=None, reason=None):
    """One meaningful activity_log line per strategy evaluation."""
    try:
        if outcome == "SIGNAL":
            msg = "✅ %s %s — signal qualified" % (strategy_label, pair)
        elif outcome == "NO_DATA":
            msg = "⚠️ %s %s — no market data" % (strategy_label, pair)
        elif outcome == "ERROR":
            msg = "⚠️ %s %s — analysis error" % (strategy_label, pair)
        elif outcome == "NO_CANDIDATE":
            msg = "🔄 %s %s — no directional candidate" % (strategy_label, pair)
            if reason:
                msg += ": %s" % reason
        elif candidate_direction and reason:
            msg = "❌ %s %s — %s rejected: %s" % (
                strategy_label, pair, candidate_direction, reason)
        elif candidate_direction and failed_gate:
            msg = "❌ %s %s — rejected at %s" % (strategy_label, pair, failed_gate)
        elif candidate_direction:
            msg = "🔎 %s %s — directional candidate: %s (no signal)" % (
                strategy_label, pair, candidate_direction)
        else:
            msg = "🔄 %s %s — no directional candidate" % (strategy_label, pair)
        db_log_activity("scanner_diagnostic", msg, strategy_version=strategy_version)
    except Exception as e:
        log_error("scan activity log failed: %s" % e)



# ==========================================================
# NORMALIZED SMARTFX SIGNAL CONTRACT (Stage F8)
# ==========================================================

def _parse_direction_buy_sell(direction_raw):
    s = str(direction_raw or "")
    u = s.upper()
    if "BUY" in u:
        return "BUY"
    if "SELL" in u:
        return "SELL"
    return None


def _as_float(value):
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def normalize_strategy_signal(pair, market_type, timeframe, result, strategy_version="CORE"):
    """Validate the shared signal shape without depending on a specific strategy."""
    sv = _normalize_strategy_version(strategy_version) or "CORE"
    if not result or not isinstance(result, dict):
        return None, "result is empty or not a dict"
    direction = _parse_direction_buy_sell(result.get("direction"))
    if direction is None:
        return None, "unrecognized direction=%r" % (result.get("direction"),)
    entry, sl, tp1 = (_as_float(result.get(k)) for k in ("entry", "sl", "tp1"))
    if entry is None or sl is None or tp1 is None:
        return None, "core levels invalid entry=%r sl=%r tp1=%r" % (result.get("entry"), result.get("sl"), result.get("tp1"))
    raw_dir = result.get("direction")
    factors = result.get("factors")
    if factors is None:
        factors = result.get("score_breakdown") or result.get("confirmation_factors")
    confidence = _as_float(result.get("confidence"))
    if confidence is None:
        confidence = _as_float(result.get("score"))
    normalized = {
        "strategy_version": sv, "pair": pair, "market_type": market_type,
        "timeframe": timeframe, "direction": direction,
        "direction_display": raw_dir if isinstance(raw_dir, str) and direction in raw_dir.upper() else direction,
        "entry": entry, "sl": sl, "tp1": tp1,
        "tp2": _as_float(result.get("tp2")), "tp3": _as_float(result.get("tp3")),
        "confidence": confidence,
        "risk": result.get("risk") if result.get("risk") is not None else result.get("rr_to_tp1"),
        "atr": _as_float(result.get("atr")), "factors": factors,
        "support": result.get("support"), "resistance": result.get("resistance"),
        "setup_explanation": result.get("setup_explanation") or result.get("setup_type"),
        "zone_low": result.get("zone_low"), "zone_high": result.get("zone_high"),
        "_raw_result": result,
    }
    return normalized, None




def emit_signal_from_result(pair, market_type, timeframe, result, strategy_version="CORE", strategy_variant=None):
    """Run the shared signal lifecycle for a signal supplied by a connected strategy."""
    if strategy_variant is None and isinstance(result, dict):
        strategy_variant = result.get("strategy_variant")
    if isinstance(result, dict) and strategy_variant:
        result = dict(result)
        result["strategy_variant"] = strategy_variant
    normalized, err = normalize_strategy_signal(pair, market_type, timeframe, result, strategy_version)
    if err:
        log_error("Signal rejected (%s %s): %s" % (pair, timeframe, err))
        return False
    direction, sv = normalized["direction"], normalized["strategy_version"]
    raw = normalized.get("_raw_result") or result
    if is_duplicate_signal(pair, timeframe, direction, strategy_version=sv):
        return False
    if is_pair_in_cooldown(pair, strategy_version=sv):
        log_info("Skipping signal for %s (%s): pair cooldown active." % (pair, timeframe))
        return False
    if has_active_trade_for_pair(pair, strategy_version=sv):
        log_info("Skipping signal for %s (%s): active trade exists." % (pair, timeframe))
        return False
    # News protection is intentionally bypassed for this build at the user's
    # request. The news engine may still run for its separate alerts/status,
    # but it must not hold or reject trading signals.
    store_last_signal(pair, timeframe, direction, strategy_version=sv)
    signal_id = get_next_signal_id()
    message = format_signal_message(pair, timeframe, raw, direction, signal_id, market_type, strategy_version=sv)
    # Gold signals stay in the owner's private SmartFS Alarm chat until explicitly enabled.
    # Other strategies continue publishing to SmartFXVIP exactly as before.
    try:
        if _is_gold_trade(pair=pair, strategy_variant=strategy_variant, strategy_version=sv) and not GOLD_GROUP_PUBLISH_ENABLED:
            delivered = send_private_message(message)
            destination = "private SmartFS Alarm"
        else:
            delivered = send_signal_group_message(message)
            destination = "SmartFXVIP signals group"
        if not delivered:
            log_error("Telegram delivery failed for Signal #%s (%s)" % (signal_id, destination))
    except Exception as e:
        log_error("Telegram notification failed for Signal #%s: %s" % (signal_id, e))
    _record_signal_stats(pair, direction, market_type, timeframe, strategy_version=sv)
    mark_pair_signal_time(pair, strategy_version=sv)
    open_trade(pair, timeframe, market_type, direction, raw, signal_id, strategy_version=sv, strategy_variant=strategy_variant)
    db_insert_signal(pair, market_type, timeframe, direction, raw, signal_id, strategy_version=sv, strategy_variant=strategy_variant)
    open_auto_trades_for_signal(pair, market_type, direction, normalized["entry"], normalized["sl"],
                                normalized["tp1"], normalized["tp2"], normalized["tp3"], signal_id, strategy_version=sv, strategy_variant=strategy_variant)
    db_log_activity("signal_sent", "Signal #%s recorded: %s %s (%s) - confidence %s%%" %
                    (signal_id, pair, direction, timeframe, normalized.get("confidence")), strategy_version=sv)
    send_push_to_all("new_signal_alerts", "SmartFX Signal", "%s — %s\nConfidence: %s%%" %
                     (pair, direction, normalized.get("confidence")), url="dashboard.html?signal=%s" % signal_id)
    return True


def is_v2_strategy_enabled():
    """Read the persistent dashboard switch; fail closed if unavailable."""
    if not DATABASE_URL:
        return False
    try:
        conn = get_db_connection()
        with conn:
            with conn.cursor() as cur:
                cur.execute("SELECT strategy_v2_enabled FROM bot_status WHERE id = 1")
                row = cur.fetchone()
        conn.close()
        return bool(row and row[0] is True)
    except Exception as e:
        log_error("V2 strategy switch read failed; blocking new V2 signals: %s" % e)
        return False


def is_v3_strategy_enabled():
    """Engine B (Gold Reversal Scalper) dashboard switch; fail closed if unavailable."""
    if not DATABASE_URL:
        return False
    try:
        conn = get_db_connection()
        with conn:
            with conn.cursor() as cur:
                cur.execute("SELECT strategy_v3_enabled FROM bot_status WHERE id = 1")
                row = cur.fetchone()
        conn.close()
        return bool(row and row[0] is True)
    except Exception as e:
        log_error("V3/Gold strategy switch read failed; blocking new Gold signals: %s" % e)
        return False


def _scan_v2_pair_timeframe(pair, market_type, timeframe, trend_4h):
    """Evaluate one V2 entry timeframe using the shared OHLC/cache layer."""
    from smc_analysis import analyze_candles, get_scan_snapshot

    candles = get_candles(pair, timeframe, market_type)
    if not candles or len(candles) < 50:
        db_update_pair_status(pair, market_type, trend_4h, "NO_DATA", None, None, strategy_version="V2")
        db_insert_strategy_scan_log(pair, market_type, "V2", timeframe, None, False,
                                    "NO_DATA", failed_gate="market_data", reason="Fewer than 50 entry candles",
                                    details={"candle_count": len(candles or []), "trend_4h": trend_4h})
        _log_scan_activity("V2", pair, "NO_DATA", strategy_version="V2")
        return False

    try:
        scan_diagnostics = {}
        result = analyze_candles(candles, trend_4h=trend_4h, diagnostics=scan_diagnostics)
        if result:
            result = dict(result)
            result["strategy_variant"] = "ORIGINAL_MULTI_PAIR_V2"
            result["setup_explanation"] = "Original V2 SMC confirmation"
            sent = emit_signal_from_result(pair, market_type, timeframe, result, strategy_version="V2",
                                           strategy_variant="ORIGINAL_MULTI_PAIR_V2")
            db_update_pair_status(pair, market_type, trend_4h, "SIGNAL" if sent else "BLOCKED",
                                  result.get("confidence"), result.get("direction"), strategy_version="V2")
            db_insert_strategy_scan_log(pair, market_type, "V2", timeframe, result.get("direction"), True,
                                        "SIGNAL" if sent else "BLOCKED", failed_gate=None if sent else "shared_signal_gate",
                                        reason=None if sent else "Candidate blocked by duplicate/cooldown/active-trade guard",
                                        gate_results=result.get("factors") or [],
                                        details={"confidence": result.get("confidence"), "entry": result.get("entry"),
                                             "trend_4h": trend_4h, "entry_candle_count": len(candles)})
            _log_scan_activity("V2", pair, "SIGNAL" if sent else "BLOCKED",
                               candidate_direction=result.get("direction"),
                               failed_gate=None if sent else "shared_signal_gate", strategy_version="V2")
            return sent

        snapshot = get_scan_snapshot(candles, trend_4h)
        # The strategy diagnostics come from the actual V2 decision path.
        # The snapshot remains supplementary context only; it cannot create
        # or imply a trade candidate.
        direction = scan_diagnostics.get("candidate_direction")
        confidence = scan_diagnostics.get("confidence")
        outcome = scan_diagnostics.get("outcome") or "NO_CANDIDATE"
        log_outcome = outcome if outcome in ("REJECTED", "NO_CANDIDATE", "NO_DATA", "ERROR") else "NO_CANDIDATE"
        failed_gate = scan_diagnostics.get("failed_gate")
        reason = scan_diagnostics.get("reason") or "No directional candidate"
        pair_status = "ERROR" if log_outcome == "ERROR" else ("NO_DATA" if log_outcome == "NO_DATA" else "NO_SIGNAL")
        db_update_pair_status(pair, market_type, trend_4h, pair_status, confidence, direction, strategy_version="V2")
        db_insert_strategy_scan_log(
            pair, market_type, "V2", timeframe, direction,
            bool(scan_diagnostics.get("candidate_detected")),
            "REJECTED" if log_outcome == "REJECTED" else log_outcome,
            failed_gate=failed_gate,
            reason=reason,
            gate_results=scan_diagnostics.get("failed_gates") or [],
            details={
                **scan_diagnostics,
                "snapshot_status": snapshot.get("status") if snapshot else None,
                "snapshot_confidence": snapshot.get("confidence") if snapshot else None,
                "trend_4h": trend_4h,
                "timeframe": timeframe,
                "entry_candle_count": len(candles),
            },
        )
        _log_scan_activity(
            "V2", pair,
            "NO_SIGNAL" if log_outcome == "REJECTED" else log_outcome,
            candidate_direction=direction,
            failed_gate=failed_gate,
            reason=reason,
            strategy_version="V2",
        )
        return False
    except Exception as e:
        log_error("V2 analysis error for %s %s: %s" % (pair, timeframe, e))
        db_insert_strategy_scan_log(pair, market_type, "V2", timeframe, trend_4h, False, "ERROR",
                                    failed_gate="analysis_exception", reason=str(e))
        _log_scan_activity("V2", pair, "ERROR", strategy_version="V2")
        return False


def safe_analyze(pair, market_type):
    """Scan a pair with the original multi-market V2; Gold is excluded."""
    if pair == "XAU/USD":
        return
    if not is_v2_strategy_enabled():
        db_update_pair_status(pair, market_type, None, "DISABLED", None, None, strategy_version="V2")
        return
    try:
        from smc_analysis import get_trend_direction
        candles_4h = get_candles(pair, "4h", market_type)
        if not candles_4h or len(candles_4h) < 200:
            reason = "Fewer than 200 completed 4H candles are available"
            db_update_pair_status(pair, market_type, None, "NO_DATA", None, None, strategy_version="V2")
            db_insert_strategy_scan_log(pair, market_type, "V2", "4h", None, False, "NO_DATA",
                                        failed_gate="higher_timeframe_data", reason=reason,
                                        details={"candle_count": len(candles_4h or []), "trend_4h": None})
            db_record_system_issue("V2 market data unavailable", f"{pair}: {reason}", component="Market Data",
                                   strategy_version="V2", severity="warning", issue_key=f"v2-data-unavailable:{pair}",
                                   details={"pair": pair, "timeframe": "4h", "candle_count": len(candles_4h or [])})
            return
        db_resolve_system_issue(f"v2-data-unavailable:{pair}")
        trend_4h = get_trend_direction(candles_4h)
        if trend_4h not in ("BUY", "SELL"):
            db_update_pair_status(pair, market_type, None, "NO_TREND", None, None, strategy_version="V2")
            db_insert_strategy_scan_log(pair, market_type, "V2", "4h", None, False, "REJECTED",
                                        failed_gate="higher_timeframe_trend", reason="4H EMA200 has no directional bias",
                                        details={"trend_4h": trend_4h, "candle_count": len(candles_4h)})
            return
        for timeframe in ENTRY_TIMEFRAMES:
            _scan_v2_pair_timeframe(pair, market_type, timeframe, trend_4h)
    except Exception as e:
        log_error("V2 scanner error analyzing %s: %s" % (pair, e))
        db_update_pair_status(pair, market_type, None, "ERROR", None, None, strategy_version="V2")
        db_insert_strategy_scan_log(pair, market_type, "V2", "4h", None, False, "ERROR",
                                    failed_gate="scanner_exception", reason=str(e))


def run_crypto_analysis():
    threads = []
    for pair in CRYPTO_PAIRS:
        t = threading.Thread(target=safe_analyze, args=(pair, "crypto"), daemon=True)
        t.start()
        threads.append(t)
    for t in threads:
        t.join()


def run_forex_analysis():
    """Run the V2 forex scanner through the shared cache/rate-limit path."""
    global last_forex_scan_time, forex_scan_heartbeat
    if not is_forex_open():
        for pair in FOREX_PAIRS:
            db_update_pair_status(pair, "forex", None, "MARKET_CLOSED", None, None, strategy_version="V2")
        return
    now = time.time()
    with state_lock:
        last_forex_scan_time = now
    for pair in FOREX_PAIRS:
        safe_analyze(pair, "forex")
        time.sleep(FOREX_PAIR_DELAY_SECONDS)
    with state_lock:
        forex_scan_heartbeat = time.time()


# ==========================================================
# PAIR PERFORMANCE / STATISTICS
# ==========================================================

def get_best_worst_pairs():
    best_pair = "N/A"
    worst_pair = "N/A"
    best_rate = -1
    worst_rate = 101

    with state_lock:
        snapshot = dict(pair_stats)

    for pair, stats in snapshot.items():
        total = stats["wins"] + stats["losses"]
        if total == 0:
            continue

        rate = (stats["wins"] / total) * 100

        if rate > best_rate:
            best_rate = rate
            best_pair = f"{pair} ({rate:.1f}%)"

        if rate < worst_rate:
            worst_rate = rate
            worst_pair = f"{pair} ({rate:.1f}%)"

    return best_pair, worst_pair


def get_most_active_timeframe():
    with state_lock:
        counts = {}
        for bucket in daily_stats.values():
            for tf, n in bucket.get("timeframe_counts", {}).items():
                counts[tf] = counts.get(tf, 0) + n
    if not counts or max(counts.values()) == 0:
        return "N/A"
    return max(counts, key=counts.get).upper()


def reset_daily_stats():
    with state_lock:
        for key in list(daily_stats):
            daily_stats[key] = _empty_daily_bucket()
    log_info("Daily stats reset for the new day.")


def build_morning_report():
    with state_lock:
        buckets = [dict(bucket) for bucket in daily_stats.values()]
    totals = {key: sum(bucket.get(key, 0) for bucket in buckets) for key in ("signals", "wins", "losses", "expired")}
    active_count = count_active_risk_trades()
    nl = chr(10)
    return (
        f"🤖 *{BOT_NAME} Morning Report*" + nl + nl
        + "✅ Bot Status: ONLINE" + nl + nl
        + f"📅 Date: {datetime.utcnow().strftime('%d %B %Y')}" + nl + nl
        + f"📈 Crypto Pairs: {len(CRYPTO_PAIRS)}" + nl
        + f"🌱 Forex Pairs: {len(FOREX_PAIRS)}" + nl + nl
        + f"*Signals today:* {totals['signals']} · W {totals['wins']} · L {totals['losses']}" + nl + nl
        + f"🔄 Active Trades: {active_count}" + nl + nl
        + "Shared services are online. Signal generation is paused while the replacement strategy is connected."
    )



def build_evening_report():
    with state_lock:
        buckets = [dict(bucket) for bucket in daily_stats.values()]
    totals = {key: sum(bucket.get(key, 0) for bucket in buckets) for key in ("signals", "wins", "losses", "expired")}
    active_count = count_active_risk_trades()
    best_pair, _ = get_best_worst_pairs()
    most_active_tf = get_most_active_timeframe()
    total_resolved = totals["wins"] + totals["losses"]
    win_rate = round((totals["wins"] / total_resolved) * 100, 1) if total_resolved else 0
    nl = chr(10)
    return (
        f"🌙 *{BOT_NAME} Evening Report*" + nl + nl
        + f"*Signals:* {totals['signals']} · W {totals['wins']} · L {totals['losses']} · WR {win_rate}%" + nl + nl
        + f"🔄 Still Running (Active): {active_count}" + nl
        + f"Best Pair: {best_pair}" + nl
        + f"Most Active Timeframe: {most_active_tf}" + nl + nl
        + "✅ Bot Status: Running Normally" + nl + nl
        + "Signal generation remains paused while the replacement strategy is connected."
    )



def send_morning_report():
    sent = send_private_message(build_morning_report())
    if sent:
        log_info("Morning report sent to private chat.")
    return sent


def send_evening_report():
    sent = send_private_message(build_evening_report())
    if sent:
        log_info("Evening report sent to private chat.")
    return sent


def build_weekly_pair_breakdown():
    with state_lock:
        snapshot = dict(pair_stats)

    all_pairs = CRYPTO_PAIRS + FOREX_PAIRS
    lines = [f"📊 *{BOT_NAME} - Weekly Pair Performance*\n"]

    for pair in all_pairs:
        stats = snapshot.get(pair, {"signals": 0, "wins": 0, "losses": 0})
        total = stats["wins"] + stats["losses"]
        win_rate = round((stats["wins"] / total) * 100, 1) if total else 0

        lines.append(
            f"\n*{pair}*\n"
            f"Signals: {stats.get('signals', 0)}\n"
            f"Wins: {stats['wins']}\n"
            f"Losses: {stats['losses']}\n"
            f"Win Rate: {win_rate}%"
        )

    return "\n".join(lines)


def _performance_snapshot(start_utc, end_utc):
    """Read Crypto + Forex signal outcomes for a UTC window; never include Gold."""
    if not DATABASE_URL:
        raise RuntimeError("DATABASE_URL is not configured; performance report skipped")
    allowed_pairs = tuple(CRYPTO_PAIRS + FOREX_PAIRS)
    if not allowed_pairs:
        return {"signals": 0, "wins": 0, "losses": 0, "expired": 0,
                "no_result": 0, "open": 0, "pairs": {}}
    conn = get_db_connection()
    try:
        with conn:
            with conn.cursor() as cur:
                cur.execute("""
                    SELECT pair, UPPER(COALESCE(status, 'OPEN')) AS status,
                           UPPER(COALESCE(final_level, '')) AS final_level
                    FROM signals
                    WHERE sent_at >= %s AND sent_at < %s
                      AND pair = ANY(%s)
                      AND LOWER(COALESCE(market_type, '')) IN ('crypto', 'forex')
                """, (start_utc, end_utc, list(allowed_pairs)))
                rows = cur.fetchall()
    finally:
        conn.close()

    out = {"signals": len(rows), "wins": 0, "losses": 0, "expired": 0,
           "no_result": 0, "open": 0, "pairs": {}}
    for pair, status, final_level in rows:
        stats = out["pairs"].setdefault(pair, {"signals": 0, "wins": 0, "losses": 0})
        stats["signals"] += 1
        if status == "WIN":
            out["wins"] += 1; stats["wins"] += 1
        elif status == "LOSS":
            out["losses"] += 1; stats["losses"] += 1
        elif status == "EXPIRED":
            out["expired"] += 1
            if final_level in ("TP1", "TP2", "TP3", "TP4", "TP5"):
                out["wins"] += 1; stats["wins"] += 1
            else:
                out["no_result"] += 1
        else:
            out["open"] += 1
    resolved = out["wins"] + out["losses"]
    out["win_rate"] = round(out["wins"] * 100 / resolved, 1) if resolved else 0.0
    ranked = [(p, v) for p, v in out["pairs"].items() if v["wins"] + v["losses"]]
    ranked.sort(key=lambda x: (x[1]["wins"] / (x[1]["wins"] + x[1]["losses"]),
                               x[1]["wins"] + x[1]["losses"]), reverse=True)
    out["best_pair"] = ranked[0][0] if ranked else "—"
    out["most_active_pair"] = max(out["pairs"], key=lambda p: out["pairs"][p]["signals"]) if out["pairs"] else "—"
    return out


def _performance_card(data, title, subtitle, invite=False):
    """Create a clean SmartFS-branded PNG card using the existing Pillow dependency."""
    W, H = 1000, 900
    img = Image.new("RGB", (W, H), (7, 12, 16))
    draw = ImageDraw.Draw(img)
    for y in range(H):
        shade = int(10 * y / H)
        draw.line((0, y, W, y), fill=(7 + shade, 12 + shade, 16 + shade))
    try:
        f_big = _card_font(56, bold=True); f_mid = _card_font(30, bold=True)
        f_body = _card_font(25); f_small = _card_font(20)
    except Exception:
        f_big = f_mid = f_body = f_small = ImageFont.load_default()
    green=(90,235,145); white=(242,246,248); muted=(155,170,178)
    draw.rounded_rectangle((48,42,952,858), radius=34, outline=(45,75,65), width=2, fill=(10,18,22))
    draw.text((86,78), "SFX", font=f_mid, fill=green)
    draw.text((190,78), "SmartFS", font=f_mid, fill=white)
    draw.text((86,160), title, font=f_big, fill=white)
    draw.text((88,235), subtitle, font=f_body, fill=muted)
    cards=[("SIGNALS",str(data['signals'])),("WINS",str(data['wins'])),
           ("LOSSES",str(data['losses'])),("WIN RATE",f"{data['win_rate']}%")]
    x0=86
    for i,(label,value) in enumerate(cards):
        x=x0+i*218
        draw.rounded_rectangle((x,315,x+190,455), radius=20, fill=(17,29,33), outline=(42,70,62), width=2)
        draw.text((x+18,340),label,font=f_small,fill=muted)
        draw.text((x+18,385),value,font=f_mid,fill=green if label in ("WINS","WIN RATE") else white)
    draw.text((88,510), "PAIR PERFORMANCE", font=f_mid, fill=green)
    pairs=sorted(data.get("pairs",{}).items(), key=lambda x:x[1]["signals"], reverse=True)[:5]
    if pairs:
        for idx,(pair,st) in enumerate(pairs):
            y=565+idx*48
            n=st['wins']+st['losses']; rate=(st['wins']*100/n) if n else 0
            draw.text((92,y),str(pair),font=f_body,fill=white)
            draw.text((820,y),f"{st['wins']}W / {st['losses']}L  ·  {rate:.0f}%",font=f_small,fill=muted,anchor="ra")
    else:
        draw.text((92,570),"No resolved Crypto / Forex trades in this period yet.",font=f_body,fill=muted)
    footer=f"Expired: {data['expired']}  ·  No-result expiries: {data['no_result']}  ·  Open: {data['open']}"
    draw.text((88,810),footer,font=f_small,fill=muted)
    if invite:
        draw.text((88,770),"Join SmartFXVIP for live signals and daily updates.",font=f_small,fill=green)
    buf=io.BytesIO(); img.save(buf,format="PNG",optimize=True); return buf.getvalue()


def _utc_window(hours=24, weekly=False):
    end=datetime.utcnow()
    if weekly:
        start=(end-timedelta(days=end.weekday())).replace(hour=0,minute=0,second=0,microsecond=0)
    else:
        start=end-timedelta(hours=hours)
    return start,end


def send_daily_group_performance():
    try:
        start,end=_utc_window(hours=24)
        data=_performance_snapshot(start,end)
        image_bytes=_performance_card(data,"24-HOUR PERFORMANCE",f"{start:%d %b %H:%M} – {end:%d %b %H:%M} UTC")
        caption=(f"*SmartFXVIP — 24-Hour Performance*\n"
                 f"Signals: {data['signals']} | Wins: {data['wins']} | Losses: {data['losses']}\n"
                 f"Win rate: {data['win_rate']}% | Best pair: {data['best_pair']}\n"
                 f"Most active: {data['most_active_pair']}")
        sent=send_signal_group_photo(image_bytes,caption=caption)
        if sent: log_info("24-hour performance recap sent to SmartFXVIP.")
        return sent
    except Exception as e:
        log_error(f"Daily group performance recap skipped: {e}"); return False


def send_daily_public_performance():
    try:
        start,end=_utc_window(hours=24)
        data=_performance_snapshot(start,end)
        image_bytes=_performance_card(data,"DAILY PERFORMANCE",f"Crypto + Forex  ·  {start:%d %b} to {end:%d %b} UTC",invite=True)
        caption=(f"*SmartFS Daily Performance*\n"
                 f"Last 24 hours: {data['signals']} signals · {data['wins']} wins · {data['losses']} losses\n"
                 f"Win rate: {data['win_rate']}%\n\n"
                 "Join SmartFXVIP for live signals and daily performance updates.")
        sent=send_public_photo(image_bytes,caption=caption)
        if sent: log_info("Daily public performance card posted.")
        return sent
    except Exception as e:
        log_error(f"Daily public performance update skipped: {e}"); return False


def send_weekly_summary():
    """Sunday public weekly card; no private weekly report is sent."""
    try:
        start,end=_utc_window(weekly=True)
        data=_performance_snapshot(start,end)
        image_bytes=_performance_card(data,"WEEKLY PERFORMANCE",f"Week of {start:%d %b %Y}  ·  Crypto + Forex",invite=True)
        caption=(f"*SmartFS Weekly Performance*\nSignals: {data['signals']} · Wins: {data['wins']} · Losses: {data['losses']}\n"
                 f"Win rate: {data['win_rate']}% · Best pair: {data['best_pair']}\n\n"
                 "Join SmartFXVIP for live signals and daily updates.")
        sent=send_public_photo(image_bytes,caption=caption)
        if sent: log_info("Weekly public performance card posted.")
        return sent
    except Exception as e:
        log_error(f"Weekly public performance card skipped: {e}"); return False


def send_weekly_public_update():
    return send_weekly_summary()


def send_daily_market_outlook():
    """Publish a factual 4H Crypto + Forex snapshot; Gold and news are excluded."""
    rows=[]
    try:
        from smc_analysis import get_trend_direction
    except Exception as e:
        log_error(f"Daily outlook unavailable: trend helper import failed: {e}"); return False
    for pair in CRYPTO_PAIRS + FOREX_PAIRS:
        market_type="crypto" if pair in CRYPTO_PAIRS else "forex"
        try:
            candles=get_candles(pair,"4h",market_type,use_cache=True)
            if not candles or len(candles)<200:
                rows.append((pair,"DATA NOT READY","—")); continue
            bias=get_trend_direction(candles)
            price=float(candles[-1].get("close"))
            rows.append((pair,bias if bias in ("BUY","SELL") else "SIDEWAYS",f"{price:.5f}" if price<1000 else f"{price:,.2f}"))
        except Exception as e:
            log_error(f"Daily outlook snapshot failed for {pair}: {e}")
            rows.append((pair,"UNAVAILABLE","—"))
    W,H=1000,850
    img=Image.new("RGB",(W,H),(7,12,16)); d=ImageDraw.Draw(img)
    try: fb=_card_font(52,True); fm=_card_font(30,True); fs=_card_font(24)
    except Exception: fb=fm=fs=ImageFont.load_default()
    green=(90,235,145); white=(242,246,248); muted=(155,170,178)
    d.rounded_rectangle((45,40,955,810),radius=30,fill=(10,18,22),outline=(45,75,65),width=2)
    d.text((85,75),"SFX  SmartFS",font=fm,fill=green)
    d.text((85,155),"DAILY MARKET OUTLOOK",font=fb,fill=white)
    d.text((88,230),f"Crypto + Forex  ·  {datetime.utcnow():%A, %d %B %Y}  ·  4H bias",font=fs,fill=muted)
    y=315
    for pair,bias,price in rows:
        d.rounded_rectangle((82,y,918,y+76),radius=15,fill=(17,29,33),outline=(37,57,54),width=1)
        d.text((110,y+20),pair,font=fm,fill=white)
        color=green if bias=="BUY" else (245,145,115) if bias=="SELL" else muted
        d.text((590,y+23),bias,font=fs,fill=color)
        d.text((875,y+23),price,font=fs,fill=muted,anchor="ra")
        y+=91
    d.text((88,760),"Market snapshot only — not a guaranteed signal or financial advice.",font=fs,fill=muted)
    buf=io.BytesIO(); img.save(buf,format="PNG",optimize=True)
    sent=send_public_photo(buf.getvalue(),caption="*SmartFS Daily Market Outlook* — Crypto + Forex 4H snapshot. Gold excluded.")
    if sent: log_info("Daily Crypto + Forex market outlook posted to public channel.")
    return sent


# ==========================================================
# BACKGROUND LOOPS
# ==========================================================

def analysis_loop():
    while True:
        try:
            # Shared scanner cadence remains alive; no retired strategy is invoked.
            run_crypto_analysis()
            run_forex_analysis()
        except Exception as e:
            log_error(f"Analysis loop error: {e}")

        update_heartbeat("analysis")
        db_update_bot_status()
        time.sleep(ANALYSIS_LOOP_SECONDS)


def check_expiry_followups():
    """
    Runs on the existing trade_monitor_loop cadence. For every
    unresolved expiry_followups row, checks the current price the
    same way monitor_trades() already does for live trades, and
    records a late TP1/SL hit if one occurs - or marks the row
    resolved with no hit once the follow-up window runs out.

    Read-only with respect to everything else: never touches the
    signals table, active_trades, or any WIN/LOSS/EXPIRED status.
    """
    if not DATABASE_URL:
        return

    try:
        conn = get_db_connection()
        with conn:
            with conn.cursor() as cur:
                cur.execute("""
                    SELECT id, signal_id, pair, market_type, timeframe,
                           direction, entry, tp1, sl, expired_at,
                           followup_window_hours
                    FROM expiry_followups
                    WHERE resolved = false
                """)
                columns = [desc[0] for desc in cur.description]
                pending = [dict(zip(columns, row)) for row in cur.fetchall()]
        conn.close()
    except Exception as e:
        log_error(f"Failed to fetch pending expiry follow-ups: {e}")
        return

    for row in pending:
        try:
            expired_at = row["expired_at"]
            if expired_at.tzinfo is None:
                hours_since_expired = (
                    datetime.utcnow() - expired_at
                ).total_seconds() / 3600.0
            else:
                hours_since_expired = (
                    datetime.now(expired_at.tzinfo) - expired_at
                ).total_seconds() / 3600.0

            direction = row["direction"]
            late_hit = None

            if row["market_type"] == "forex":
                # Candle timestamps are parsed as naive UTC datetimes.
                # Normalize expired_at to the same convention before comparison.
                candle_start = (
                    expired_at.astimezone(timezone.utc).replace(tzinfo=None)
                    if expired_at.tzinfo is not None else expired_at
                )
                fake_trade = {
                    "pair": row["pair"], "direction": direction,
                    "sl": row["sl"], "tp1": row["tp1"],
                    "market_type": "forex", "timeframe": row["timeframe"],
                    "opened_at": candle_start.isoformat(),
                }
                outcome, _ = check_forex_candles_for_hit(fake_trade)
                if outcome == "LOSS":
                    late_hit = "SL"
                elif outcome == "WIN":
                    late_hit = "TP1"

            if late_hit is None:
                price = get_current_price(row["pair"], row["market_type"])

                hit_sl = (
                    (direction == "BUY" and price <= row["sl"])
                    or (direction == "SELL" and price >= row["sl"])
                )
                hit_tp1 = (
                    (direction == "BUY" and price >= row["tp1"])
                    or (direction == "SELL" and price <= row["tp1"])
                )

                if hit_sl:
                    late_hit = "SL"
                elif hit_tp1:
                    late_hit = "TP1"

            if late_hit is not None:
                conn = get_db_connection()
                with conn:
                    with conn.cursor() as cur:
                        cur.execute("""
                            UPDATE expiry_followups
                            SET late_hit = %s,
                                late_hit_at = %s,
                                late_hit_hours_after_expiry = %s,
                                resolved = true
                            WHERE id = %s
                        """, (late_hit, datetime.utcnow(),
                              round(hours_since_expired, 2), row["id"]))
                conn.close()

            elif hours_since_expired >= row["followup_window_hours"]:
                conn = get_db_connection()
                with conn:
                    with conn.cursor() as cur:
                        cur.execute("""
                            UPDATE expiry_followups
                            SET resolved = true
                            WHERE id = %s
                        """, (row["id"],))
                conn.close()

            # A previously recorded failure for this row is no longer active.
            db_resolve_system_issue(f"expiry-followup-row:{row['id']}")

        except Exception as e:
            log_error(
                f"Expiry follow-up check failed for signal "
                f"#{row.get('signal_id')}: {e}",
                issue_key=f"expiry-followup-row:{row.get('id')}",
            )
            continue


def trade_monitor_loop():
    while True:
        try:
            monitor_trades()
            check_expiry_followups()
        except Exception as e:
            log_error(f"Trade monitor loop error: {e}")

        update_heartbeat("trade_monitor")
        time.sleep(TRADE_MONITOR_SECONDS)


def daily_summary_loop():
    sent_morning_on = None
    sent_evening_on = None
    sent_weekly_public_on = None
    sent_daily_performance_on = None
    sent_outlook_on = None
    reset_on = None

    while True:
        try:
            now = datetime.utcnow()
            today = now.date()

            # Reset daily stats once per day at midnight UTC, so the
            # morning/evening reports reflect today only.
            if now.hour == 0 and now.minute < 2 and reset_on != today:
                reset_daily_stats()
                reset_on = today

            # Ghana uses UTC. Existing private 08:00 and 20:00 reports remain unchanged.
            if now.hour == 8 and now.minute < 2 and sent_morning_on != today:
                send_morning_report()
                sent_morning_on = today

            if now.hour == 20 and now.minute < 2 and sent_evening_on != today:
                send_evening_report()
                sent_evening_on = today

            # Daily performance: previous rolling 24 hours, once at 00:05 UTC.
            if now.hour == 0 and 5 <= now.minute < 7 and sent_daily_performance_on != today:
                send_daily_group_performance()
                send_daily_public_performance()
                sent_daily_performance_on = today

            # Public daily outlook at 08:00 UTC; private morning report remains unchanged.
            if now.hour == 8 and now.minute < 2 and sent_outlook_on != today:
                send_daily_market_outlook()
                sent_outlook_on = today

            # Weekly public performance card on Sunday at 21:10 UTC.
            if (now.weekday() == 6 and now.hour == 21 and 10 <= now.minute < 12
                    and sent_weekly_public_on != today):
                send_weekly_summary()
                sent_weekly_public_on = today

        except Exception as e:
            log_error(f"Daily summary loop error: {e}")

        update_heartbeat("daily_summary")
        time.sleep(SUMMARY_CHECK_SECONDS)


def watchdog_loop():
    """
    Checks that all three background loops are still alive and ticking.
    If one goes quiet for far longer than its normal interval, it means
    that loop has stalled - this sends a private alert so it doesn't
    fail silently for hours/days without you knowing.
    """
    expected_intervals = {
        "analysis": ANALYSIS_LOOP_SECONDS,
        "trade_monitor": TRADE_MONITOR_SECONDS,
        "daily_summary": SUMMARY_CHECK_SECONDS,
    }

    already_alerted = set()

    while True:
        time.sleep(300)  # check every 5 minutes

        now = time.time()
        with state_lock:
            snapshot = dict(loop_heartbeats)

        for name, interval in expected_intervals.items():
            last = snapshot.get(name)

            if last is None:
                continue

            stalled = (now - last) > interval * 5

            if stalled and name not in already_alerted:
                minutes = int((now - last) / 60)
                log_error(f"Watchdog: {name} loop appears stuck (no heartbeat in {minutes}m).")
                send_private_message(
                    f"⚠️ Warning: the {name} loop hasn't updated in {minutes} minutes. "
                    "The bot may need a manual restart."
                )
                send_push_to_all(
                    "bot_status_alerts",
                    "SmartFX Bot ⚠️",
                    f"The {name} loop hasn't updated in {minutes} minutes.",
                    url="dashboard.html",
                )
                already_alerted.add(name)

            elif not stalled and name in already_alerted:
                send_push_to_all(
                    "bot_status_alerts",
                    "SmartFX Bot 🟢",
                    f"The {name} loop is back to normal.",
                    url="dashboard.html",
                )
                already_alerted.discard(name)

        # Forex-specific stall check, separate from the loop above.
        # loop_heartbeats["analysis"] updates every cycle regardless of
        # whether forex actually did anything that cycle, so it can
        # never catch a forex-only stall on its own - crypto succeeding
        # every cycle keeps that heartbeat looking perfectly healthy no
        # matter what forex is doing (this is exactly what happened
        # with Signal #0058: forex went quiet for over an hour with the
        # general analysis loop never once flagging it). Only checked
        # while the forex market is actually open, since it's expected
        # to go quiet on its own otherwise.
        with state_lock:
            forex_last = forex_scan_heartbeat

        if is_forex_open() and forex_last:
            forex_stalled = (now - forex_last) > FOREX_SCAN_STALL_SECONDS

            if forex_stalled and "forex_scan" not in already_alerted:
                minutes = int((now - forex_last) / 60)
                log_error(f"[FOREX-SCAN-STALLED] No completed forex scan in {minutes}m.")
                send_private_message(
                    f"⚠️ Warning: forex scanning hasn't completed a cycle in {minutes} "
                    "minutes even though the forex market is open. New forex signals "
                    "and pair-status refresh may be degraded - worth checking service "
                    "logs or restarting the bot."
                )
                already_alerted.add("forex_scan")

            elif not forex_stalled and "forex_scan" in already_alerted:
                already_alerted.discard("forex_scan")

        # Resolve only issues that have been quiet for 24h, and only after
        # the helper verifies all core loop heartbeats plus database health.
        auto_resolve_quiet_system_issues()

        # News engine monitoring is disabled at the user's request.
        # It must not generate warnings or interact with the trading bot.


def start_background_threads():
    global _threads_started

    if _threads_started:
        return

    _threads_started = True

    check_env()
    init_db()
    ensure_bot_started_at()
    seed_signal_id_counter()
    resume_open_trades_from_db()

    threading.Thread(target=analysis_loop, daemon=True).start()
    threading.Thread(target=trade_monitor_loop, daemon=True).start()
    threading.Thread(target=daily_summary_loop, daemon=True).start()
    threading.Thread(target=watchdog_loop, daemon=True).start()

    # News engine is intentionally disabled completely at the user's request.
    # Do not configure or start its background thread: no calendar fetches,
    # news alerts, news status updates, or news-related signal blocking.

    # Gold Reversal Scalper paper engine. It is Engine B's sole trade-execution
    # path and persists to its own ledger, independently of Engine A AutoBot.
    # Internal strategy_version=V3 remains for existing scanner compatibility.
    if GOLD_SCALPER_AVAILABLE and gold_runner is not None:
        try:
            def _gold_event_handler(event_type, payload):
                try:
                    pair = "XAU/USD"
                    market_type = "forex"
                    sv = "V3"
                    variant = "GOLD_REVERSAL_SCALPER"
                    display = "Gold Reversal Scalper"

                    if event_type == "gold_scan_update":
                        scan_payload = dict(payload or {})
                        snap = str(scan_payload.get("snapshot_status") or "").upper()
                        scan_state = str(scan_payload.get("status") or "").upper()
                        if not is_forex_open() and scan_state in ("DATA_UNAVAILABLE", "STALE_DATA", "WAITING_FOR_CANDLE"):
                            scan_payload.update({"status":"MARKET_CLOSED", "stage":"Gold market closed · waiting for the next trading session", "reason":"market_closed"})
                            snap = "MARKET_CLOSED"
                        changed = db_update_gold_scan_status(scan_payload)
                        scan_state = str(scan_payload.get("status") or "").upper()
                        if snap in ("NO_DATA", "DATA_UNAVAILABLE") or scan_state == "DATA_UNAVAILABLE":
                            db_record_system_issue("Gold market data unavailable", str(scan_payload.get("reason") or scan_payload.get("stage") or "No completed Gold candles"),
                                component="Market Data", strategy_version="V3", severity="warning", issue_key="gold-data-unavailable",
                                details={"candles_1m":scan_payload.get("candles_1m"),"candles_5m":scan_payload.get("candles_5m"),"candles_15m":scan_payload.get("candles_15m"),"data_details":scan_payload.get("data_details")})
                        else:
                            db_resolve_system_issue("gold-data-unavailable")
                        if snap == "STALE_DATA" or scan_state == "STALE_DATA":
                            db_record_system_issue("Gold candle feed is stale", str(scan_payload.get("reason") or scan_payload.get("stage") or "Waiting for fresh candles"),
                                component="Market Data", strategy_version="V3", severity="warning", issue_key="gold-stale-data",
                                details={"candles_1m":scan_payload.get("candles_1m"),"candles_5m":scan_payload.get("candles_5m"),"candles_15m":scan_payload.get("candles_15m"),"data_details":scan_payload.get("data_details")})
                        else:
                            db_resolve_system_issue("gold-stale-data")
                        if scan_state == "ERROR":
                            db_record_system_issue("Gold scanner error", str(scan_payload.get("reason") or scan_payload.get("stage") or "Unknown scanner error"),
                                component="Gold Strategy", strategy_version="V3", severity="error", issue_key="gold-scan-error")
                        else:
                            db_resolve_system_issue("gold-scan-error")
                            db_resolve_system_issue("gold-runner-error")
                        if changed:
                            outcome = str(scan_payload.get("status") or "NO_SETUP").upper()
                            reason = str(scan_payload.get("reason") or "")
                            stage = str(scan_payload.get("stage") or "")
                            candidate = str(scan_payload.get("direction") or "").upper() or None
                            db_insert_strategy_scan_log(
                                pair, market_type, sv, "1m", candidate,
                                bool(candidate), outcome,
                                failed_gate=stage or None,
                                reason=reason or stage or None,
                                gate_results=scan_payload.get("gate_results") or [],
                                details={
                                    "progress_pct": scan_payload.get("progress_pct"),
                                    "stage": stage,
                                    "snapshot_status": scan_payload.get("snapshot_status"),
                                    "candles_1m": scan_payload.get("candles_1m"),
                                    "candles_5m": scan_payload.get("candles_5m"),
                                    "candles_15m": scan_payload.get("candles_15m"),
                                    "data_details": scan_payload.get("data_details"),
                                    "higher_timeframe": scan_payload.get("higher_timeframe"),
                                    "bias_timeframe": "15m",
                                    "confirmation_timeframe": "5m",
                                },
                            )
                        return

                    if event_type == "gold_signal_opened":
                        direction = str(payload.get("direction") or "").upper()
                        entry, sl = payload.get("entry"), payload.get("sl")
                        trade_id = payload.get("trade_id")
                        if direction not in ("BUY", "SELL") or entry is None or sl is None or not trade_id:
                            log_error("Gold open event rejected: missing direction, entry, SL, or trade_id")
                            return
                        try:
                            signal_number = db_create_gold_paper_trade(payload)
                        except Exception as db_error:
                            log_error(f"Gold paper trade #{trade_id} could not be persisted: {db_error}")
                            signal_number = None
                        number_text = f"Signal #{signal_number}" if signal_number is not None else "Signal number unavailable"
                        db_log_activity(
                            "signal",
                            f"{display} {direction} {pair} @ {entry} ({number_text})",
                            strategy_version=sv,
                        )
                        send_private_message(
                            f"🟡 *{display}*\n"
                            f"*{number_text}*\n"
                            f"*{pair}* · *{direction}* · 1m entry / 5m confirm / 15m bias\n"
                            f"Entry: `{entry}`\n"
                            f"Original Stop Loss: `{sl}`\n"
                            f"TP1 +1R closes 25%; remaining 75% stays open toward TP5 (+5R).\n"
                            f"After TP1, stop trails only behind confirmed 1m swing structure with an ATR buffer.\n"
                            f"A confirmed opposite signal can still close/reverse the position."
                        )

                    elif event_type == "gold_tp1_partial_closed":
                        try:
                            db_update_gold_paper_progress({**(payload or {}),
                                "current_price": payload.get("partial_price"),
                                "remaining_quantity": payload.get("remaining_quantity"),
                                "partial_realized_pnl": payload.get("partial_realized_pnl"),
                                "tp1_closed": True,
                                "tp1_partial_quantity": payload.get("partial_quantity"),
                                "tp1_partial_price": payload.get("partial_price"),
                                "balance_after": payload.get("balance_after"),
                                "reached_milestones": payload.get("reached_milestones") or [],
                                "bar_time": payload.get("bar_time")})
                            db_log_activity("trade_progress", f"{display} {payload.get('direction')} TP1 reached · 25% closed · 75% remains", strategy_version=sv)
                            send_private_message(f"🟢 *{display} · TP1 reached*\n25% closed at `{payload.get('partial_price')}`.\nRealized partial P/L: `{payload.get('partial_realized_pnl')}`\nRemaining position: 75% · structure trailing active after confirmed swing.")
                        except Exception as partial_error:
                            log_error(f"Gold TP1 partial-close persistence failed: {partial_error}")

                    elif event_type == "gold_structure_stop_advanced":
                        try:
                            db_update_gold_paper_progress({**(payload or {}),
                                "current_price": payload.get("active_stop_loss"),
                                "active_stop_loss": payload.get("active_stop_loss"),
                                "trailing_stop_activated": True,
                                "last_trailing_swing": payload.get("swing_level"),
                                "bar_time": payload.get("bar_time")})
                            db_log_activity("trade_progress", f"{display} {payload.get('direction')} structure stop advanced to {payload.get('active_stop_loss')}", strategy_version=sv)
                            send_private_message(f"🛡️ *{display} · Structure stop advanced*\nConfirmed swing: `{payload.get('swing_level')}`\nNew protective stop: `{payload.get('active_stop_loss')}`")
                        except Exception as trail_error:
                            log_error(f"Gold structure trailing-stop persistence failed: {trail_error}")

                    elif event_type == "gold_stop_milestone_advanced":
                        try:
                            progress_result = db_update_gold_paper_progress({**(payload or {}),
                                "current_price": payload.get("active_stop_loss"),
                                "current_rr": payload.get("locked_r", 0),
                                "max_favorable_r": max(payload.get("reached_milestones") or [0]),
                                "reached_milestones": payload.get("reached_milestones") or [],
                                "breakeven_activated": True,
                                "bar_time": payload.get("bar_time"),
                            }) or {}
                            db_log_activity("trade_progress", f"{display} {payload.get('direction')} reached TP{payload.get('milestone_reached')} · stop protected at +{payload.get('locked_r')}R", strategy_version=sv)
                            send_private_message(f"🛡️ *{display} · TP{payload.get('milestone_reached')} stop advanced*\nProtected stop: `{payload.get('active_stop_loss')}` (+{payload.get('locked_r')}R). Full position remains open.")
                        except Exception as lock_error:
                            log_error(f"Gold milestone stop update failed: {lock_error}")

                    elif event_type == "gold_bar_processed":
                        try:
                            db_update_gold_last_processed_bar(payload or {})
                        except Exception as bar_error:
                            log_error(f"Gold last-bar checkpoint failed: {bar_error}")

                    elif event_type == "gold_trade_progress":
                        try:
                            progress_result = db_update_gold_paper_progress(payload or {}) or {}
                            # 1R has its own dedicated profit-lock notification.
                            # 3R is reported by the final TAKE_PROFIT close message.
                        except Exception as progress_error:
                            log_error(f"Gold paper progress update failed: {progress_error}")

                    elif event_type == "gold_trade_closed":
                        direction = str(payload.get("direction") or "").upper()
                        result_raw = str(payload.get("result") or "BREAKEVEN").upper()
                        exit_reason = str(payload.get("exit_reason") or "").upper()
                        try:
                            saved = db_close_gold_paper_trade(payload)
                        except Exception as db_error:
                            log_error(f"Gold paper trade close could not be persisted: {db_error}")
                            saved = False
                        pnl_val = float(payload.get("pnl") or 0)
                        duration = payload.get("hold_bars", 0)
                        milestone_text = ", ".join(f"{m}R" for m in (payload.get("reached_milestones") or [])) or "None"
                        db_log_activity(
                            "trade_outcome",
                            f"{display} {direction} {result_raw} ({exit_reason}) · P/L {pnl_val:.2f}",
                            strategy_version=sv,
                        )
                        send_private_message(
                            f"🟡 *{display} · Trade Closed*\n"
                            f"*{result_raw}* · {direction}\n"
                            f"Entry: `{payload.get('entry_price')}`\n"
                            f"Exit: `{payload.get('exit_price')}`\n"
                            f"Reason: *{exit_reason}*\n"
                            f"P/L: `{pnl_val:.2f}` ({payload.get('realized_rr', payload.get('pnl_r', 0)):.2f}R)\n"
                            f"Best move: `{payload.get('max_favorable_r', 0):.2f}R`\n"
                            f"Milestones reached: {milestone_text}\n"
                            f"Duration: {duration} completed 1m bars\n"
                            f"Balance: `{payload.get('balance_after')}`"
                            + ("\n⚠️ Database close not confirmed." if not saved else "")
                        )

                    elif event_type == "gold_runner_error":
                        db_record_system_issue("Gold runner stopped or failed", str(payload.get("error") or "Unknown runner error"),
                            component="Gold Strategy", strategy_version="V3", severity="critical", issue_key="gold-runner-error")
                        send_private_message(
                            f"🟡 {display} runner error: {payload.get('error')}"
                        )
                        db_log_activity(
                            "error",
                            f"{display} error: {payload.get('error')}",
                            strategy_version=sv,
                        )

                except Exception as e:
                    log_error(f"Gold Engine B handler failed: {e}")

            gold_runner.register_event_callback(_gold_event_handler)
            gold_runner.set_position_loader(db_get_gold_open_state)
            started = gold_runner.start_gold_runner(loop_seconds=30)
            log_info(
                f"Gold Reversal Scalper runner "
                f"{'started' if started else 'already running'} "
                f"(Engine B Gold Paper Trading; generic Engine B AutoBot execution is retired)."
            )
        except Exception as e:
            log_error(f"Failed to start Gold runner: {e}")

    log_info(f"Background threads started: analysis, trade monitor, daily summary, watchdog, news engine. ({BOT_NAME} v{VERSION})")
    db_log_activity("bot_restart", f"Bot started ({BOT_NAME} v{VERSION})")

    send_private_message(f"🤖 {BOT_NAME} v{VERSION} started and running.")


# ==========================================================
# FLASK APP
# ==========================================================

app = Flask(__name__)


@app.route("/")
def index():
    return f"{BOT_NAME} v{VERSION} is running."


@app.route("/analyze/crypto")
def analyze_crypto_route():
    threading.Thread(target=run_crypto_analysis, daemon=True).start()
    return jsonify({"status": "crypto analysis triggered"})


@app.route("/analyze/forex")
def analyze_forex_route():
    threading.Thread(target=run_forex_analysis, daemon=True).start()
    return jsonify({"status": "forex analysis triggered"})


@app.route("/morning-report")
def morning_report_route():
    sent = send_morning_report()
    return jsonify({"status": "sent" if sent else "failed"})


@app.route("/evening-report")
def evening_report_route():
    sent = send_evening_report()
    return jsonify({"status": "sent" if sent else "failed"})


@app.route("/weekly-summary")
def weekly_summary_route():
    sent = send_weekly_summary()
    return jsonify({"status": "sent" if sent else "failed"})



@app.route("/gold/status")
def gold_status_route():
    """Paper-only Gold Reversal Scalper status (isolated from main strategy)."""
    if not GOLD_SCALPER_AVAILABLE or gold_runner is None:
        return jsonify({"available": False, "reason": "gold scalper module not loaded"}), 503
    st = gold_runner.get_status()
    st["available"] = True
    return jsonify(st)


@app.route("/gold/trades")
def gold_trades_route():
    if not GOLD_SCALPER_AVAILABLE or gold_runner is None:
        return jsonify({"available": False, "trades": []}), 503
    try:
        trades = db_get_gold_paper_trades(100)
        return jsonify({"available": True, "trades": trades, "source": "database"})
    except Exception as e:
        log_error(f"Gold trade history read failed: {e}")
        return jsonify({"available": True, "trades": [], "source": "database", "error": "history_unavailable"}), 503


@app.route("/gold/risk", methods=["GET", "POST"])
def gold_risk_route():
    """Get or set Gold paper risk percent (1, 2, or 5)."""
    from flask import request
    if not GOLD_SCALPER_AVAILABLE or gold_runner is None:
        return jsonify({"available": False}), 503
    if request.method == "POST":
        data = request.get_json(silent=True) or {}
        try:
            rp = float(data.get("risk_percent", 1))
            result = gold_runner.set_risk_percent(rp)
            return jsonify(result)
        except Exception as e:
            return jsonify({"ok": False, "error": str(e)}), 400
    st = gold_runner.get_status()
    return jsonify({"risk_percent": st.get("risk_percent"), "allowed": [1.0, 2.0, 5.0]})


@app.route("/health")

def health_route():
    """Web process + background loop health. Prefer additive fields for dashboard."""
    now = time.time()
    # Stale thresholds (seconds) — analysis typically cycles faster; monitor similar
    ANALYSIS_STALE = 900   # 15 min
    MONITOR_STALE = 600    # 10 min
    SUMMARY_STALE = 90000  # daily loop can be quiet for long stretches

    with state_lock:
        stats_buckets = [dict(v) for k, v in global_stats.items()]
        aggregate_stats = _empty_global_bucket()
        for bucket in stats_buckets:
            for key in aggregate_stats:
                aggregate_stats[key] += bucket.get(key, 0)
        active_count = len(active_trades)
        hb = dict(loop_heartbeats)
        err_count = _ops_errors

    def _age(name):
        ts = hb.get(name)
        if not ts:
            return None
        return round(now - float(ts), 1)

    def _ok(name, stale_after):
        age = _age(name)
        if age is None:
            return False
        return age <= stale_after

    analysis_ok = _ok("analysis", ANALYSIS_STALE)
    monitor_ok = _ok("trade_monitor", MONITOR_STALE)
    summary_ok = _ok("daily_summary", SUMMARY_STALE)

    # Overall: web is up; "healthy" only if analysis + trade_monitor heartbeats are fresh
    if analysis_ok and monitor_ok:
        overall = "healthy"
    elif analysis_ok or monitor_ok:
        overall = "degraded"
    else:
        overall = "unhealthy"

    # Optional last_scan_at from bot_status (best-effort, non-fatal)
    last_scan_at = None
    try:
        if DATABASE_URL:
            conn = get_db_connection()
            with conn:
                with conn.cursor() as cur:
                    cur.execute("SELECT last_scan_at FROM bot_status WHERE id = 1")
                    row = cur.fetchone()
                    if row and row[0] is not None:
                        last_scan_at = row[0].isoformat() if hasattr(row[0], "isoformat") else str(row[0])
            conn.close()
    except Exception:
        pass

    return jsonify({
        # Existing fields (preserved)
        "status": "running",
        "strategy_ready": True,
        "signal_generation_enabled": is_v2_strategy_enabled(),
        "auto_trading_entries_enabled": is_v2_strategy_enabled(),
        "public_channel_enabled": PUBLIC_MODE,
        "version": VERSION,
        "bot_name": BOT_NAME,
        "active_trades": active_count,
        "stats": aggregate_stats,
        "errors": err_count,
        "checked_at": datetime.utcnow().isoformat(),
        # Additive health fields
        "health": overall,
        "web_alive": True,
        "analysis_loop_ok": analysis_ok,
        "trade_monitor_ok": monitor_ok,
        "daily_summary_ok": summary_ok,
        "heartbeats": {
            "analysis": hb.get("analysis"),
            "trade_monitor": hb.get("trade_monitor"),
            "daily_summary": hb.get("daily_summary"),
            "analysis_age_sec": _age("analysis"),
            "trade_monitor_age_sec": _age("monitor") if False else _age("trade_monitor"),
            "daily_summary_age_sec": _age("daily_summary"),
        },
        "last_scan_at": last_scan_at,
    })




# ==========================================================
# ENTRY POINT
# ==========================================================

start_background_threads()

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port)

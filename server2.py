import os
import json
import math
import re
import time
import logging
import threading
import requests
from datetime import datetime, timezone, timedelta
from flask import Flask, request, jsonify
from coindcx_client import CoinDCXFutures

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("bot")

API_KEY = os.environ.get("COINDCX_API_KEY", "")
API_SECRET = os.environ.get("COINDCX_API_SECRET", "")
WEBHOOK_SECRET = os.environ.get("WEBHOOK_SECRET", "")
DEFAULT_LEVERAGE = int(os.environ.get("DEFAULT_LEVERAGE", "5"))
DEFAULT_MARGIN = os.environ.get("DEFAULT_MARGIN", "INR")

# ─── Auth helpers (fail CLOSED, constant-time) ───────────────
# Every authenticated path (the webhook + all admin endpoints) routes through
# _secret_ok(). If WEBHOOK_SECRET is unset/empty the check returns False, so a
# misconfigured deploy REJECTS rather than silently exposing destructive
# endpoints to the internet. compare_digest avoids a timing side-channel.
import hmac as _hmac_cmp

if not WEBHOOK_SECRET:
    logging.getLogger("bot").warning(
        "⚠️ WEBHOOK_SECRET is empty — ALL authenticated endpoints will reject. "
        "Set WEBHOOK_SECRET in the environment before going live."
    )

def _secret_ok(provided):
    """Constant-time secret check. Fails closed when WEBHOOK_SECRET is unset."""
    if not WEBHOOK_SECRET:
        return False
    if not provided:
        return False
    return _hmac_cmp.compare_digest(str(provided), WEBHOOK_SECRET)

def _request_secret():
    """Pull the secret from the X-Auth-Secret header (preferred — keeps it out
    of access logs / browser history) or the ?secret= query param (legacy)."""
    return request.headers.get("X-Auth-Secret") or request.args.get("secret")

def _redact(d):
    """Copy of a webhook payload with the secret masked, for safe logging."""
    if not isinstance(d, dict):
        return d
    out = dict(d)
    if "secret" in out:
        out["secret"] = "***"
    return out

app = Flask(__name__)
client = CoinDCXFutures(API_KEY, API_SECRET)

# ─── Signed POST helper ──────────────────────────────────────
import requests as _req
import hmac as _hmac
import hashlib as _hashlib

def _sign_post(endpoint, body):
    body["timestamp"] = int(round(time.time() * 1000))
    json_body = json.dumps(body, separators=(",", ":"))
    sig = _hmac.new(API_SECRET.encode(), json_body.encode(), _hashlib.sha256).hexdigest()
    headers = {"Content-Type": "application/json", "X-AUTH-APIKEY": API_KEY, "X-AUTH-SIGNATURE": sig}
    return _req.post(f"https://api.coindcx.com{endpoint}", data=json_body, headers=headers, timeout=15)

def _signed_get(endpoint, body=None):
    """Some CoinDCX endpoints (futures wallets) take signed GETs.
    Sends the signed JSON body alongside a GET. Returns the raw response."""
    body = (body or {}).copy()
    body["timestamp"] = int(round(time.time() * 1000))
    json_body = json.dumps(body, separators=(",", ":"))
    sig = _hmac.new(API_SECRET.encode(), json_body.encode(), _hashlib.sha256).hexdigest()
    headers = {"Content-Type": "application/json", "X-AUTH-APIKEY": API_KEY, "X-AUTH-SIGNATURE": sig}
    return _req.get(f"https://api.coindcx.com{endpoint}", data=json_body, headers=headers, timeout=15)

# ─── Tick Size Caches ──────────────────────────────────────────
# tick_cache:     price tick from base_currency_precision (used for SL/price rounding)
# qty_step_cache: quantity step from the `step` field (used for order qty rounding)
# These are TWO DIFFERENT precisions in CoinDCX's API and must not be conflated.
tick_cache = {}
qty_step_cache = {}
tick_cache_time = 0
TICK_CACHE_TTL = 3600

def load_tick_sizes():
    global tick_cache, qty_step_cache, tick_cache_time
    try:
        resp = _req.get("https://api.coindcx.com/exchange/v1/markets_details", timeout=15)
        data = resp.json()
        for m in data:
            pair = m.get("pair", "")
            prec = m.get("base_currency_precision")
            step = m.get("step")

            # Price tick (from base_currency_precision) — for SL/price rounding
            if prec is not None:
                try:
                    tick = 10 ** (-int(prec))
                    if pair.startswith("B-"):
                        tick_cache[pair] = tick
                    elif pair.startswith("KC-") and pair.endswith("_USDT"):
                        b_pair = "B-" + pair[3:]
                        if b_pair not in tick_cache:
                            tick_cache[b_pair] = tick
                except (TypeError, ValueError):
                    pass

            # Quantity step (from `step` field) — for order qty rounding
            # This is the SEPARATE precision rule CoinDCX enforces on quantity:
            # e.g. WLD has step=1.0 (whole numbers) even though base_precision suggests 4 decimals.
            if step is not None:
                try:
                    step_f = float(step)
                    if step_f > 0:
                        if pair.startswith("B-"):
                            qty_step_cache[pair] = step_f
                        elif pair.startswith("KC-") and pair.endswith("_USDT"):
                            b_pair = "B-" + pair[3:]
                            if b_pair not in qty_step_cache:
                                qty_step_cache[b_pair] = step_f
                except (TypeError, ValueError):
                    pass

        tick_cache_time = time.time()
        log.info(f"📊 Loaded price ticks for {len(tick_cache)} pairs, qty steps for {len(qty_step_cache)} pairs")
    except Exception as e:
        log.error(f"❌ Failed to load tick sizes: {e}")

def get_tick_size(symbol):
    global tick_cache_time
    if time.time() - tick_cache_time > TICK_CACHE_TTL or not tick_cache:
        load_tick_sizes()
    return tick_cache.get(symbol)

def get_qty_step(symbol):
    """Return the minimum quantity increment for `symbol` (e.g. 1.0 for WLD, 0.1 for HEMI).
    Reads the `step` field from CoinDCX's /markets_details — this is the value
    the exchange enforces on order quantity (not base_currency_precision)."""
    global tick_cache_time
    if time.time() - tick_cache_time > TICK_CACHE_TTL or not qty_step_cache:
        load_tick_sizes()
    return qty_step_cache.get(symbol)


# ─── Step-aware order placement with self-healing retry ──────
# /markets_details is a SPOT endpoint, but Pine sends FUTURES pairs (B-*).
# For coins where futures step ≠ spot step (e.g. B-ONDO_USDT futures uses 0.1
# while KC-ONDO_USDT spot uses 0.0001), the cache loaded at startup will be
# wrong and CoinDCX rejects the order with:
#   {"code":400,"message":"Quantity should be divisible by 0.1","status":"error"}
#
# Strategy: parse the required step out of that error, learn it into
# qty_step_cache (so the next entry on that symbol is correct without
# a round-trip), re-round the qty, and retry the order ONCE.
DIVISIBILITY_PATTERN = re.compile(r'divisible\s+by\s+([\d.]+)', re.IGNORECASE)

def _parse_step_from_error(err):
    """Extract the required step from a CoinDCX 'divisible by X' error.
    Returns float step or None if not parseable."""
    if not err:
        return None
    s = err if isinstance(err, str) else str(err)
    m = DIVISIBILITY_PATTERN.search(s)
    if not m:
        return None
    try:
        v = float(m.group(1))
        return v if v > 0 else None
    except (TypeError, ValueError):
        return None


def place_order_step_aware(pair, side, qty, price, leverage, margin_ccy, label="order"):
    """Place a market order, self-correcting qty on divisibility rejection.

    Flow:
      1. Send the order with caller's qty.
      2. If CoinDCX returns 'Quantity should be divisible by X', parse X,
         update qty_step_cache[pair]=X, re-round qty DOWN to X, retry ONCE.
      3. Return (result_dict, final_qty_used). On any non-divisibility error
         (insufficient funds, min notional, etc.) returns the original result.

    Robust against /markets_details disagreeing with futures rules. After the
    first reject for a given pair, the learned step persists in qty_step_cache
    and subsequent entries on that pair use it directly (no retry needed).
    """
    result = client.place_order(
        pair=pair, side=side, order_type="market_order",
        total_quantity=qty, leverage=leverage, margin_currency=margin_ccy
    )
    if not (isinstance(result, dict) and result.get("status") == "error"):
        return result, qty

    err_msg = result.get("message", "") or ""
    learned = _parse_step_from_error(err_msg)
    if learned is None:
        return result, qty  # different kind of error — bubble up unchanged

    old = qty_step_cache.get(pair)
    qty_step_cache[pair] = learned
    log.info(f"🧠 Learned step from CoinDCX reject: {pair} step={learned} "
             f"(was cached as {old}) — retrying {label}")

    new_qty = round_down_quantity(qty, price, symbol=pair)
    if new_qty <= 0:
        log.warning(f"⚠️ Retry skipped — re-rounded qty {new_qty} ≤ 0 for {pair}")
        return result, qty
    if abs(new_qty - qty) < 1e-12:
        log.warning(f"⚠️ Retry skipped — re-rounded qty unchanged ({qty}) for {pair}")
        return result, qty

    log.info(f"🔁 Retry {label}: {side.upper()} {new_qty} {pair} (was {qty})")
    retry_result = client.place_order(
        pair=pair, side=side, order_type="market_order",
        total_quantity=new_qty, leverage=leverage, margin_currency=margin_ccy
    )
    return retry_result, new_qty


def round_to_tick(price, tick_size):
    if tick_size is None or tick_size <= 0:
        return price
    decimals = max(0, -math.floor(math.log10(tick_size)))
    return round(math.floor(price / tick_size) * tick_size, decimals)

def round_up_to_tick(price, tick_size):
    if tick_size is None or tick_size <= 0:
        return price
    decimals = max(0, -math.floor(math.log10(tick_size)))
    return round(math.ceil(price / tick_size) * tick_size, decimals)

def round_down_quantity(qty, price, symbol=None):
    """Round qty DOWN to CoinDCX's allowed quantity step.

    When `symbol` is provided, uses the `step` field from /markets_details
    (the exchange-enforced quantity increment). Examples:
      - B-WLD_USDT: step=1.0   → 80.8421 floors to 80
      - B-HEMI_USDT: step=0.1  → 1234.567 floors to 1234.5
      - B-MANTRA_USDT: step=1.0 → whole numbers only

    Falls back to a price-based heuristic only on cache miss. The heuristic
    is conservative — at price ≥ 10 it rounds to 1 decimal, which over-rounds
    for many coins (e.g. 0.198 → 0.1) and was the cause of the GIGGLE book
    failure with 'Minimum order value 588 INR' on 2026-05-10.
    """
    if symbol:
        step = get_qty_step(symbol)
        if step and step > 0:
            decimals = max(0, -math.floor(math.log10(step)))
            # +1e-9: 101.6/0.1 evaluates to 1015.9999999999999 in floating
            # point, and a bare floor() would drop a whole step (→ 101.5).
            return round(math.floor(qty / step + 1e-9) * step, decimals)
    # Fallback heuristic — used only when symbol-specific step is unavailable
    if price >= 1000:
        return math.floor(qty * 1000) / 1000
    elif price >= 100:
        return math.floor(qty * 100) / 100
    elif price >= 10:
        return math.floor(qty * 10) / 10
    else:
        return math.floor(qty)

def infer_tick_from_price(price):
    price_str = f"{price:.10f}".rstrip('0')
    decimals = len(price_str.split('.')[1]) if '.' in price_str else 0
    return 10 ** (-max(1, min(decimals, 8)))

def tick_round_sl(sl_price, entry_price, side, symbol):
    """Round SL away from entry."""
    tick = get_tick_size(symbol)
    if not tick:
        tick = infer_tick_from_price(entry_price)
    if entry_price >= 1.0:
        tick = max(tick, 0.001)
    if side == "buy":
        return round_to_tick(sl_price, tick)
    else:
        return round_up_to_tick(sl_price, tick)


# ═══════════════════════════════════════════════════════════
#  POSITION TRACKING
# ═══════════════════════════════════════════════════════════
# {symbol: {pair, side, qty, original_qty, entry_price, entry_time,
#           order_id, tp_price, sl_price, books_done, leverage, margin_ccy}}

# ─── FLAT-ONLY ENTRIES — the server, not Pine, decides "am I flat?" ───────────
# A flat-to-enter Pine bot decides which signals to take from its SIMULATED
# position. Every TradingView runtime (the chart, each alert) simulates from its
# own first bar, so two runtimes can disagree about whether the bot is flat — an
# alert opens a trade the chart shows no label for (XRP, 2026-10-07 07:29 IST).
# FIX: Pine sends EVERY signal with "flat_only":"1" and the time the setup formed
# ("setup_time", epoch ms). The server applies the bot's two rules to its REAL book:
#   A. no entry while this symbol is held — on EITHER side (never a flip);
#   B. the setup must have formed AFTER this symbol's last exit, i.e. while the
#      server was flat (a setup that formed during a trade is ignored, not queued).
# Alerts that do not send flat_only are untouched — same-side skip, opposite-side
# flip, exactly as before.
# Rule B needs the time each symbol left the book. Rather than tag every close
# path (ladder, profit lock, daily flatten, reconcile, manual), the book records
# it itself: any removal from active_trades stamps _symbol_last_exit.
# In-memory only: after a restart rule B has nothing to compare against until the
# next exit, and passes (fail-open). A setup lives at most "Max bars to wait" bars,
# so the gap is short.
FLAT_ONLY_SETUP_CHECK = os.environ.get("FLAT_ONLY_SETUP_CHECK", "true").lower() == "true"
_symbol_last_exit = {}          # {symbol: unix seconds when it last left active_trades}
_flat_only_skips = {"held": 0, "stale_setup": 0}

# ─── FRESH-LEG FLIP GUARD (2026-10-16 SKR incident) ───
# An opposite entry that lands within FLIP_FRESH_GRACE_SEC of the leg it would
# flip is SKIPPED. The CoinDCX positions endpoint lags a just-filled order by
# 1–2s, so the flip's reduce-only clamp read the fresh SELL as "already flat",
# sent no close, cleared the tracker, then saw the SELL appear and aborted the
# reopen — leaving an UNTRACKED short on the exchange with no ladder, no books
# and no stop. A flip that fast is whipsaw anyway. 0 = off.
try:
    FLIP_FRESH_GRACE_SEC = float(os.environ.get("FLIP_FRESH_GRACE_SEC", "15"))
except ValueError:
    FLIP_FRESH_GRACE_SEC = 15.0
_flip_guard_stats = {"fresh_skips": 0, "readopted": 0}


class _TrackedTrades(dict):
    """A plain dict that also stamps _symbol_last_exit whenever a symbol is removed."""

    @staticmethod
    def _stamp(key):
        try:
            _symbol_last_exit[key] = time.time()
        except Exception:
            pass

    def pop(self, key, *default):
        if key in self:
            self._stamp(key)
        return dict.pop(self, key, *default)

    def __delitem__(self, key):
        if key in self:
            self._stamp(key)
        dict.__delitem__(self, key)

    def popitem(self):
        key, value = dict.popitem(self)
        self._stamp(key)
        return key, value

    def clear(self):
        for key in list(self.keys()):
            self._stamp(key)
        dict.clear(self)


active_trades = _TrackedTrades()

# ─── Trade lock ──────────────────────────────────────────────
# Serializes order-placement + state mutation across the Flask request thread
# and all background workers (profit-lock, loss-lock, baseline, target). The
# old "thread-safe via GIL" assumption only holds for SINGLE dict ops; the real
# sequences here are multi-step (check membership → index → mutate → save) and
# interleave at bytecode boundaries. Without this, a worker's close_all_positions
# can clear active_trades between a book handler's `symbol in active_trades` check
# and its `active_trades[symbol]` access → KeyError (swallowed → silent half-close).
# RLock (not Lock) so a path already holding it can re-enter without self-deadlock.
# Held ONLY around mutation + the order calls that must be atomic with it — never
# across a worker's poll/compute, which would block webhooks for a CoinDCX round-trip.
_trade_lock = threading.RLock()

# ─── Persist active_trades across container restarts ──────────
# Without this, a Railway restart wipes the in-memory dict and orphans
# any open positions on CoinDCX (profit-lock can't see them, books fail
# to match). Saves on every set/clear/book/close-all. Loads on startup.
ACTIVE_TRADES_FILE = os.environ.get("ACTIVE_TRADES_FILE", "/app/data/active_trades.json")

def _save_active_trades():
    # Atomic write: dump to a temp file in the same dir, fsync, then
    # os.replace() over the live file. os.replace is atomic on the same
    # filesystem, so a worker killed mid-write (gunicorn WORKER TIMEOUT)
    # truncates the .tmp file — never the live file. Prevents the
    # "active_trades file empty — starting fresh" orphan-everything boot.
    try:
        os.makedirs(os.path.dirname(ACTIVE_TRADES_FILE), exist_ok=True)
        tmp = f"{ACTIVE_TRADES_FILE}.tmp"
        with open(tmp, "w") as f:
            json.dump(active_trades, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, ACTIVE_TRADES_FILE)
    except Exception as e:
        log.warning(f"⚠️ Failed to persist active_trades: {e}")

def _load_active_trades():
    try:
        with open(ACTIVE_TRADES_FILE) as f:
            data = json.load(f)
        active_trades.update(data)
        if data:
            log.info(f"📂 Restored {len(data)} active trade(s) from disk: {list(data.keys())}")
        else:
            log.info("📂 active_trades file empty — starting fresh")
    except FileNotFoundError:
        log.info(f"📂 No active_trades file at {ACTIVE_TRADES_FILE} — starting fresh")
    except Exception as e:
        log.warning(f"⚠️ Failed to load active_trades ({e}) — starting fresh")

# ═══════════════════════════════════════════════════════════
#  AUTO PROFIT-LOCK — close all positions when net ROE ≥ threshold
# ═══════════════════════════════════════════════════════════
# When (sum of unrealized P&L across all active positions) / (sum of
# deployed margins) ≥ PROFIT_LOCK_PCT, the monitor thread:
#   1. closes every position in active_trades via market order
#   2. clears active_trades
#   3. activates a cooldown window that rejects every webhook except fresh
#      'entry' alerts, for COOLDOWN_AFTER_LOCK_SEC seconds
#
# Math: net% = sum((mark - entry) * qty * dir) / sum(margin) where
# margin per position is stored on set_active_trade (entry_price * qty / leverage).
# Polls CoinDCX public ticker endpoint (no auth) every POLL_INTERVAL_SEC.
PROFIT_LOCK_ENABLED        = os.environ.get("PROFIT_LOCK_ENABLED", "true").lower() == "true"
PROFIT_LOCK_PCT            = float(os.environ.get("PROFIT_LOCK_PCT", "13.0"))
POLL_INTERVAL_SEC          = int(os.environ.get("PROFIT_LOCK_POLL_SEC", "10"))
COOLDOWN_AFTER_LOCK_SEC    = int(os.environ.get("PROFIT_LOCK_COOLDOWN_SEC", "300"))
TICKER_CACHE_TTL_SEC       = 5  # avoid hammering ticker endpoint

# Shared state (thread-safe via simple GIL semantics — all reads/writes atomic)
_profit_lock_until = 0.0   # epoch timestamp; webhooks restricted until this
_ticker_cache = {}          # {symbol: (price, fetched_at)}

# ═══════════════════════════════════════════════════════════
#  AUTO LOSS-LOCK — close all positions when net ROE ≤ -threshold
# ═══════════════════════════════════════════════════════════
# Mirror of the profit-lock, on the loss side. When net ROE across all
# active positions reaches -LOSS_LOCK_PCT (e.g. -6%), the monitor thread:
#   1. closes every position in active_trades via market order
#   2. clears active_trades
#   3. activates a cooldown window that rejects every webhook except fresh
#      'entry' alerts, for LOSS_LOCK_COOLDOWN_SEC seconds
#
# Independent of the profit-lock cooldown and the daily-cap counter:
#   • A loss-lock has its OWN cooldown variable (_loss_lock_until). Either
#     cooldown active rejects webhooks, but they expire on their own clocks.
#   • Loss-lock triggers do NOT contribute to the daily cap counter
#     (daily cap is for cumulative locked PROFIT only — adding negative
#     numbers would falsely extend the daily profit budget).
#
# Reuses POLL_INTERVAL_SEC from profit-lock — same monitor cadence is fine.
# Reuses compute_net_roe() — same math, opposite sign comparison.
LOSS_LOCK_ENABLED          = os.environ.get("LOSS_LOCK_ENABLED", "false").lower() == "true"
LOSS_LOCK_PCT              = float(os.environ.get("LOSS_LOCK_PCT", "6.0"))
LOSS_LOCK_COOLDOWN_SEC     = int(os.environ.get("LOSS_LOCK_COOLDOWN_SEC", "300"))

# Shared state — separate from profit-lock so each can fire independently
_loss_lock_until = 0.0   # epoch timestamp; webhooks restricted until this

# ═══════════════════════════════════════════════════════════
#  DAILY PROFIT CAP — hard stop after N% cumulative locked
# ═══════════════════════════════════════════════════════════
# Tracks cumulative profit-lock %s captured across the day. When the sum
# reaches DAILY_CAP_PCT (default 26%), the server enters a hard-pause state:
# every webhook (entry, book, reverse, kill) is rejected until either:
#   (a) midnight IST passes — counter auto-resets, pause lifts
#   (b) operator hits POST /daily-cap/reset?secret=... to manually unpause
#
# Each profit-lock event contributes its triggering net% to the running sum.
# Example: lock #1 fires at 13.5%, lock #2 fires at 14.2% → cumulative 27.7%
# → daily cap exceeded → pause until midnight IST.
DAILY_CAP_ENABLED          = os.environ.get("DAILY_CAP_ENABLED", "true").lower() == "true"
DAILY_CAP_PCT              = float(os.environ.get("DAILY_CAP_PCT", "26.0"))

# Shared state — reset at midnight IST
_daily_locked_pct_sum      = 0.0   # cumulative net% from all locks today
_daily_lock_count          = 0     # number of locks fired today
_daily_paused              = False # True once cap is hit (until midnight or manual reset)
_daily_counter_date        = None  # tracks which IST date the counter belongs to

# IST timezone constant for date comparisons
IST_TZ = timezone(timedelta(hours=5, minutes=30))

# ═══════════════════════════════════════════════════════════
#  STREAK PAUSE — circuit breaker on consecutive profit locks
# ═══════════════════════════════════════════════════════════
# When N profit locks fire in a row without an intervening loss lock,
# pause new entries/reverses for STREAK_PAUSE_SEC seconds. Default: 3
# profit locks → 1-hour pause. Books and closes still flow (consistent
# with baseline cooldown pattern) so any straggler signals on still-open
# positions can resolve cleanly.
#
# Counter resets to 0 on:
#   (a) any loss lock fires
#   (b) the streak pause expires (so the next streak starts fresh)
#   (c) manual /streak-pause/reset
#
# State persists across Railway restarts in STREAK_FILE — without this,
# a redeploy in the middle of a streak silently resets progress.
STREAK_PAUSE_ENABLED  = os.environ.get("STREAK_PAUSE_ENABLED", "true").lower() == "true"
STREAK_PAUSE_COUNT    = int(os.environ.get("STREAK_PAUSE_COUNT", "3"))
STREAK_PAUSE_SEC      = int(os.environ.get("STREAK_PAUSE_SEC", "3600"))  # 1 hour
STREAK_FILE           = os.environ.get("STREAK_FILE", "/app/data/streak_state.json")

# Shared state
_streak_profit_lock_count = 0      # consecutive profit locks since last reset
_streak_pause_until       = 0.0    # epoch; entries/reverses rejected until this
_streak_last_lock_at      = None   # ISO timestamp of last profit lock
_streak_history           = []     # list of {ts, count, paused, reason} (last 50)


def load_streak_state():
    """Load streak state from disk. Falls back to in-memory defaults if file
    is missing/corrupt. Persists across redeploys when a volume is mounted
    at STREAK_FILE's parent directory."""
    global _streak_profit_lock_count, _streak_pause_until
    global _streak_last_lock_at, _streak_history
    try:
        with open(STREAK_FILE) as f:
            state = json.load(f)
        _streak_profit_lock_count = int(state.get("count", 0))
        _streak_pause_until       = float(state.get("pause_until", 0.0))
        _streak_last_lock_at      = state.get("last_lock_at")
        _streak_history           = state.get("history", [])
        log.info(f"📊 Streak loaded: count={_streak_profit_lock_count}, "
                 f"paused={_streak_pause_until > time.time()}, "
                 f"history_len={len(_streak_history)}")
    except FileNotFoundError:
        log.info(f"📊 No streak file at {STREAK_FILE} — streak counter starts at 0")
    except (json.JSONDecodeError, ValueError, KeyError) as e:
        log.warning(f"⚠️ Streak file corrupt ({e}) — starting fresh")


def save_streak_state():
    """Persist current streak state to disk."""
    try:
        os.makedirs(os.path.dirname(STREAK_FILE), exist_ok=True)
        with open(STREAK_FILE, "w") as f:
            json.dump({
                "count": _streak_profit_lock_count,
                "pause_until": _streak_pause_until,
                "last_lock_at": _streak_last_lock_at,
                "history": _streak_history[-50:],
            }, f, indent=2)
    except Exception as e:
        log.error(f"❌ Failed to save streak state: {e}")


def in_streak_pause():
    """Return True if streak pause is currently active. Lazy-resets the
    counter when the pause expires so the next streak starts from 0."""
    global _streak_profit_lock_count, _streak_pause_until
    if _streak_pause_until <= 0:
        return False
    if time.time() < _streak_pause_until:
        return True
    # Pause has expired — clear it and reset counter for next streak
    if _streak_profit_lock_count > 0 or _streak_pause_until > 0:
        log.info(f"✅ Streak pause cleared — counter reset (was {_streak_profit_lock_count}), entries enabled")
        _streak_profit_lock_count = 0
        _streak_pause_until = 0.0
        _streak_history.append({
            "ts": datetime.now(timezone.utc).isoformat(),
            "event": "pause_expired",
            "count": 0,
        })
        save_streak_state()
    return False


def streak_pause_remaining_sec():
    if not in_streak_pause():
        return 0
    return max(0, int(_streak_pause_until - time.time()))


def _register_profit_lock(trigger_pct=None):
    """Called inside close_all_positions when a PROFIT lock fires. Increments
    the consecutive-lock counter. If the counter reaches STREAK_PAUSE_COUNT,
    activates the pause window."""
    global _streak_profit_lock_count, _streak_pause_until, _streak_last_lock_at
    _streak_profit_lock_count += 1
    _streak_last_lock_at = datetime.now(timezone.utc).isoformat()
    log.info(f"📈 Profit-lock streak: {_streak_profit_lock_count}/{STREAK_PAUSE_COUNT}")
    event = {
        "ts": _streak_last_lock_at,
        "event": "profit_lock",
        "count": _streak_profit_lock_count,
        "trigger_pct": trigger_pct,
    }
    if STREAK_PAUSE_ENABLED and _streak_profit_lock_count >= STREAK_PAUSE_COUNT:
        _streak_pause_until = time.time() + STREAK_PAUSE_SEC
        pause_end = datetime.fromtimestamp(_streak_pause_until).strftime("%H:%M:%S")
        mins = STREAK_PAUSE_SEC // 60
        log.warning(f"⏸️ STREAK PAUSE: {_streak_profit_lock_count} consecutive profit locks "
                    f"— pausing entries/reverses for {mins}m (until {pause_end})")
        event["paused"] = True
        event["pause_until"] = _streak_pause_until
    _streak_history.append(event)
    save_streak_state()


def _register_loss_lock():
    """Called inside close_all_positions when a LOSS lock fires. Resets
    the streak counter to 0 and clears any active pause."""
    global _streak_profit_lock_count, _streak_pause_until
    if _streak_profit_lock_count == 0 and _streak_pause_until <= 0:
        return  # nothing to reset
    log.info(f"🔄 Streak reset by loss lock — counter was {_streak_profit_lock_count}, "
             f"pause was {'active' if _streak_pause_until > time.time() else 'inactive'}")
    _streak_history.append({
        "ts": datetime.now(timezone.utc).isoformat(),
        "event": "loss_lock_reset",
        "previous_count": _streak_profit_lock_count,
    })
    _streak_profit_lock_count = 0
    _streak_pause_until = 0.0
    save_streak_state()


# ═══════════════════════════════════════════════════════════
#  BASELINE EQUITY TARGET — auto-rollover profit lock
# ═══════════════════════════════════════════════════════════
# Tracks cumulative realized P&L since a baseline was set. When current
# equity (baseline + realized + unrealized) crosses baseline × (1 + trigger%),
# closes all positions, banks the gain, and rolls baseline forward by
# rollover% (less than trigger% — the gap is "banked profit").
#
# Example with trigger=6%, rollover=5%:
#   baseline = 2000 → trigger at 2120 → new baseline = 2100 (banked 20)
#   baseline = 2100 → trigger at 2226 → new baseline = 2205 (banked 21)
#
# State persists across restarts in BASELINE_FILE (use Railway volume for
# durability; without volume, file resets on every redeploy and you re-set
# baseline manually via /baseline/set).
BASELINE_ENABLED        = os.environ.get("BASELINE_ENABLED", "false").lower() == "true"
BASELINE_TRIGGER_PCT    = float(os.environ.get("BASELINE_TRIGGER_PCT", "6.0"))
BASELINE_ROLLOVER_PCT   = float(os.environ.get("BASELINE_ROLLOVER_PCT", "5.0"))
BASELINE_COOLDOWN_SEC   = int(os.environ.get("BASELINE_COOLDOWN_SEC", "60"))
BASELINE_FILE           = os.environ.get("BASELINE_FILE", "/app/baseline_state.json")

# Shared state
_baseline_inr           = None   # current baseline (INR), None = not set
_baseline_realized_pnl  = 0.0    # realized P&L in INR since baseline was last set/rolled
_baseline_lock_count    = 0      # number of times baseline has triggered (since reset)
_baseline_last_lock_at  = None   # ISO timestamp of last trigger
_baseline_history       = []     # list of {timestamp, old_baseline, trigger_equity, new_baseline, realized}
_baseline_cooldown_until = 0.0   # epoch — webhooks rejected (except book/close) until this

FIXED_MARGIN_INR = float(os.environ.get("FIXED_MARGIN_INR", "0"))
# Hard ceiling on the number of distinct symbols held at once. A fresh entry
# on a NEW symbol is rejected once this many positions are already open.
# 0 = unlimited (no behaviour change). Read at boot — change via Railway env
# then restart, same as the other gate constants.
MAX_POSITIONS = int(os.environ.get("MAX_POSITIONS", "0"))

# ── Server-owned exits — PHASE 1: hard SL leg (poll-driven) ──────────────────
# When SERVER_EXITS_ENABLED=true the server owns the stop-loss: a background
# thread polls the public mark feed every EXIT_POLL_SEC and flattens any tracked
# position whose mark has crossed entry ± SL_PCT. This pairs with the ENTRY-ONLY
# Pine (which sends no SL/book/close). PHASE 1 IS SL ONLY — no partial books, no
# trailing yet (those grow onto the same worker in phase 2/3).
#
# DARK BY DEFAULT: SERVER_EXITS_ENABLED defaults false ⇒ the worker idles and
# changes nothing on deploy. Only flip it true on an account that is
# SIMULTANEOUSLY switched to the ENTRY-ONLY Pine — otherwise Pine's own SL and
# this one both fire (harmless duplicate closes, but pointless). SL_PCT is the
# price distance from entry (e.g. 3.0 → −3% long stop, ≈ −15% ROE at 5x).
# ═══════════════════════════════════════════════════════════
#  MAX HOLD TIMER — hard time-based exit per position
# ═══════════════════════════════════════════════════════════
# A position is only tradable for MAX_HOLD_SEC seconds. When that elapses the
# server market-closes whatever remains, at whatever price, booking the
# profit or loss as it stands. It is a HARD CAP on holding time, nothing else:
# it does not look at P&L, ladder state, rungs booked, or direction.
#
# NO RE-ENTRY LOCKOUT. The symbol is immediately eligible again — the very next
# Pine entry re-enters normally. This is deliberately UNLIKE the sl_wait path,
# which arms SL_LOCKOUT_SEC. The close is emitted with reason "timer_expired",
# never "sl_wait", precisely so no lockout is armed.
#
# THE CLOCK IS PER-POSITION, NOT PER-SYMBOL. It starts at entry_time, which
# set_active_trade() stamps on EVERY open — including the reopen half of a
# flip. So a flip resets the clock: the new leg is a new position and gets a
# full MAX_HOLD_SEC of its own. A symbol re-entered after a timer close
# likewise starts fresh.
#
# SURVIVES RESTARTS. entry_time lives in active_trades, which persists to
# /app/data. A position opened at 00:00 with a 12h timer still closes at 12:00
# even if the container restarted at 06:00 — on the first poll after boot the
# age is recomputed from the stored stamp, not from process uptime.
#
# INDEPENDENT OF THE LADDER. This worker does not require
# SERVER_EXITS_ENABLED. If the ladder is off, the timer is still the backstop
# that guarantees nothing is held indefinitely.
#
# Set MAX_HOLD_SEC=0 (default) to disable. Examples:
#     43200 = 12h      86400 = 24h      3600 = 1h      1800 = 30m
MAX_HOLD_ENABLED   = os.environ.get("MAX_HOLD_ENABLED", "true").lower() == "true"
MAX_HOLD_SEC       = float(os.environ.get("MAX_HOLD_SEC", "0"))       # 0 = disabled
MAX_HOLD_POLL_SEC  = float(os.environ.get("MAX_HOLD_POLL_SEC", "10"))

_max_hold_closes        = 0     # positions closed by the timer since boot
_max_hold_last_check_at = None
_max_hold_last_error    = None

SERVER_EXITS_ENABLED = os.environ.get("SERVER_EXITS_ENABLED", "false").lower() == "true"
SL_PCT               = float(os.environ.get("SL_PCT", "3.0"))        # price % from entry
EXIT_POLL_SEC        = float(os.environ.get("EXIT_POLL_SEC", "5"))   # 3–10s recommended
# Full-ladder knobs (used when SERVER_EXITS_ENABLED): arithmetic TP rungs off the
# real avg fill; book BOOK_PCT of the ORIGINAL size at each of the first MAX_BOOKS
# rungs; after that, pure trail — SL ratchets to one rung behind the highest rung
# crossed, never loosening. Fixed by design: 4% rungs, 3% stop, 33%×2 books.
TP_STEP_PCT          = float(os.environ.get("TP_STEP_PCT", "4.0"))   # rung spacing, price %
BOOK_PCT             = float(os.environ.get("BOOK_PCT", "33.0"))     # % of ORIGINAL per book
MAX_BOOKS            = int(os.environ.get("MAX_BOOKS", "2"))         # books before pure trail
# Per-cycle heartbeat: when true, every armed symbol logs mark/avg/profit%/k/books/sl
# each poll so the ladder's view is observable live instead of inferred. Default off.
LADDER_VERBOSE       = os.environ.get("LADDER_VERBOSE", "false").lower() == "true"
# Exit mode (used when SERVER_EXITS_ENABLED):
#   single (default) — ONE take-profit: when price has moved TP_PCT % in the trade's
#                      favour off the REAL avg fill (rt-feed mark), close the WHOLE
#                      position. No books, no rungs, no trailing. The stop stays at
#                      the initial SL_PCT level (SL_PCT=0 → no server stop at all).
#   ladder           — the original rung ladder (TP_STEP_PCT / BOOK_PCT / MAX_BOOKS,
#                      ratcheting trail).
# TP_PCT is a PRICE %, not ROE: 4% at 5x leverage ≈ +20% on margin.
EXIT_MODE            = os.environ.get("EXIT_MODE", "single").strip().lower()
TP_PCT               = float(os.environ.get("TP_PCT", "4.0"))
# ── Exchange-side TP/SL (single mode only) ──────────────────────────────────
# When true, as soon as a position is confirmed on CoinDCX the server places
# its TP (TP_PCT) and SL (SL_PCT) ON THE EXCHANGE via positions/create_tpsl
# (take_profit_market / stop_market trigger orders). CoinDCX then fires them
# the moment price touches — no EXIT_POLL_SEC sampling, no proxy round trip.
# While those orders are live the server's own poll-based TP/SL is skipped for
# that symbol (two closers racing could open a reverse position, because closes
# here are not reduce-only). If placement fails, the server's poll TP/SL stays
# in charge for that position as before. Default false ⇒ no change on deploy.
EXCHANGE_TPSL_ENABLED = os.environ.get("EXCHANGE_TPSL_ENABLED", "false").lower() == "true"
EXCHANGE_TPSL_MAX_TRIES = int(os.environ.get("EXCHANGE_TPSL_MAX_TRIES", "3"))


# ── SIGNAL REVERSAL (experiment, 2026-12-28) ────────────────────────────────
# REVERSE_SIGNALS=true → every incoming ENTRY / REVERSE signal is taken on the
# opposite side: Pine BUY opens a SHORT, Pine SELL opens a LONG. Default false ⇒
# no change on deploy. Pine is not involved and does not know.
# CLOSE and BOOK are NOT inverted: they act on whatever side is actually held.
# TP_PCT / SL_PCT are measured off the real position, so they need no change.
# Pine's own tp_price / sl_price belong to the opposite trade (they would sit on
# the wrong side), so they are not stored while reversal is on.
# Switch it only while flat: a leg opened before the switch is on Pine's side.
REVERSE_SIGNALS = os.environ.get("REVERSE_SIGNALS", "false").strip().lower() == "true"
_reversed_count = 0   # signals inverted since boot


# ── PHANTOM CLEAR (B-ME_USDT, 2026-12-28) ───────────────────────────────────
# CoinDCX accepted an entry (HTTP 200) but no position ever appeared. The tracker
# kept it, and with MAX_POSITIONS=1 it blocked every entry for 10 hours: the only
# automatic reconcile runs inside the profit-/loss-lock workers, both switched off.
# The exit worker now drops a tracked symbol once EVERY successful positions read
# for PHANTOM_CLEAR_SEC has shown it flat. Places NO orders. 0 = off.
try:
    PHANTOM_CLEAR_SEC = float(os.environ.get("PHANTOM_CLEAR_SEC", "60"))
except ValueError:
    PHANTOM_CLEAR_SEC = 60.0
_phantom_first_miss = {}   # {symbol: (entry_time of that trade, first time seen flat)}
_phantom_clears = 0


def _clear_if_phantom(sym, on_exchange):
    """Called once per exit poll, after _ladder_step, with a successful read."""
    global _phantom_clears
    with _trade_lock:
        trade = active_trades.get(sym)
        if on_exchange or not trade or PHANTOM_CLEAR_SEC <= 0:
            _phantom_first_miss.pop(sym, None)
            return
        now, et = time.time(), trade.get("entry_time")
        seen = _phantom_first_miss.get(sym)
        if seen is None or seen[0] != et:      # first miss, or a newer trade
            _phantom_first_miss[sym] = (et, now)
            return
        if now - seen[1] < PHANTOM_CLEAR_SEC:
            return
        active_trades.pop(sym, None)
        _phantom_first_miss.pop(sym, None)
        _save_active_trades()
        _phantom_clears += 1
        log.warning(f"👻 PHANTOM cleared: {sym} {str(trade.get('side', '?')).upper()} — no position "
                    f"on CoinDCX for {now - seen[1]:.0f}s, slot freed (NO order placed)"
                    + ("" if trade.get("avg_entry") else " — the entry order never became a position"))
        log_trade_event(sym, trade.get("side", ""), "phantom", "CLEARED", "flat on CoinDCX")


# ── GOVERNOR (2026-12-30) — max entries per symbol per rolling window ────────
# Once a symbol has opened GOVERNOR_MAX_ENTRIES trades inside the last
# GOVERNOR_WINDOW_HOURS, further ENTRIES on that symbol are refused until the
# oldest one leaves the window. Each symbol has its own count; others trade on.
#   • Counts trades the server really opened (entry, flip, reverse), either side.
#     Skipped / rejected signals do not use a slot.
#   • CLOSE and BOOK are never blocked. A flip while full still closes the old
#     trade (the signal turned against it) and then stays flat.
# Persists to GOVERNOR_FILE, so a redeploy does not hand out fresh slots.
# GOVERNOR_ENABLED=false or GOVERNOR_MAX_ENTRIES=0 turns it off.
def _gov_env(name, default, cast):
    try:
        v = cast(os.environ.get(name, "").strip() or default)
        return v if v >= 0 else default
    except ValueError:
        logging.getLogger("bot").error(f"❌ {name} is not a number — using {default}")
        return default

GOVERNOR_ENABLED      = os.environ.get("GOVERNOR_ENABLED", "true").strip().lower() != "false"
GOVERNOR_MAX_ENTRIES  = _gov_env("GOVERNOR_MAX_ENTRIES", 3, int)
GOVERNOR_WINDOW_HOURS = _gov_env("GOVERNOR_WINDOW_HOURS", 24.0, float)
GOVERNOR_FILE         = os.environ.get("GOVERNOR_FILE", "/app/data/governor_state.json")
_gov_entries = {}   # {symbol: [unix time of each entry inside the window]}
_gov_blocked = 0    # entries refused since boot


def _gov_on():
    return GOVERNOR_ENABLED and GOVERNOR_MAX_ENTRIES > 0 and GOVERNOR_WINDOW_HOURS > 0


def _gov_recent(symbol):
    cutoff = time.time() - GOVERNOR_WINDOW_HOURS * 3600.0
    return [t for t in _gov_entries.get(symbol, []) if t > cutoff]


def _gov_save():
    try:
        os.makedirs(os.path.dirname(GOVERNOR_FILE), exist_ok=True)
        tmp = f"{GOVERNOR_FILE}.tmp"
        with open(tmp, "w") as f:
            json.dump(_gov_entries, f)
        os.replace(tmp, GOVERNOR_FILE)
    except Exception as e:
        log.warning(f"⚠️ Failed to persist governor state: {e}")


def load_governor_state():
    try:
        with open(GOVERNOR_FILE) as f:
            data = json.load(f)
        for sym, times in data.items():
            _gov_entries[sym] = [float(t) for t in times]
    except FileNotFoundError:
        pass
    except Exception as e:
        log.warning(f"⚠️ Governor file unreadable ({e}) — counts start at 0")


def _gov_next_slot_sec(symbol):
    """Seconds until this symbol may enter again (0 = now)."""
    recent = _gov_recent(symbol)
    if not _gov_on() or len(recent) < GOVERNOR_MAX_ENTRIES:
        return 0
    return max(1, int(sorted(recent)[-GOVERNOR_MAX_ENTRIES] + GOVERNOR_WINDOW_HOURS * 3600.0 - time.time()))


def governor_record(symbol):
    """Count one opened trade. Counted even while off, so switching it on is accurate."""
    _gov_entries[symbol] = _gov_recent(symbol) + [time.time()]
    for sym in [k for k in _gov_entries if not _gov_recent(k)]:
        _gov_entries.pop(sym, None)
    _gov_save()


def governor_block(symbol, action, alert_type):
    """Reason string if this symbol is out of entries, else None."""
    global _gov_blocked
    wait = _gov_next_slot_sec(symbol)
    if not wait:
        return None
    _gov_blocked += 1
    why = (f"governor: {symbol} already entered {len(_gov_recent(symbol))}x in "
           f"{GOVERNOR_WINDOW_HOURS:g}h (max {GOVERNOR_MAX_ENTRIES})")
    log.info(f"🚦 GOVERNOR: rejecting {alert_type} {action.upper()} — {why}, "
             f"next slot in {wait // 3600}h {wait % 3600 // 60}m")
    log_trade_event(symbol, action, alert_type, "GOVERNOR", why)
    return why


def _fmt_px(x):
    return "off" if x is None else f"{float(x):.8f}"

_server_exit_last_check_at = None
_server_exit_last_error    = None
_server_exit_closes        = 0      # count of positions the SL leg has flattened

def usdt_inr_rate():
    """Single source of truth for the USDT→INR rate. Reads env each call so it
    can be tuned live without a redeploy; ALL P&L and sizing paths go through
    this one function so they can never drift onto different rates."""
    try:
        return float(os.environ.get("USDT_INR_RATE", "98"))
    except (TypeError, ValueError):
        return 98.0

WALLET_USAGE_PCT = float(os.environ.get("WALLET_USAGE_PCT", "100")) / 100

# ─── SL LOCKOUT ──────────────────────────────────────────────
# When Pine emits an sl_wait close on a symbol, mark it as locked.
# Any subsequent entry/reverse webhook for that symbol is rejected
# until the lockout expires. Pine signals continue arriving and are
# logged but no orders are placed on CoinDCX. After SL_LOCKOUT_SEC
# elapses, the symbol is freed and the next Pine signal is accepted
# normally. State is in-memory only — Railway restart wipes it (the
# worst case is one extra trade we'd otherwise have skipped).
SL_LOCKOUT_ENABLED   = os.environ.get("SL_LOCKOUT_ENABLED", "true").lower() == "true"
SL_LOCKOUT_SEC       = int(os.environ.get("SL_LOCKOUT_SEC", "600"))    # 10 min
SL_LOCKOUT_CHECK_SEC = int(os.environ.get("SL_LOCKOUT_CHECK_SEC", "30"))
_sl_lockout = {}  # {symbol: unlock_epoch_time}

def mark_sl_lockout(symbol, reason=""):
    """Called from the sl_wait close branch — locks the symbol for
    SL_LOCKOUT_SEC seconds. Subsequent calls reset the timer."""
    if not SL_LOCKOUT_ENABLED:
        return
    until = time.time() + SL_LOCKOUT_SEC
    _sl_lockout[symbol] = until
    mins = SL_LOCKOUT_SEC // 60
    log.info(f"🚫 SL LOCKOUT armed: {symbol} blocked for {mins}m ({reason})")

def in_sl_lockout(symbol):
    """Returns (locked: bool, remaining_sec: int). Lazy-deletes expired entries."""
    if not SL_LOCKOUT_ENABLED:
        return False, 0
    until = _sl_lockout.get(symbol, 0)
    if until == 0:
        return False, 0
    remaining = int(until - time.time())
    if remaining <= 0:
        _sl_lockout.pop(symbol, None)
        return False, 0
    return True, remaining

def sl_lockout_worker():
    """Background thread: every SL_LOCKOUT_CHECK_SEC, prunes expired
    locks and emits a heartbeat log of what's currently locked."""
    log.info(f"🚫 SL lockout monitor started — enabled={SL_LOCKOUT_ENABLED}, "
             f"duration={SL_LOCKOUT_SEC}s, check_every={SL_LOCKOUT_CHECK_SEC}s")
    while True:
        try:
            time.sleep(SL_LOCKOUT_CHECK_SEC)
            if not SL_LOCKOUT_ENABLED:
                continue
            now = time.time()
            expired = [s for s, until in list(_sl_lockout.items()) if until <= now]
            for s in expired:
                _sl_lockout.pop(s, None)
                log.info(f"✅ SL LOCKOUT cleared: {s} — symbol free to re-enter")
            if _sl_lockout:
                pretty = ", ".join(
                    f"{s}({int(u-now)}s left)" for s, u in _sl_lockout.items()
                )
                log.info(f"🚫 SL lockout active: {pretty}")
        except Exception as e:
            log.error(f"sl_lockout_worker error: {e}", exc_info=True)


# ═══════════════════════════════════════════════════════════
#  TARGET CURRENT VALUE — wallet-based hard stop
#
#  Polls CoinDCX wallet endpoint every TARGET_POLL_SEC. Computes the
#  real wallet balance (Available + Locked margin) — NO unrealized P&L.
#  This means the trigger fires when actually-banked money crosses target,
#  not when paper P&L crosses target. More conservative and more predictable
#  than including unrealized (which lags due to mark price API drift).
#
#  When wallet_balance >= TARGET_CURRENT_VALUE, a flag flips and entry/reverse
#  webhooks are rejected. Books and closes still pass through so existing
#  positions can resolve. To resume trading, set a new (higher) target via
#  /target/set?value=N&secret=... — this clears the hit flag.
#
#  State persists across Railway restarts in TARGET_FILE on the volume.
# ═══════════════════════════════════════════════════════════
TARGET_ENABLED        = os.environ.get("TARGET_ENABLED", "true").lower() == "true"
TARGET_CURRENT_VALUE  = float(os.environ.get("TARGET_CURRENT_VALUE", "0"))  # 0 = disabled
TARGET_POLL_SEC       = int(os.environ.get("TARGET_POLL_SEC", "5"))
TARGET_FILE           = os.environ.get("TARGET_FILE", "/app/data/target_state.json")

_target_value         = TARGET_CURRENT_VALUE  # mutable; can be updated via endpoint
_target_hit           = False                 # True once current_value >= target
_target_hit_at        = None                  # ISO timestamp when first hit
_target_last_value    = None                  # last computed current_value (for /status)
_target_last_check_at = None                  # ISO timestamp of last successful poll
_target_last_error    = None                  # last poll error if any


def fetch_real_wallet_inr():
    """Fetch CoinDCX futures wallet INR balance (Available + Locked).
    Returns float or None on failure. This matches CoinDCX UI's
    'Available + Locked margin' exactly."""
    try:
        resp = _signed_get("/exchange/v1/derivatives/futures/wallets")
        if resp.status_code != 200:
            return None
        wallets = resp.json()
        for w in wallets:
            if w.get("currency_short_name") == "INR":
                bal = float(w.get("balance", 0) or 0)
                locked = float(w.get("locked_balance", 0) or 0)
                return bal + locked
        return None
    except Exception as e:
        log.warning(f"target: wallet fetch failed: {e}")
        return None


# ─── MARGIN GATE — skip entries we can't fund ────────────────
# When the wallet is fully committed across open positions, every new
# entry signal otherwise fires 2 blocking POSTs only to get CoinDCX
# "Insufficient funds". Under TradingView bursts that serial pile of
# doomed calls is what blocks the single gunicorn worker past its
# timeout and drives the worker-kill / respawn churn. This gate asks
# CoinDCX for the FREE INR balance (the 'balance' field only, excluding
# locked margin already deployed) and skips the entry locally when
# there isn't enough to fund it. Fails OPEN: a wallet-fetch hiccup
# never blocks trading — the order just falls through as before.
MARGIN_GATE_ENABLED    = os.environ.get("MARGIN_GATE_ENABLED", "true").lower() == "true"
MARGIN_GATE_BUFFER_INR = float(os.environ.get("MARGIN_GATE_BUFFER_INR", "20"))
MARGIN_GATE_CACHE_TTL  = float(os.environ.get("MARGIN_GATE_CACHE_TTL", "5"))
_avail_inr_cache = {"value": None, "ts": 0.0}

def fetch_available_inr(force=False):
    """Free (available) INR futures margin = wallet 'balance' field only,
    excluding locked_balance already in positions. Short TTL cache so a
    burst of entry webhooks doesn't fire a signed GET each. Returns float
    or None on failure (caller treats None as fail-open)."""
    now = time.time()
    if (not force and _avail_inr_cache["value"] is not None
            and (now - _avail_inr_cache["ts"]) < MARGIN_GATE_CACHE_TTL):
        return _avail_inr_cache["value"]
    try:
        resp = _signed_get("/exchange/v1/derivatives/futures/wallets")
        if resp.status_code != 200:
            return None
        for w in resp.json():
            if w.get("currency_short_name") == "INR":
                avail = float(w.get("balance", 0) or 0)
                _avail_inr_cache["value"] = avail
                _avail_inr_cache["ts"]    = now
                return avail
        return None
    except Exception as e:
        log.warning(f"margin-gate: wallet fetch failed: {e}")
        return None


def fetch_real_positions_unrealized_inr():
    """Sum unrealized P&L across ALL active CoinDCX positions in INR.
    Orphan-proof: asks CoinDCX directly, not active_trades. Returns float
    or None on failure."""
    try:
        resp = _sign_post(
            "/exchange/v1/derivatives/futures/positions",
            {"page": "1", "size": "100", "margin_currency_short_name": ["INR"]},
        )
        if resp.status_code != 200:
            return None
        positions = resp.json()
        total_inr = 0.0
        for p in positions:
            qty = float(p.get("active_pos", 0) or 0)
            if qty == 0:
                continue
            avg = float(p.get("avg_price", 0) or 0)
            mark = float(p.get("mark_price", 0) or 0)
            rate = float(p.get("settlement_currency_avg_price", 0) or 0)
            if avg <= 0 or mark <= 0 or rate <= 0:
                continue
            direction = 1 if qty > 0 else -1
            unrealized_usdt = direction * (mark - avg) * abs(qty)
            total_inr += unrealized_usdt * rate
        return total_inr
    except Exception as e:
        log.warning(f"target: positions fetch failed: {e}")
        return None


def fetch_real_positions_map():
    """Return a {symbol: {qty_abs, side, leverage, margin_ccy, active_pos}} dict
    of every non-zero INR-margin futures position currently open on CoinDCX.

    Orphan-proof: this is the source-of-truth for what's actually open on the
    exchange, independent of active_trades. Used by close_all_positions to
    close the REAL position size (not the bot's tracked qty, which can drift
    due to float arithmetic on books or pre-existing positions from before
    the bot started / after a crash).

      side       — direction the position IS on ('buy' for long, 'sell' for short).
                   To CLOSE, send the opposite side.
      qty_abs    — positive number to use as total_quantity on the close order.
      active_pos — signed CoinDCX value (negative for shorts) for diagnostics.

    Returns None on any fetch / parse failure so callers can degrade to the
    tracked-qty fallback rather than silently doing nothing."""
    try:
        resp = _sign_post(
            "/exchange/v1/derivatives/futures/positions",
            {"page": "1", "size": "100", "margin_currency_short_name": ["INR"]},
        )
        if resp.status_code != 200:
            log.warning(f"fetch_real_positions_map: HTTP {resp.status_code}")
            return None
        positions = resp.json()
        result = {}
        for p in positions:
            try:
                qty = float(p.get("active_pos", 0) or 0)
            except (TypeError, ValueError):
                continue
            if qty == 0:
                continue
            symbol = p.get("pair", "")
            if not symbol:
                continue
            # leverage and margin_ccy may be absent on some position payloads;
            # we degrade to the bot's defaults rather than skip the position.
            try:
                lev = int(p.get("leverage", DEFAULT_LEVERAGE) or DEFAULT_LEVERAGE)
            except (TypeError, ValueError):
                lev = DEFAULT_LEVERAGE
            mcy_raw = p.get("margin_currency_short_name") or DEFAULT_MARGIN
            mcy = mcy_raw[0] if isinstance(mcy_raw, list) and mcy_raw else (
                mcy_raw if isinstance(mcy_raw, str) else DEFAULT_MARGIN
            )
            result[symbol] = {
                "qty_abs": abs(qty),
                "side": "buy" if qty > 0 else "sell",
                "leverage": lev,
                "margin_ccy": mcy,
                "active_pos": qty,
                "avg_price": float(p.get("avg_price", 0) or 0),
                "mark_price": float(p.get("mark_price", 0) or 0),
                "id": p.get("id"),   # position id — fixed per pair on CoinDCX
            }
        return result
    except Exception as e:
        log.warning(f"fetch_real_positions_map: {e}")
        return None


def real_open_qty(symbol):
    """Return the symbol's REAL open size on CoinDCX. 0.0 = confirmed flat.
    None = lookup failed (caller must fail OPEN and use the tracked qty).

    WHY THIS EXISTS — the reduce-only gap:
    CoinDCX order placement in this file has no reduce-only flag. Every close
    path (webhook close, flip close, ladder book, ladder flatten, lock close)
    is a plain OPPOSITE-SIDE MARKET ORDER sized from TRACKED state. If the
    tracker says we hold more than the exchange actually holds, the excess does
    not "close nothing" — it OPENS A FRESH POSITION THE OTHER WAY.

    The ladder is already protected: _ladder_step returns early unless the
    positions snapshot confirms a live `pos`. The reconciler prunes phantoms on
    a timer. But the webhook close and flip-close branches consulted neither,
    and both fire on external timing (a Pine gate block, an operator kill)
    rather than on a poll that just saw the position — which is exactly when
    the tracker is most likely to be stale.

    Fail-open is deliberate: a failed lookup returns None and the caller falls
    back to the tracked qty, i.e. the pre-existing behaviour. This helper can
    only make closes MORE conservative, never less."""
    try:
        real = fetch_real_positions_map()
        if real is None:
            return None
        p = real.get(symbol)
        if not p:
            return 0.0
        return float(p.get("qty_abs", 0) or 0)
    except Exception as e:
        log.warning(f"real_open_qty({symbol}) failed: {e}")
        return None


def clamp_close_qty(symbol, tracked_qty, label="close"):
    """Clamp a close size to the exchange's real open size.

    Returns (qty_to_send, is_flat):
      • (0.0, True)  — exchange confirms FLAT. Send nothing; the caller must
                       clear the tracker and return. Sending here would open a
                       new position.
      • (qty, False) — send this. Equals tracked_qty unless the exchange holds
                       less, or unless the lookup failed (fail-open)."""
    rq = real_open_qty(symbol)
    if rq is None:
        log.warning(f"⚠️ {label} clamp: {symbol} position lookup failed — "
                    f"falling back to tracked qty {tracked_qty}")
        return tracked_qty, False
    if rq <= 0:
        log.warning(f"🛑 {label} clamp: {symbol} is ALREADY FLAT on the exchange "
                    f"(tracked {tracked_qty}) — suppressing order, would have "
                    f"opened a reverse position")
        return 0.0, True
    if rq < tracked_qty:
        log.warning(f"🛑 {label} clamp: {symbol} tracked {tracked_qty} > real {rq} "
                    f"— clamping to real size (excess would have opened a reverse)")
        return rq, False
    return tracked_qty, False


def wait_for_symbol_flat(symbol, timeout=4.0, poll_interval=0.25):
    """Poll fetch_real_positions_map() until `symbol` shows no open position
    on CoinDCX, or until `timeout` seconds have elapsed.

    Returns:
      True   — symbol is confirmed flat on the exchange (safe to reopen)
      False  — timeout reached, position still showing open (abort the reopen)
      None   — exchange fetch failed mid-poll (caller decides how to degrade)

    Why this exists
    ───────────────
    The reverse handler closes the existing position then opens the opposite
    direction. CoinDCX runs isolated margin: when a close+reopen happen within
    a short window, the reopen can lock fresh margin BEFORE the close's
    margin-release has propagated, leaving the surviving single position with
    margin attached from BOTH legs (single position size, double margin).

    Real incidents:
      • 2026-05-28 INJ — entry → reverse 0.34s later → ₹993 margin on a ₹499
                          position (size matched one position, margin doubled).
      • 2026-05-29 ZEC — same pattern, manifested as "Insufficient funds" on
                          the close because the entry hadn't settled yet.
      • 2026-05-29 HYPE — entry SELL @66.69 → reverse SELL @66.686 ~339ms
                          later → 3 market orders (SELL, BUY, SELL) inside
                          1.66s → ₹981 margin on a ~₹490 position.

    The old behavior was a blind `time.sleep(1)` between close and reopen.
    1s isn't enough during settlement races on CoinDCX isolated margin. This
    helper actively confirms the exchange has fully released the position
    before the caller fires the reopen, and tells the caller to abort if it
    can't be confirmed within the timeout — better to stay flat for one cycle
    than to stack margin.

    Poll cadence: every 250ms for up to 4s = ~16 polls worst-case. In the
    common case the symbol clears in the first 1–2 polls and we return early.
    """
    deadline = time.time() + timeout
    polls = 0
    while time.time() < deadline:
        positions = fetch_real_positions_map()
        polls += 1
        if positions is None:
            # API blip mid-poll. Don't decide blindly — surface to caller.
            log.warning(f"⚠️ wait_for_symbol_flat({symbol}): API fetch returned None on poll {polls}")
            return None
        if symbol not in positions:
            elapsed = timeout - max(0.0, deadline - time.time())
            log.info(f"✅ {symbol} confirmed flat after {polls} poll(s) ({elapsed:.2f}s)")
            return True
        time.sleep(poll_interval)
    log.warning(f"⚠️ {symbol} still open after {timeout}s ({polls} polls) — "
                f"exchange close did not settle in time")
    return False


def fetch_real_current_value():
    """Compute the same 'Current value' shown in CoinDCX UI.
    Returns (current_value, wallet_inr, unrealized_inr) or (None, None, None)
    on failure."""
    wallet = fetch_real_wallet_inr()
    if wallet is None:
        return None, None, None
    unrealized = fetch_real_positions_unrealized_inr()
    if unrealized is None:
        return None, wallet, None
    return wallet + unrealized, wallet, unrealized


def load_target_state():
    """Load TARGET state from disk. Survives Railway restarts when volume
    is mounted at TARGET_FILE's parent directory."""
    global _target_value, _target_hit, _target_hit_at
    try:
        with open(TARGET_FILE) as f:
            state = json.load(f)
        _target_value  = float(state.get("target_value", TARGET_CURRENT_VALUE))
        _target_hit    = bool(state.get("hit", False))
        _target_hit_at = state.get("hit_at")
        log.info(f"🎯 Target state loaded: target=₹{_target_value}, "
                 f"hit={_target_hit}, hit_at={_target_hit_at}")
    except FileNotFoundError:
        log.info(f"🎯 No target file at {TARGET_FILE} — using env default ₹{TARGET_CURRENT_VALUE}")
    except (json.JSONDecodeError, ValueError, KeyError) as e:
        log.warning(f"⚠️ Target file corrupt ({e}) — using env default ₹{TARGET_CURRENT_VALUE}")


def save_target_state():
    """Persist current TARGET state to disk."""
    try:
        os.makedirs(os.path.dirname(TARGET_FILE), exist_ok=True)
        with open(TARGET_FILE, "w") as f:
            json.dump({
                "target_value": _target_value,
                "hit": _target_hit,
                "hit_at": _target_hit_at,
            }, f, indent=2)
    except Exception as e:
        log.error(f"❌ Failed to save target state: {e}")


def target_worker():
    """Background thread: every TARGET_POLL_SEC, fetches real wallet balance
    (Available + Locked, INR) from CoinDCX and flips _target_hit if wallet
    reaches target. Self-gates on TARGET_ENABLED and _target_value > 0 so
    it can be paused via env var or by clearing the target.

    WALLET-ONLY MODE: this looks at realized money in your wallet, NOT
    floating unrealized P&L. Trigger fires when actually-banked profit
    crosses target. This avoids the mark-price API drift that affected
    the earlier wallet+unrealized implementation."""
    global _target_hit, _target_hit_at, _target_last_value, _target_last_check_at, _target_last_error
    log.info(f"🎯 Target monitor started — enabled={TARGET_ENABLED}, "
             f"target=₹{_target_value}, poll={TARGET_POLL_SEC}s, "
             f"mode=wallet-only, file={TARGET_FILE}")
    while True:
        try:
            time.sleep(TARGET_POLL_SEC)
            if not TARGET_ENABLED:
                continue
            if _target_value is None or _target_value <= 0:
                continue  # disabled until target set
            wallet = fetch_real_wallet_inr()
            _target_last_check_at = datetime.now(timezone.utc).isoformat()
            if wallet is None:
                _target_last_error = "wallet fetch failed"
                continue
            _target_last_value = wallet
            _target_last_error = None
            # State transition: not hit -> hit
            if not _target_hit and wallet >= _target_value:
                _target_hit = True
                _target_hit_at = datetime.now(timezone.utc).isoformat()
                save_target_state()
                log.info(f"🎯 TARGET HIT: wallet=₹{wallet:.2f} >= "
                         f"target=₹{_target_value:.2f} — "
                         f"new entries/reverses will be rejected")
        except Exception as e:
            _target_last_error = str(e)
            log.error(f"target_worker error: {e}", exc_info=True)


# ═══════════════════════════════════════════════════════════
#  DAILY P&L TARGET — RUPEE-DENOMINATED, IST-DAY SCOPED
# ═══════════════════════════════════════════════════════════
# Percentage stops (PROFIT_LOCK_PCT, DAILY_CAP_PCT, LOSS_LOCK_PCT) are all
# computed by compute_net_roe(), which derives P&L from entry price vs mark
# price. That number EXCLUDES trading fees and funding — they never appear in
# it — so a "+13% ROE" lock can bank materially less than 13%.
#
# This module measures the account itself instead. Fees and funding are debited
# from the wallet, so a wallet/equity DELTA is fee-inclusive by construction.
# Slippage shows up too, because the post-close read is of real banked money.
# That is the whole point: the number this tracks is the number you keep.
#
# BASIS (DAILY_PNL_BASIS):
#   "wallet" (default) — Available + Locked only. This is REALIZED P&L: the
#       wallet is blind to unrealized moves, because locked_balance is
#       committed collateral, not profit. Verified empirically — across 27
#       minutes of live drift the wallet held at ₹1,02,246.66 to the paisa
#       while unrealized moved ₹24.75. It changes only when a position
#       actually settles, and it is already net of fees and funding because
#       both are debited from `balance` before we ever read it. This is
#       transaction-P&L arithmetic with nothing modelled or estimated.
#   "equity" — Available + Locked + Unrealized, i.e. the "Current value"
#       figure in the CoinDCX UI. Trips on floating gains. Use only if you
#       want "I'm up ₹8k on screen, I'm done" semantics rather than banked
#       money. Note it also attributes cross-midnight P&L differently: an
#       unrealised leg carried across midnight is already inside the new
#       baseline, so wallet basis will book that gain to the CLOSING day
#       while equity basis books it to the day it was earned.
#
# CAVEAT ON WALLET BASIS + CLOSE_ON_HIT: the trip is MEASURED on realized
# P&L, but the forced close-all CREATES realized P&L out of whatever was
# floating. Trip at ₹8,050 with ₹1,131 unrealized open and you finish the day
# near ₹9,180. The target is a floor you cross, not a number you land on. The
# "banked after close-all" log line reports what actually landed.
#
# DAY BOUNDARY: IST midnight, same as DAILY_CAP. On the first poll of a new IST
# date the baseline is re-snapshotted to the current value and the trip flag
# clears. State persists to DAILY_PNL_FILE (put it on the Railway volume) so a
# mid-day restart resumes against the SAME baseline rather than silently
# re-anchoring and handing you a fresh day's allowance.
#
# ON TRIP: entries and reverses are rejected. Closes and books are NOT — see
# the TAO incident note on the daily-cap gate. If DAILY_PNL_CLOSE_ON_HIT is on
# (default), open positions are market-closed first, then the achieved figure
# is re-read and logged so you can see the fee+slippage gap between the trip
# value and the banked value.
#
# DEPOSITS AND WITHDRAWALS CORRUPT THIS MEASURE. Moving margin in or out looks
# exactly like P&L. Set DAILY_PNL_JUMP_GUARD_INR to have single-poll jumps
# flagged, and hit /daily-pnl/rebaseline after any transfer.
DAILY_PNL_ENABLED        = os.environ.get("DAILY_PNL_ENABLED", "false").lower() == "true"
DAILY_PNL_TARGET_INR     = float(os.environ.get("DAILY_PNL_TARGET_INR", "0"))    # 0 = off
DAILY_PNL_STOP_INR       = float(os.environ.get("DAILY_PNL_STOP_INR", "0"))      # negative, 0 = off
DAILY_PNL_BASIS          = os.environ.get("DAILY_PNL_BASIS", "wallet").lower()
DAILY_PNL_POLL_SEC       = float(os.environ.get("DAILY_PNL_POLL_SEC", "10"))
DAILY_PNL_CLOSE_ON_HIT   = os.environ.get("DAILY_PNL_CLOSE_ON_HIT", "true").lower() == "true"
DAILY_PNL_LOG_EVERY      = int(os.environ.get("DAILY_PNL_LOG_EVERY", "1"))       # 1 = every poll
DAILY_PNL_JUMP_GUARD_INR = float(os.environ.get("DAILY_PNL_JUMP_GUARD_INR", "0"))
DAILY_PNL_FILE           = os.environ.get("DAILY_PNL_FILE", "/app/data/daily_pnl_state.json")

_dpnl_date         = None    # IST date the baseline belongs to
_dpnl_baseline     = None    # account value (INR) at first observation of that date
_dpnl_hit          = False
_dpnl_hit_at       = None
_dpnl_hit_reason   = None
_dpnl_last_value   = None
_dpnl_last_pnl     = None
_dpnl_peak_pnl     = None
_dpnl_trough_pnl   = None
_dpnl_last_check_at = None
_dpnl_last_error   = None
_dpnl_poll_n       = 0


def _dpnl_read_value():
    """Read the account value on the configured basis.
    Returns (basis_value, wallet_inr, unrealized_inr); any may be None."""
    if DAILY_PNL_BASIS == "wallet":
        w = fetch_real_wallet_inr()
        return w, w, None
    cur, w, u = fetch_real_current_value()
    return cur, w, u


def save_daily_pnl_state():
    try:
        os.makedirs(os.path.dirname(DAILY_PNL_FILE), exist_ok=True)
        with open(DAILY_PNL_FILE, "w") as f:
            json.dump({
                "ist_date": str(_dpnl_date) if _dpnl_date else None,
                "baseline": _dpnl_baseline,
                "basis": DAILY_PNL_BASIS,
                "hit": _dpnl_hit,
                "hit_at": _dpnl_hit_at,
                "hit_reason": _dpnl_hit_reason,
                "peak_pnl": _dpnl_peak_pnl,
                "trough_pnl": _dpnl_trough_pnl,
            }, f, indent=2)
    except Exception as e:
        log.error(f"❌ Failed to save daily P&L state: {e}")


def load_daily_pnl_state():
    """Restore today's baseline after a restart. If the stored date is not
    today (IST), the baseline is deliberately NOT restored — the worker will
    snapshot a fresh one on its first poll."""
    global _dpnl_date, _dpnl_baseline, _dpnl_hit, _dpnl_hit_at, _dpnl_hit_reason
    global _dpnl_peak_pnl, _dpnl_trough_pnl
    try:
        with open(DAILY_PNL_FILE) as f:
            s = json.load(f)
    except FileNotFoundError:
        log.info(f"📆 No daily P&L file at {DAILY_PNL_FILE} — baseline snapshots on first poll")
        return
    except (json.JSONDecodeError, ValueError) as e:
        log.warning(f"⚠️ Daily P&L file corrupt ({e}) — starting fresh")
        return
    stored_date = s.get("ist_date")
    today = str(_current_ist_date())
    if stored_date != today:
        log.info(f"📆 Daily P&L state on disk is for {stored_date}, today is {today} (IST) "
                 f"— re-baselining on first poll")
        return
    stored_basis = s.get("basis")
    if stored_basis and stored_basis != DAILY_PNL_BASIS:
        log.warning(f"⚠️ Daily P&L basis changed ({stored_basis} → {DAILY_PNL_BASIS}) "
                    f"— discarding today's baseline, will re-snapshot")
        return
    _dpnl_date       = _current_ist_date()
    _dpnl_baseline   = float(s.get("baseline") or 0) or None
    _dpnl_hit        = bool(s.get("hit", False))
    _dpnl_hit_at     = s.get("hit_at")
    _dpnl_hit_reason = s.get("hit_reason")
    _dpnl_peak_pnl   = s.get("peak_pnl")
    _dpnl_trough_pnl = s.get("trough_pnl")
    log.info(f"📆 Daily P&L restored for {today}: baseline ₹{_dpnl_baseline}, "
             f"hit={_dpnl_hit}, basis={DAILY_PNL_BASIS}")


def _dpnl_rollover_if_needed(value):
    """Snapshot a new baseline when the IST date changes (or on first ever
    poll). Returns True if a rollover happened."""
    global _dpnl_date, _dpnl_baseline, _dpnl_hit, _dpnl_hit_at, _dpnl_hit_reason
    global _dpnl_peak_pnl, _dpnl_trough_pnl
    today = _current_ist_date()
    if _dpnl_date == today and _dpnl_baseline is not None:
        return False
    prev_date, prev_base = _dpnl_date, _dpnl_baseline
    _dpnl_date       = today
    _dpnl_baseline   = value
    _dpnl_hit        = False
    _dpnl_hit_at     = None
    _dpnl_hit_reason = None
    _dpnl_peak_pnl   = 0.0
    _dpnl_trough_pnl = 0.0
    if prev_date is None or prev_base is None:
        log.info(f"📆 DAILY P&L baseline set for {today} (IST): ₹{value:.2f} "
                 f"[basis={DAILY_PNL_BASIS}]")
    else:
        log.info(f"🌅 DAILY P&L rollover {prev_date} → {today} (IST) — "
                 f"previous day finished at ₹{value - prev_base:+.2f}; "
                 f"new baseline ₹{value:.2f}")
    save_daily_pnl_state()
    return True


def daily_pnl_blocking():
    """True when today's rupee target/stop has tripped and new risk is barred."""
    return DAILY_PNL_ENABLED and _dpnl_hit


def daily_pnl_worker():
    """Poll the real account value every DAILY_PNL_POLL_SEC, track P&L against
    the IST-midnight baseline, and trip once the rupee target or stop is met."""
    global _dpnl_last_value, _dpnl_last_pnl, _dpnl_last_check_at, _dpnl_last_error
    global _dpnl_hit, _dpnl_hit_at, _dpnl_hit_reason
    global _dpnl_peak_pnl, _dpnl_trough_pnl, _dpnl_poll_n
    log.info(f"💰 Daily P&L monitor started — enabled={DAILY_PNL_ENABLED}, "
             f"target=₹{DAILY_PNL_TARGET_INR}, stop=₹{DAILY_PNL_STOP_INR}, "
             f"basis={DAILY_PNL_BASIS}, poll={DAILY_PNL_POLL_SEC}s, "
             f"close_on_hit={DAILY_PNL_CLOSE_ON_HIT}, file={DAILY_PNL_FILE}")
    while True:
        try:
            time.sleep(DAILY_PNL_POLL_SEC)
            if not DAILY_PNL_ENABLED:
                continue

            value, wallet, unreal = _dpnl_read_value()
            _dpnl_last_check_at = datetime.now(timezone.utc).isoformat()
            if value is None:
                _dpnl_last_error = "account value fetch failed"
                continue
            _dpnl_last_error = None

            # Transfer guard — a deposit/withdrawal is indistinguishable from
            # P&L in a value delta. Flag it loudly; the operator decides.
            if (DAILY_PNL_JUMP_GUARD_INR > 0 and _dpnl_last_value is not None
                    and abs(value - _dpnl_last_value) >= DAILY_PNL_JUMP_GUARD_INR):
                log.warning(f"⚠️ DAILY P&L: value moved ₹{value - _dpnl_last_value:+.2f} in a "
                            f"single {DAILY_PNL_POLL_SEC}s poll (guard ₹{DAILY_PNL_JUMP_GUARD_INR}). "
                            f"If that was a deposit or withdrawal, today's P&L is now wrong — "
                            f"hit /daily-pnl/rebaseline")

            _dpnl_rollover_if_needed(value)
            _dpnl_last_value = value

            pnl = value - _dpnl_baseline
            _dpnl_last_pnl = pnl
            if _dpnl_peak_pnl is None or pnl > _dpnl_peak_pnl:
                _dpnl_peak_pnl = pnl
            if _dpnl_trough_pnl is None or pnl < _dpnl_trough_pnl:
                _dpnl_trough_pnl = pnl

            _dpnl_poll_n += 1
            if DAILY_PNL_LOG_EVERY > 0 and (_dpnl_poll_n % DAILY_PNL_LOG_EVERY == 0):
                tgt = f"₹{DAILY_PNL_TARGET_INR:.0f}" if DAILY_PNL_TARGET_INR > 0 else "off"
                stp = f"₹{DAILY_PNL_STOP_INR:.0f}" if DAILY_PNL_STOP_INR < 0 else "off"
                log.info(f"💰 DAY P&L {_dpnl_date}: ₹{pnl:+.2f} "
                         f"(value ₹{value:.2f} − base ₹{_dpnl_baseline:.2f}) | "
                         f"target {tgt} / stop {stp} | "
                         f"peak ₹{_dpnl_peak_pnl:+.2f} trough ₹{_dpnl_trough_pnl:+.2f} | "
                         f"pos={len(active_trades)}" + (" | 🛑 TRIPPED" if _dpnl_hit else ""))

            if _dpnl_hit:
                continue

            hit_reason = None
            if DAILY_PNL_TARGET_INR > 0 and pnl >= DAILY_PNL_TARGET_INR:
                hit_reason = (f"profit target reached — ₹{pnl:+.2f} ≥ "
                              f"₹{DAILY_PNL_TARGET_INR:.2f}")
            elif DAILY_PNL_STOP_INR < 0 and pnl <= DAILY_PNL_STOP_INR:
                hit_reason = (f"loss stop reached — ₹{pnl:+.2f} ≤ "
                              f"₹{DAILY_PNL_STOP_INR:.2f}")

            if hit_reason:
                _dpnl_hit        = True
                _dpnl_hit_at     = datetime.now(timezone.utc).isoformat()
                _dpnl_hit_reason = hit_reason
                save_daily_pnl_state()
                log.warning(f"🛑 DAILY P&L TRIP ({_dpnl_date} IST) — {hit_reason} — "
                            f"entries/reverses blocked until IST midnight or /daily-pnl/reset")
                if DAILY_PNL_CLOSE_ON_HIT and active_trades:
                    close_all_positions(
                        trigger_reason=f"daily P&L — {hit_reason}",
                        trigger_pct=None, lock_type="profit")
                    # Re-read after the close so the gap between the TRIGGER
                    # value and the BANKED value is visible. That gap is your
                    # fees + slippage, in rupees, which is the entire reason
                    # this module exists.
                    time.sleep(2.0)
                    v2, _, _ = _dpnl_read_value()
                    if v2 is not None:
                        banked = v2 - _dpnl_baseline
                        log.info(f"💰 DAILY P&L banked after close-all: ₹{banked:+.2f} "
                                 f"(tripped at ₹{pnl:+.2f}; difference ₹{banked - pnl:+.2f} "
                                 f"= fees + slippage)")
        except Exception as e:
            _dpnl_last_error = str(e)
            log.error(f"daily_pnl_worker error: {e}", exc_info=True)



# ═══════════════════════════════════════════════════════════
#  DAILY AUTO-FLATTEN — close everything once a day at a fixed IST time
#
#  At DAILY_FLATTEN_TIME (HH:MM or HH:MM:SS, IST) every position is closed via
#  close_all_positions(lock_type="flatten"): tracked AND orphan positions, with
#  the same post-close sweep as the locks. After the flatten, ENTRY and REVERSE
#  webhooks are rejected for DAILY_FLATTEN_COOLDOWN_SEC so in-flight Pine alerts
#  can't reopen positions mid-close (same race as the 2026-05-29 lock incident).
#  CLOSE and BOOK always pass. Trading resumes normally after the cooldown.
#
#  Flatten does NOT touch the streak counter, the daily cap, the profit-lock or
#  loss-lock cooldowns — it is a scheduled housekeeping close, not a lock.
#
#  Fires at most once per IST date (persisted to DAILY_FLATTEN_FILE, so a
#  restart inside the window does not double-fire). If the process was down at
#  the scheduled time it still fires on boot, provided it is no more than
#  DAILY_FLATTEN_GRACE_SEC late; beyond that the day is marked "missed" and
#  nothing is closed (a surprise flatten hours late is worse than none).
#  Env vars are read at process start — Railway Redeploy after changing them.
# ═══════════════════════════════════════════════════════════
DAILY_FLATTEN_ENABLED      = os.environ.get("DAILY_FLATTEN_ENABLED", "true").lower() == "true"
DAILY_FLATTEN_TIME         = os.environ.get("DAILY_FLATTEN_TIME", "10:29").strip()
DAILY_FLATTEN_COOLDOWN_SEC = int(os.environ.get("DAILY_FLATTEN_COOLDOWN_SEC", "60"))
DAILY_FLATTEN_GRACE_SEC    = int(os.environ.get("DAILY_FLATTEN_GRACE_SEC", "300"))
DAILY_FLATTEN_POLL_SEC     = float(os.environ.get("DAILY_FLATTEN_POLL_SEC", "5"))
DAILY_FLATTEN_FILE         = os.environ.get("DAILY_FLATTEN_FILE", "/app/data/daily_flatten_state.json")

_flatten_until        = 0.0    # epoch; entry/reverse gated while now < this
_flatten_last_date    = None   # IST date string of the last fire/miss
_flatten_last_result  = None   # "fired" | "missed"
_flatten_last_at      = None   # UTC iso timestamp of last fire
_flatten_last_closed  = None   # symbols seen open at fire time
_flatten_last_error   = None
_flatten_count        = 0


def _parse_flatten_time(s):
    """'HH:MM' or 'HH:MM:SS' → (h, m, sec). Returns None if malformed."""
    try:
        parts = [int(p) for p in s.split(":")]
    except (ValueError, AttributeError):
        return None
    if len(parts) == 2:
        parts.append(0)
    if len(parts) != 3:
        return None
    h, m, sec = parts
    if not (0 <= h <= 23 and 0 <= m <= 59 and 0 <= sec <= 59):
        return None
    return h, m, sec


_FLATTEN_HMS = _parse_flatten_time(DAILY_FLATTEN_TIME)
if DAILY_FLATTEN_ENABLED and _FLATTEN_HMS is None:
    logging.getLogger("bot").error(
        f"❌ DAILY_FLATTEN_TIME='{DAILY_FLATTEN_TIME}' is not HH:MM[:SS] — daily flatten DISABLED")
    DAILY_FLATTEN_ENABLED = False


def _flatten_target_today(now_ist):
    h, m, sec = _FLATTEN_HMS
    return now_ist.replace(hour=h, minute=m, second=sec, microsecond=0)


def _flatten_next_fire_ist():
    if not DAILY_FLATTEN_ENABLED or _FLATTEN_HMS is None:
        return None
    now = datetime.now(IST_TZ)
    t = _flatten_target_today(now)
    if t <= now or _flatten_last_date == str(now.date()):
        t = t + timedelta(days=1)
    return t.isoformat()


def in_flatten_cooldown():
    return time.time() < _flatten_until


def flatten_cooldown_remaining_sec():
    return max(0, int(_flatten_until - time.time()))


def save_daily_flatten_state():
    try:
        os.makedirs(os.path.dirname(DAILY_FLATTEN_FILE), exist_ok=True)
        with open(DAILY_FLATTEN_FILE, "w") as f:
            json.dump({
                "last_date": _flatten_last_date,
                "last_result": _flatten_last_result,
                "last_at": _flatten_last_at,
                "last_closed": _flatten_last_closed,
            }, f, indent=2)
    except Exception as e:
        log.error(f"❌ Failed to save daily flatten state: {e}")


def load_daily_flatten_state():
    global _flatten_last_date, _flatten_last_result, _flatten_last_at, _flatten_last_closed
    try:
        with open(DAILY_FLATTEN_FILE) as f:
            s = json.load(f)
    except FileNotFoundError:
        return
    except (json.JSONDecodeError, ValueError) as e:
        log.warning(f"⚠️ Daily flatten file corrupt ({e}) — starting fresh")
        return
    _flatten_last_date   = s.get("last_date")
    _flatten_last_result = s.get("last_result")
    _flatten_last_at     = s.get("last_at")
    _flatten_last_closed = s.get("last_closed")


def run_daily_flatten(reason):
    """Flatten everything now. Used by the scheduler and /daily-flatten/force."""
    global _flatten_last_at, _flatten_last_closed, _flatten_count
    real = fetch_real_positions_map() or {}
    syms = sorted(set(active_trades.keys()) | set(real.keys()))
    log.warning(f"⏰ DAILY FLATTEN ({reason}) — {len(syms)} open: {syms}")
    close_all_positions(trigger_reason=reason, trigger_pct=None, lock_type="flatten")
    _flatten_last_at     = datetime.now(timezone.utc).isoformat()
    _flatten_last_closed = syms
    _flatten_count      += 1
    return syms


def daily_flatten_worker():
    global _flatten_last_date, _flatten_last_result, _flatten_last_error
    log.info(f"⏰ Daily flatten scheduler started — enabled={DAILY_FLATTEN_ENABLED}, "
             f"time={DAILY_FLATTEN_TIME} IST, cooldown={DAILY_FLATTEN_COOLDOWN_SEC}s, "
             f"grace={DAILY_FLATTEN_GRACE_SEC}s, next={_flatten_next_fire_ist()}")
    while True:
        try:
            time.sleep(DAILY_FLATTEN_POLL_SEC)
            if not DAILY_FLATTEN_ENABLED:
                continue
            now = datetime.now(IST_TZ)
            today = str(now.date())
            if _flatten_last_date == today:
                continue
            late = (now - _flatten_target_today(now)).total_seconds()
            if late < 0:
                continue
            if late > DAILY_FLATTEN_GRACE_SEC:
                _flatten_last_date, _flatten_last_result = today, "missed"
                save_daily_flatten_state()
                log.warning(f"⏰ DAILY FLATTEN missed for {today} — process was not running at "
                            f"{DAILY_FLATTEN_TIME} IST ({late:.0f}s late > grace "
                            f"{DAILY_FLATTEN_GRACE_SEC}s). Nothing closed; use /daily-flatten/force if needed")
                continue
            run_daily_flatten(f"daily flatten {DAILY_FLATTEN_TIME} IST"
                              + (f" ({late:.0f}s late)" if late > DAILY_FLATTEN_POLL_SEC * 2 else ""))
            # Mark done only after close_all_positions returns, so an exception
            # mid-close retries on the next poll (close-all is idempotent).
            _flatten_last_date, _flatten_last_result = today, "fired"
            save_daily_flatten_state()
            _flatten_last_error = None
        except Exception as e:
            _flatten_last_error = str(e)
            log.error(f"daily_flatten_worker error: {e}", exc_info=True)

# ─── Event Log ───
trade_log = []
MAX_LOG = 50

# ═══════════════════════════════════════════════════════════
#  PROFIT-LOCK MONITOR
# ═══════════════════════════════════════════════════════════
def fetch_mark_price(symbol):
    """Get current mark price for a futures symbol.

    Strategy (in order):
      1. CoinDCX public futures endpoint — real-time mark price (mp field).
         This matches exactly what CoinDCX's UI uses for ROE calculation.
         Cached for TICKER_CACHE_TTL_SEC to batch calls when many symbols
         are queried in the same polling cycle.
      2. Fall back to last_known_price recorded from the most recent webhook
         (Pine sends `close` on every alert — stale between bar closes but
         always available).
      3. Fall back to entry_price so compute_net_roe returns 0% for this
         symbol rather than crashing.
    """
    now = time.time()

    # Primary: cached real-time mark price
    cached = _ticker_cache.get(symbol)
    if cached and (now - cached[1]) < TICKER_CACHE_TTL_SEC:
        return cached[0]

    # Primary: live fetch from public futures endpoint
    try:
        resp = _req.get(
            "https://public.coindcx.com/market_data/v3/current_prices/futures/rt",
            timeout=5
        )
        if resp.status_code == 200:
            data = resp.json()
            # Response shape: {"ts":..., "prices": {"B-LIT_USDT": {"mp": ..., "ls": ..., ...}}}
            prices = data.get("prices") if isinstance(data, dict) else None
            if isinstance(prices, dict):
                # Populate cache for all symbols in one shot — saves repeated fetches
                # when compute_net_roe iterates across multiple active trades
                for sym, row in prices.items():
                    if not isinstance(row, dict):
                        continue
                    px_raw = row.get("mp") or row.get("ls") or row.get("last_price")
                    if px_raw is None:
                        continue
                    try:
                        _ticker_cache[sym] = (float(px_raw), now)
                    except (TypeError, ValueError):
                        continue
                # Return this symbol's fresh price if present
                if symbol in _ticker_cache:
                    return _ticker_cache[symbol][0]
    except Exception as e:
        log.debug(f"ticker fetch failed for {symbol}: {e}")

    # Fallback: webhook-recorded price on the trade itself
    trade = active_trades.get(symbol)
    if trade:
        lkp = trade.get("last_known_price")
        lkp_time = trade.get("last_known_price_time", 0)
        if lkp and (time.time() - lkp_time) < 600:
            return float(lkp)
        # Last resort: entry price (returns 0% pnl for this symbol)
        return float(trade.get("entry_price", 0) or 0) or None
    return None


def record_webhook_price(symbol, price):
    """Called from webhook handler: stores the current price on the active trade
    as a fallback for when the public endpoint is unavailable."""
    if symbol in active_trades and price:
        try:
            active_trades[symbol]["last_known_price"] = float(price)
            active_trades[symbol]["last_known_price_time"] = time.time()
        except (TypeError, ValueError):
            pass


def compute_net_roe():
    """Return (net_pnl_inr, total_margin_inr, net_pct) across all active trades.
    Returns (None, None, None) if any price is unavailable."""
    if not active_trades:
        return 0.0, 0.0, 0.0
    total_pnl = 0.0
    total_margin = 0.0
    for sym, trade in list(active_trades.items()):
        mark = fetch_mark_price(sym)
        if mark is None or mark <= 0:
            return None, None, None
        entry = float(trade.get("entry_price", 0) or 0)
        qty   = float(trade.get("qty", 0) or 0)
        side  = trade.get("side", "")
        lev   = int(trade.get("leverage", DEFAULT_LEVERAGE) or DEFAULT_LEVERAGE)
        if entry <= 0 or qty <= 0:
            continue
        direction = 1 if side == "buy" else -1
        pnl_usd = (mark - entry) * qty * direction
        rate = usdt_inr_rate()
        pnl_inr = pnl_usd * rate
        margin_inr = (entry * qty / lev) * rate
        total_pnl += pnl_inr
        total_margin += margin_inr
    if total_margin <= 0:
        return total_pnl, 0.0, 0.0
    return total_pnl, total_margin, (total_pnl / total_margin) * 100


# ═══════════════════════════════════════════════════════════
#  RECONCILE — prune phantom positions from active_trades
# ═══════════════════════════════════════════════════════════
# A "phantom" is a symbol the bot still tracks in active_trades but that
# CoinDCX reports as flat (closed on the exchange, e.g. a close/reverse
# webhook was suppressed by Pine's v3 guard, rejected by a gate, the order
# failed, or the position was closed manually). Phantoms poison
# compute_net_roe() — they're marked with live prices against a stale entry,
# dragging the computed net% away from reality. Left unpruned they can flip
# the sign of net ROE (real +1.8% reported as -2.9%), which can spuriously
# trip BOTH the profit-lock and the loss-lock (the latter would flatten real
# WINNING positions).
#
# This pass asks CoinDCX what's actually open (fetch_real_positions_map) and
# drops any tracked symbol the exchange doesn't list. It places NO orders —
# the phantom is already flat; we only delete the stale bookkeeping entry.
#
# SAFETY:
#   • Fetch failure (None) → NO-OP. We never prune on a transient API blip;
#     better to keep a stale phantom one more cycle than evict a live position.
#   • INR-margin assumption: fetch_real_positions_map queries INR-margin
#     positions only (matches this bot's DEFAULT_MARGIN=INR and all live Pine
#     alerts). If you ever run USDT-margin positions, widen that query first
#     or they'll be seen as phantoms and pruned.
#   • GRACE PERIOD (RECONCILE_GRACE_SEC, default 10s): we do NOT prune a
#     symbol whose entry_time is within the last N seconds. CoinDCX's
#     positions endpoint can lag a fresh market-order fill by 1–2 seconds
#     (occasionally more). Without this guard, a worker tick that fires
#     ~500ms after an entry sees the new position "missing" on CoinDCX and
#     wrongly evicts it from active_trades. Any subsequent close/reverse
#     webhook for that symbol then gets silently dropped with "not tracked",
#     leaving a phantom REAL position on the exchange and divergent state
#     between Pine and CoinDCX.
#
#     Real incident (2026-05-29 23:37-23:43 IST, 1000SHIB):
#         18:07:06.641  📝 Tracked: SELL 4512 @ 0.005432
#         18:07:07.090  🧹 RECONCILE pruned phantom (449ms after track)
#         18:13:17.743  ☠️ CLOSE (signal_flip)
#         18:13:17.743  ⚠️ Close for B-1000SHIB_USDT but not tracked
#                       — close DROPPED, SHORT 4512 remained on CoinDCX
#         18:13:32.165  📤 ENTRY buy 4501 (Pine reversed to long)
#                       — CoinDCX netted: SHORT 11 phantom residual.
#
#     10s grace covers worst-case observed CoinDCX position-API lag with
#     5x headroom; real phantoms (closed minutes ago) are unaffected and
#     still get pruned on the next worker cycle.
RECONCILE_ENABLED = os.environ.get("RECONCILE_ENABLED", "true").lower() == "true"
RECONCILE_GRACE_SEC = float(os.environ.get("RECONCILE_GRACE_SEC", "10"))

def reconcile_active_trades(context="reconcile"):
    """Prune phantom entries (tracked-but-flat-on-exchange) from active_trades.
    Returns list of pruned symbols, [] if nothing to do, or None if skipped
    (disabled or positions fetch failed). Places NO orders — pop() only.

    Recently-tracked positions (entry_time within RECONCILE_GRACE_SEC) are
    grace-protected and skipped; CoinDCX's positions endpoint can lag a
    fresh fill, so a too-aggressive evict would silently desync the bot
    from the exchange (see the big comment block above)."""
    if not RECONCILE_ENABLED:
        return None
    if not active_trades:
        return []
    real = fetch_real_positions_map()
    if real is None:
        # Conservative: fetch failed → leave active_trades untouched this cycle.
        log.debug(f"reconcile ({context}): positions fetch failed — skipping")
        return None
    real_syms = set(real.keys())
    now = time.time()
    phantoms = []
    skipped_grace = []  # symbols that look phantom but are too fresh to prune
    for s in list(active_trades.keys()):
        if s in real_syms:
            continue
        trade = active_trades.get(s) or {}
        try:
            entry_time = float(trade.get("entry_time", 0) or 0)
        except (TypeError, ValueError):
            entry_time = 0.0
        age = now - entry_time
        if age < RECONCILE_GRACE_SEC:
            skipped_grace.append((s, age))
            continue
        phantoms.append(s)
    for s in phantoms:
        active_trades.pop(s, None)
        log.info(f"🧹 RECONCILE ({context}): pruned phantom {s} — flat on "
                 f"CoinDCX, removed from tracking (NO order placed)")
    if skipped_grace:
        pretty = ", ".join(f"{s}({age:.1f}s)" for s, age in skipped_grace)
        log.info(f"🧹 RECONCILE ({context}): grace-protected {len(skipped_grace)} "
                 f"recent position(s) [{pretty}] — within {RECONCILE_GRACE_SEC}s "
                 f"of entry, CoinDCX positions API may not have caught up yet")
    if phantoms:
        _save_active_trades()
        log.info(f"🧹 RECONCILE ({context}): pruned {len(phantoms)} phantom(s) "
                 f"{phantoms} — active_trades now {len(active_trades)} "
                 f"{list(active_trades.keys())}")
    return phantoms


# ─── DAILY CAP HELPERS ─────────────────────────────────────
def _current_ist_date():
    """Return today's date in IST as a date object."""
    return datetime.now(IST_TZ).date()


def _check_and_reset_daily_counter():
    """If we've crossed midnight IST since the counter was last set, reset.
    Called at the top of every webhook + every monitor cycle."""
    global _daily_locked_pct_sum, _daily_lock_count, _daily_paused, _daily_counter_date
    today = _current_ist_date()
    if _daily_counter_date != today:
        if _daily_counter_date is not None:
            log.info(f"🌅 IST midnight crossed — resetting daily counter "
                     f"(previous day: locks={_daily_lock_count}, "
                     f"sum={_daily_locked_pct_sum:.2f}%, paused={_daily_paused})")
        _daily_locked_pct_sum = 0.0
        _daily_lock_count = 0
        _daily_paused = False
        _daily_counter_date = today


def _bump_daily_counter(lock_pct):
    """Called inside close_all_positions when a lock fires.
    Adds the triggering net% to the cumulative sum and trips the daily pause
    if the cap is exceeded."""
    global _daily_locked_pct_sum, _daily_lock_count, _daily_paused
    _check_and_reset_daily_counter()
    _daily_locked_pct_sum += lock_pct
    _daily_lock_count += 1
    log.info(f"📊 Daily progress: lock #{_daily_lock_count} added {lock_pct:.2f}% "
             f"→ cumulative {_daily_locked_pct_sum:.2f}% / cap {DAILY_CAP_PCT}%")
    if DAILY_CAP_ENABLED and _daily_locked_pct_sum >= DAILY_CAP_PCT and not _daily_paused:
        _daily_paused = True
        log.warning(f"🛑 DAILY CAP REACHED — cumulative {_daily_locked_pct_sum:.2f}% "
                    f"≥ {DAILY_CAP_PCT}% — ALL webhooks paused until IST midnight "
                    f"or manual /daily-cap/reset")


def daily_cap_active():
    """Returns True if daily cap is hit and webhooks should be rejected."""
    _check_and_reset_daily_counter()
    return DAILY_CAP_ENABLED and _daily_paused


def close_all_positions(trigger_reason="profit lock", trigger_pct=None, lock_type="profit"):
    """Close every position in active_trades via market order, clear state,
    cancel any native SLs, and activate the post-lock cooldown.

    lock_type controls which cooldown clock gets armed and whether the daily
    cap counter is bumped:
      "profit"  → arms _profit_lock_until,
                  bumps _daily_locked_pct_sum if trigger_pct is not None
      "loss"    → arms _loss_lock_until,
                  never bumps the daily counter (daily cap is profit-only)

    Both call paths emit the same "🔒 LOCK close" log line per symbol so
    Railway logs read the same. The header/footer log lines distinguish
    PROFIT LOCK vs LOSS LOCK so you can tell at a glance what fired.

    Orphan-proof: queries CoinDCX's /positions endpoint up-front and uses
    the REAL active_pos as the close quantity (not the bot's tracked qty,
    which can drift from float arithmetic, partial fills, or pre-existing
    positions from before the bot started). After the first pass, sleeps
    briefly and re-queries — if anything is still open (e.g. the step-aware
    retry rounded down a close and left a residue), it sweeps the remainder.
    The union of active_trades + real positions also catches orphan
    positions on symbols the bot isn't even tracking.
    """
    global _profit_lock_until, _loss_lock_until
    global _flatten_until
    snapshot = list(active_trades.items())
    header_emoji = "🛑" if lock_type == "loss" else "🔒"
    header_label = "LOSS LOCK" if lock_type == "loss" else "PROFIT LOCK"
    if lock_type == "flatten":
        header_emoji, header_label = "⏰", "DAILY FLATTEN"
    log.info(f"{header_emoji} {header_label} triggered ({trigger_reason}) — closing {len(snapshot)} positions")

    # ─── ARM COOLDOWN IMMEDIATELY ────────────────────────────
    # Critical fix: arm the cooldown clock BEFORE the close loop runs so the
    # webhook gate (in_profit_lock_cooldown / in_loss_lock_cooldown) starts
    # rejecting new alerts the instant the lock fires. Previously, this
    # assignment lived at the END of close_all_positions, AFTER iterating
    # through every position (~400ms per market order + 1.5s sweep settle
    # → 3-4s for 4 positions). Webhooks that landed in that window passed
    # the gate and reopened positions.
    #
    # Real incident (2026-05-29 14:23 UTC):
    #     14:23:44.638  🔒 PROFIT LOCK triggered — closing 4 positions
    #     14:23:44.972  🔻 LOCK close SUI
    #     14:23:45.275  🔻 LOCK close ENA
    #     14:23:45.649  🔻 LOCK close INJ
    #     14:23:45.866  🔻 LOCK close AVAX
    #     14:23:46.251  📩 FET reverse webhook arrived       ← gate let it pass
    #     14:23:47.240  📤 market_order sell 106 FET         ← reopened!
    #     14:23:47.652  📩 1000BONK reverse webhook arrived  ← gate let it pass
    #     14:23:48.032  ✅ PROFIT LOCK complete — cooldown set (too late)
    #     14:23:48.664  📤 market_order sell 4580 1000BONK   ← reopened!
    #     14:23:48.872  🔒 COOLDOWN: rejecting next FET entry (now armed)
    #
    # Arming up-front closes that window. The lock's own close orders are
    # placed via place_order_step_aware() directly, NOT through the webhook
    # handler, so the gate doesn't interfere with them.
    #
    # Side effect: cooldown duration is measured from trigger time instead
    # of completion time, so users see ~3s less cooldown at the back end —
    # negligible vs the bug. Behavior is identical for /profit-lock/force
    # since it routes through this same function.
    if lock_type == "flatten":
        _flatten_until = time.time() + DAILY_FLATTEN_COOLDOWN_SEC
    elif lock_type == "loss":
        _loss_lock_until = time.time() + LOSS_LOCK_COOLDOWN_SEC
    else:
        _profit_lock_until = time.time() + COOLDOWN_AFTER_LOCK_SEC

    with _trade_lock:
        # Query CoinDCX for the actual position state. If this fails, we degrade
        # gracefully to the tracked qty (legacy behavior); orphan risk returns
        # for this one lock cycle, but the alternative (skipping the lock
        # because we can't verify) is worse.
        real_positions = fetch_real_positions_map()
        if real_positions is None:
            log.warning("⚠️ Real-position fetch failed — falling back to tracked qty (orphan risk for this lock)")
            real_positions = {}

        # Iterate the union: anything the bot is tracking AND anything CoinDCX
        # shows as open. This catches orphans on symbols the bot lost track of
        # (e.g. across the previous deploy crash).
        symbols_to_close = set(active_trades.keys()) | set(real_positions.keys())
        for sym in symbols_to_close:
            try:
                trade = active_trades.get(sym, {})
                tracked_qty = float(trade.get("qty", 0) or 0)

                # Prefer the real CoinDCX position size. Fall back to tracked qty
                # only if the position isn't visible via the API (rare).
                if sym in real_positions:
                    close_qty = real_positions[sym]["qty_abs"]
                    close_side = "sell" if real_positions[sym]["side"] == "buy" else "buy"
                    lev = real_positions[sym]["leverage"] if not trade else trade.get("leverage", real_positions[sym]["leverage"])
                    mcy = real_positions[sym]["margin_ccy"] if not trade else trade.get("margin_ccy", real_positions[sym]["margin_ccy"])
                    if tracked_qty > 0 and abs(close_qty - tracked_qty) > 1e-9:
                        # STALE-READ GUARD (BERA 2026-09-30 07:04): a ladder book
                        # filled 0.4s earlier, the positions endpoint still showed
                        # the pre-book 308.1, the lock sold 308.1 against a real
                        # 206.5 and FLIPPED the account short 101.6. CoinDCX
                        # closes are not reduce-only, so over-closing opens the
                        # opposite side. Same side + real > tracked ⇒ trust the
                        # tracker (updated synchronously by the ladder/webhook);
                        # the post-close sweep catches any true residue.
                        if (real_positions[sym]["side"] == trade.get("side")
                                and close_qty > tracked_qty):
                            snapped = round_down_quantity(tracked_qty, fetch_mark_price(sym) or 1, symbol=sym)
                            log.info(f"📐 {sym} qty mismatch — tracked={tracked_qty}, real={close_qty} "
                                     f"(real looks STALE — closing tracked {snapped}; sweep catches residue)")
                            close_qty = snapped
                        else:
                            log.info(f"📐 {sym} qty mismatch — tracked={tracked_qty}, real={close_qty} (using real)")
                    if not trade:
                        log.info(f"🧹 {sym} found on CoinDCX but NOT in active_trades — orphan being cleaned up")
                elif tracked_qty > 0:
                    # Real fetch failed earlier; fall back to tracker
                    close_qty = tracked_qty
                    close_side = "sell" if trade.get("side") == "buy" else "buy"
                    lev = trade.get("leverage", DEFAULT_LEVERAGE)
                    mcy = trade.get("margin_ccy", DEFAULT_MARGIN)
                else:
                    continue  # tracked but qty=0 and not on exchange — nothing to do

                if close_qty <= 0:
                    continue

                log.info(f"🔻 LOCK close: {close_side.upper()} {close_qty} {sym}")
                # Use mark price as the reference for re-rounding on retry. fetch_mark_price
                # returns a recent value (cached/webhook fallback); if unavailable we use
                # entry_price since both branches inside the helper only use price as a
                # fallback heuristic — the cache hit from learning the step is what matters.
                ref_price = fetch_mark_price(sym) or float(trade.get("entry_price", 0) or 1)
                result, close_qty = place_order_step_aware(
                    pair=sym, side=close_side, qty=close_qty, price=ref_price,
                    leverage=lev, margin_ccy=mcy, label=f"{lock_type}_lock_close"
                )
                if isinstance(result, dict) and result.get("status") == "error":
                    log.warning(f"⚠️ Lock close failed for {sym}: {result.get('message','')}")
                log_trade_event(sym, close_side,
                                "daily_flatten" if lock_type == "flatten" else
                                "loss_lock" if lock_type == "loss" else "profit_lock",
                                "FILLED", trigger_reason)
            except Exception as e:
                log.error(f"❌ Lock close exception for {sym}: {e}", exc_info=True)

        # ─── POST-CLOSE SWEEP ────────────────────────────────────
        # The step-aware retry rounds DOWN on divisibility errors, which on a
        # CLOSE leaves the difference behind as an orphan. Wait briefly for
        # CoinDCX to settle the market orders, then re-query positions. Anything
        # still open gets a second close attempt — and by now the qty_step_cache
        # has the correct step (learned from the first reject), so this attempt
        # uses the right multiple from the start.
        try:
            time.sleep(1.5)  # let CoinDCX settle the close orders
            residual = fetch_real_positions_map()
            if residual:
                # CONFIRM-READ: the positions endpoint lags fills by 1–2s. A stale
                # read here would show a position our close already flattened, and
                # sweeping it would OPEN the opposite side. Re-read and sweep only
                # what both reads agree on (same side, same size).
                time.sleep(1.0)
                confirm = fetch_real_positions_map()
                if confirm is not None:
                    dropped = [s for s, p in residual.items()
                               if s not in confirm or confirm[s]["side"] != p["side"]
                               or abs(confirm[s]["qty_abs"] - p["qty_abs"]) > 1e-9]
                    if dropped:
                        log.info(f"🧹 Post-lock sweep: {dropped} changed between reads "
                                 f"(stale first read) — not sweeping them")
                    residual = {s: p for s, p in residual.items() if s not in dropped}
            if residual:
                log.warning(f"⚠️ Post-lock sweep: {len(residual)} position(s) still open: {list(residual.keys())}")
                for sym, pos in residual.items():
                    try:
                        sweep_qty = pos["qty_abs"]
                        sweep_side = "sell" if pos["side"] == "buy" else "buy"
                        sweep_lev = pos["leverage"]
                        sweep_mcy = pos["margin_ccy"]
                        # Pre-snap to the step grid before sending — qty_step_cache
                        # should now have the correct value, learned from the first
                        # pass's rejection (if any).
                        step = get_qty_step(sym)
                        if step and step > 0:
                            decimals = max(0, -math.floor(math.log10(step)))
                            sweep_qty = round(math.floor(sweep_qty / step + 1e-9) * step, decimals)
                        if sweep_qty <= 0:
                            log.warning(f"⚠️ Sweep skipped for {sym} — qty floors to 0 (step={step}, real={pos['qty_abs']})")
                            continue
                        log.info(f"🧹 SWEEP close: {sweep_side.upper()} {sweep_qty} {sym}")
                        ref_price = fetch_mark_price(sym) or 1
                        result, sweep_qty = place_order_step_aware(
                            pair=sym, side=sweep_side, qty=sweep_qty, price=ref_price,
                            leverage=sweep_lev, margin_ccy=sweep_mcy,
                            label=f"{lock_type}_lock_sweep"
                        )
                        if isinstance(result, dict) and result.get("status") == "error":
                            log.warning(f"⚠️ Sweep close failed for {sym}: {result.get('message','')} — "
                                        f"manual cleanup may be required")
                    except Exception as e:
                        log.error(f"❌ Sweep exception for {sym}: {e}", exc_info=True)
            else:
                log.info("✅ Post-lock sweep: no residual positions found")
        except Exception as e:
            log.error(f"❌ Post-lock sweep error: {e}", exc_info=True)

        # Cancel native SLs, clear tracking
        for sym in list(native_sl_orders.keys()):
            try:
                cancel_native_sl(sym)
            except Exception:
                pass
        active_trades.clear()
        _save_active_trades()
    # Cooldown clock was armed at the TOP of this function (see the big
    # comment block there). Here we just emit the completion log and
    # register with the streak / daily-cap trackers.
    if lock_type == "flatten":
        # Scheduled housekeeping — no streak / daily-cap / lock bookkeeping.
        cooldown_end = datetime.fromtimestamp(_flatten_until, IST_TZ).strftime("%H:%M:%S")
        log.info(f"✅ DAILY FLATTEN complete — all positions closed, "
                 f"entries blocked until {cooldown_end} IST")
    elif lock_type == "loss":
        cooldown_end = datetime.fromtimestamp(_loss_lock_until).strftime("%H:%M:%S")
        log.info(f"✅ LOSS LOCK complete — all positions closed, cooldown until {cooldown_end}")
        # Loss lock breaks any active profit-lock streak
        _register_loss_lock()
        # Intentionally NOT bumping the daily counter for loss events
    else:
        cooldown_end = datetime.fromtimestamp(_profit_lock_until).strftime("%H:%M:%S")
        log.info(f"✅ PROFIT LOCK complete — all positions closed, cooldown until {cooldown_end}")
        if trigger_pct is not None:
            _bump_daily_counter(trigger_pct)
        # Register with the streak tracker (may trigger the 1-hour pause)
        _register_profit_lock(trigger_pct=trigger_pct)


def profit_lock_worker():
    """Background thread: polls net ROE every POLL_INTERVAL_SEC; triggers close-all
    when threshold crossed. Skips polling during cooldown window."""
    log.info(f"🎯 Profit-lock monitor started — threshold={PROFIT_LOCK_PCT}%, "
             f"poll={POLL_INTERVAL_SEC}s, cooldown={COOLDOWN_AFTER_LOCK_SEC}s")
    while True:
        try:
            time.sleep(POLL_INTERVAL_SEC)
            if not PROFIT_LOCK_ENABLED:
                continue
            if time.time() < _profit_lock_until:
                continue  # in cooldown window
            if not active_trades:
                continue
            # Reconcile against exchange truth FIRST — drop phantoms so the
            # lock math reflects reality, not stale tracking. No-op on fetch
            # failure (leaves active_trades untouched).
            reconcile_active_trades(context="profit-lock")
            if not active_trades:
                continue  # every tracked position was a phantom
            pnl, margin, pct = compute_net_roe()
            if pct is None:
                log.debug("profit-lock: price fetch unavailable this cycle")
                continue
            # Verbose log every cycle so you can see it working in Railway
            log.info(f"🎯 net_roe check: pnl=₹{pnl:.2f} margin=₹{margin:.2f} "
                     f"net={pct:.2f}% (threshold={PROFIT_LOCK_PCT}%) "
                     f"positions={len(active_trades)}")
            if pct >= PROFIT_LOCK_PCT:
                close_all_positions(
                    trigger_reason=f"net ROE {pct:.2f}% ≥ {PROFIT_LOCK_PCT}%",
                    trigger_pct=pct
                )
        except Exception as e:
            log.error(f"profit-lock worker error: {e}", exc_info=True)


def in_profit_lock_cooldown():
    """Return True if we're currently in the post-lock cooldown window."""
    return time.time() < _profit_lock_until


def cooldown_remaining_sec():
    remaining = _profit_lock_until - time.time()
    return max(0, int(remaining))


# ─── LOSS-LOCK WORKER + HELPERS ───────────────────────────────────────
def loss_lock_worker():
    """Background thread: polls net ROE every POLL_INTERVAL_SEC; triggers
    close-all when net% drops to ≤ -LOSS_LOCK_PCT. Skips during cooldown.

    Sits alongside profit_lock_worker. The two are wired off the same
    compute_net_roe() so they always see the same pnl/margin numbers in
    the same cycle. Either firing arms its own cooldown clock; the webhook
    handler rejects against both clocks (OR).
    """
    log.info(f"🛑 Loss-lock monitor started — threshold=-{LOSS_LOCK_PCT}%, "
             f"poll={POLL_INTERVAL_SEC}s, cooldown={LOSS_LOCK_COOLDOWN_SEC}s, "
             f"enabled={LOSS_LOCK_ENABLED}")
    while True:
        try:
            time.sleep(POLL_INTERVAL_SEC)
            if not LOSS_LOCK_ENABLED:
                continue
            # Either cooldown active → wait. Order doesn't matter, just skip.
            if time.time() < _profit_lock_until:
                continue
            if time.time() < _loss_lock_until:
                continue
            if not active_trades:
                continue
            # Reconcile against exchange truth FIRST — critical here: a phantom
            # dragging net% negative could spuriously trip the loss-lock and
            # flatten REAL winning positions. No-op on fetch failure.
            reconcile_active_trades(context="loss-lock")
            if not active_trades:
                continue  # every tracked position was a phantom
            pnl, margin, pct = compute_net_roe()
            if pct is None:
                log.debug("loss-lock: price fetch unavailable this cycle")
                continue
            # Verbose log every cycle (mirrors profit-lock visibility)
            log.info(f"🛑 loss_roe check: pnl=₹{pnl:.2f} margin=₹{margin:.2f} "
                     f"net={pct:.2f}% (threshold=-{LOSS_LOCK_PCT}%) "
                     f"positions={len(active_trades)}")
            if pct <= -LOSS_LOCK_PCT:
                close_all_positions(
                    trigger_reason=f"net ROE {pct:.2f}% ≤ -{LOSS_LOCK_PCT}%",
                    trigger_pct=None,     # never bump daily cap
                    lock_type="loss"
                )
        except Exception as e:
            log.error(f"loss-lock worker error: {e}", exc_info=True)


def in_loss_lock_cooldown():
    """Return True if we're currently in the post-loss-lock cooldown window."""
    return time.time() < _loss_lock_until


def loss_cooldown_remaining_sec():
    remaining = _loss_lock_until - time.time()
    return max(0, int(remaining))


# ═══════════════════════════════════════════════════════════
#  BASELINE HELPERS
# ═══════════════════════════════════════════════════════════
def load_baseline_state():
    """Load baseline state from disk. Falls back to in-memory globals if file
    is missing/corrupt. File survives Railway redeploys only if a volume is
    mounted at the BASELINE_FILE's parent directory."""
    global _baseline_inr, _baseline_realized_pnl, _baseline_lock_count
    global _baseline_last_lock_at, _baseline_history
    try:
        with open(BASELINE_FILE) as f:
            state = json.load(f)
        _baseline_inr           = state.get("baseline")
        _baseline_realized_pnl  = float(state.get("realized_pnl", 0.0))
        _baseline_lock_count    = int(state.get("lock_count", 0))
        _baseline_last_lock_at  = state.get("last_lock_at")
        _baseline_history       = state.get("history", [])
        log.info(f"📐 Baseline loaded: ₹{_baseline_inr}, realized=₹{_baseline_realized_pnl:.2f}, "
                 f"locks={_baseline_lock_count}")
    except FileNotFoundError:
        log.info(f"📐 No baseline file at {BASELINE_FILE} — baseline starts uninitialized")
    except (json.JSONDecodeError, ValueError, KeyError) as e:
        log.warning(f"⚠️ Baseline file corrupt ({e}) — starting fresh")


def save_baseline_state():
    """Persist current baseline state to disk."""
    try:
        os.makedirs(os.path.dirname(BASELINE_FILE), exist_ok=True)
        with open(BASELINE_FILE, "w") as f:
            json.dump({
                "baseline": _baseline_inr,
                "realized_pnl": _baseline_realized_pnl,
                "lock_count": _baseline_lock_count,
                "last_lock_at": _baseline_last_lock_at,
                "history": _baseline_history[-50:],  # keep last 50 events
            }, f, indent=2)
    except Exception as e:
        log.error(f"❌ Failed to save baseline: {e}")


def baseline_current_equity():
    """Compute current account equity in INR from internal state.
    = baseline + realized P&L since baseline + unrealized P&L on open positions.
    Returns None if equity can't be computed (e.g. price fetch failed)."""
    if _baseline_inr is None:
        return None
    pnl_open, _, _ = compute_net_roe()
    if pnl_open is None:
        # Price fetch failed — treat unrealized as 0 (conservative for upside check)
        pnl_open = 0.0
    return _baseline_inr + _baseline_realized_pnl + pnl_open


def in_baseline_cooldown():
    """Return True if we're in the post-baseline-trigger cooldown window."""
    return time.time() < _baseline_cooldown_until


def baseline_cooldown_remaining_sec():
    return max(0, int(_baseline_cooldown_until - time.time()))


def trigger_baseline_lock():
    """Called from the worker when current equity crosses target.
    Closes all positions, banks the gain, rolls baseline forward, activates
    cooldown. Updates state file."""
    global _baseline_inr, _baseline_realized_pnl, _baseline_lock_count
    global _baseline_last_lock_at, _baseline_history, _baseline_cooldown_until

    old_baseline = _baseline_inr
    if old_baseline is None or old_baseline <= 0:
        return  # Defensive guard

    equity_at_trigger = baseline_current_equity()
    if equity_at_trigger is None:
        log.warning("⚠️ Baseline trigger aborted — equity unavailable")
        return

    log.info(f"🎯 BASELINE TRIGGER: equity ₹{equity_at_trigger:.2f} ≥ "
             f"target ₹{old_baseline * (1 + BASELINE_TRIGGER_PCT/100):.2f}")

    # Close all positions using the existing profit-lock close machinery.
    # This handles native SLs, market closes, log_trade_event, and clears
    # active_trades. We pass trigger_pct=None so it does NOT bump the
    # daily-cap counter (baseline locks are independent of daily-cap).
    close_all_positions(
        trigger_reason=f"baseline target — equity ₹{equity_at_trigger:.2f} ≥ "
                       f"₹{old_baseline * (1 + BASELINE_TRIGGER_PCT/100):.2f}",
        trigger_pct=None
    )

    # Roll baseline forward
    new_baseline = old_baseline * (1 + BASELINE_ROLLOVER_PCT / 100)
    realized_this_cycle = equity_at_trigger - old_baseline

    _baseline_inr = new_baseline
    _baseline_realized_pnl = 0.0  # reset for new cycle
    _baseline_lock_count += 1
    _baseline_last_lock_at = datetime.now(timezone.utc).isoformat()
    _baseline_history.append({
        "timestamp": _baseline_last_lock_at,
        "old_baseline": old_baseline,
        "trigger_equity": equity_at_trigger,
        "new_baseline": new_baseline,
        "realized_pnl": realized_this_cycle,
    })

    # Activate baseline-specific cooldown (independent of profit-lock cooldown)
    _baseline_cooldown_until = time.time() + BASELINE_COOLDOWN_SEC

    save_baseline_state()
    log.info(f"📈 Baseline rolled: ₹{old_baseline:.2f} → ₹{new_baseline:.2f} "
             f"(banked ₹{(new_baseline - old_baseline) - 0:.2f} buffer of ₹{realized_this_cycle - (new_baseline - old_baseline):.2f}, "
             f"cooldown={BASELINE_COOLDOWN_SEC}s)")


def baseline_record_realized_pnl(symbol, entry_price, exit_price, qty, side, leverage):
    """Add realized P&L from a closed (or partially closed) position to the
    baseline accumulator. Called from book/reverse/close handlers.
    No-op if baseline isn't initialized."""
    global _baseline_realized_pnl
    if _baseline_inr is None:
        return
    try:
        entry = float(entry_price or 0)
        exit_ = float(exit_price or 0)
        q     = float(qty or 0)
        if entry <= 0 or exit_ <= 0 or q <= 0:
            return
        direction = 1 if side == "buy" else -1
        pnl_usd = (exit_ - entry) * q * direction
        pnl_inr = pnl_usd * usdt_inr_rate()
        _baseline_realized_pnl += pnl_inr
        log.info(f"📐 Realized P&L recorded: {symbol} {side} {q} @ {entry}→{exit_} = "
                 f"₹{pnl_inr:+.2f} | total since baseline: ₹{_baseline_realized_pnl:+.2f}")
        save_baseline_state()
    except Exception as e:
        log.warning(f"baseline_record_realized_pnl failed for {symbol}: {e}")


def baseline_worker():
    """Background thread: every POLL_INTERVAL_SEC, checks if baseline target
    has been crossed and fires the lock if so. Self-gates on BASELINE_ENABLED
    so you can flip it via env var without redeploy (after restart)."""
    log.info(f"📐 Baseline monitor started — trigger={BASELINE_TRIGGER_PCT}%, "
             f"rollover={BASELINE_ROLLOVER_PCT}%, cooldown={BASELINE_COOLDOWN_SEC}s, "
             f"poll={POLL_INTERVAL_SEC}s, file={BASELINE_FILE}")
    while True:
        try:
            time.sleep(POLL_INTERVAL_SEC)
            if not BASELINE_ENABLED:
                continue
            if _baseline_inr is None or _baseline_inr <= 0:
                continue  # Not initialized
            if in_baseline_cooldown():
                continue  # Already triggered, in cooldown
            equity = baseline_current_equity()
            if equity is None:
                continue
            target = _baseline_inr * (1 + BASELINE_TRIGGER_PCT / 100)
            if equity >= target:
                trigger_baseline_lock()
        except Exception as e:
            log.error(f"baseline worker error: {e}", exc_info=True)


def log_trade_event(symbol, action, alert_type, result, reason=""):
    trade_log.append({
        "time": datetime.now().strftime("%H:%M:%S"),
        "symbol": symbol, "action": action,
        "type": alert_type, "result": result, "reason": reason
    })
    if len(trade_log) > MAX_LOG:
        trade_log.pop(0)

def set_active_trade(pair, side, qty, entry_price, order_id, tp_price=None, sl_price=None, leverage=5, margin_ccy="INR"):
    active_trades[pair] = {
        "pair": pair, "side": side, "qty": qty, "original_qty": qty,
        "entry_price": entry_price, "entry_time": time.time(),
        "order_id": order_id, "tp_price": tp_price, "sl_price": sl_price,
        "books_done": 0, "leverage": leverage, "margin_ccy": margin_ccy
    }
    log.info(f"📝 Tracked: {side.upper()} {qty} {pair} @ {entry_price} | TP={tp_price} SL={sl_price}")
    _save_active_trades()

def clear_active_trade(pair, reason=""):
    old = active_trades.pop(pair, None)
    if old:
        cancel_native_sl(pair)
        log.info(f"🔓 Cleared: {pair} — {reason}")
        _save_active_trades()

def calc_quantity(coin_price, leverage, symbol=None):
    if FIXED_MARGIN_INR <= 0:
        return 0
    available_usdt = (FIXED_MARGIN_INR * WALLET_USAGE_PCT) / usdt_inr_rate()
    raw_qty = (available_usdt * leverage) / coin_price
    return round_down_quantity(raw_qty, coin_price, symbol=symbol)


# ═══════════════════════════════════════════════════════════
#  NATIVE SL — standalone stop-market order (no position ID needed)
#  Works with INR-margin positions
# ═══════════════════════════════════════════════════════════
native_sl_orders = {}  # {symbol: {"order_id": "...", "sl_price": ...}}

def place_native_sl(symbol, side, qty, sl_price, leverage, margin_ccy):
    """DISABLED — market_order + stop_price executes immediately on CoinDCX.
    Need to find correct stop order type before re-enabling."""
    log.info(f"🛡️ Native SL SKIPPED (disabled): {symbol} @ {sl_price} — needs stop order type fix")
    return


# ═══════════════════════════════════════════════════════════
#  EXCHANGE TP/SL — positions/create_tpsl (trigger orders on CoinDCX)
# ═══════════════════════════════════════════════════════════
exchange_tpsl = {}  # {symbol: {"pos_id": ..., "tp": ..., "sl": ...}}

# Futures TP/SL price tick, learned from CoinDCX's own rejection. The tick
# cache above comes from the SPOT /markets_details feed, which for some pairs is
# finer than the futures price step (B-BTW_USDT: spot 6 decimals, futures
# trigger price must be divisible by 0.0001 → HTTP 422 FUTURES_TPSL_ERR_000).
tpsl_tick_cache = {}  # {symbol: tick}

def _tpsl_levels(side, avg, tick):
    """TP/SL trigger prices off the avg fill, rounded to `tick`: TP rounds
    toward entry (never further than TP_PCT), SL rounds away from entry (never
    tighter than SL_PCT)."""
    tp = sl = None
    if TP_PCT > 0:
        raw = avg * (1 + TP_PCT / 100.0) if side == "buy" else avg * (1 - TP_PCT / 100.0)
        tp = round_to_tick(raw, tick) if side == "buy" else round_up_to_tick(raw, tick)
    if SL_PCT > 0:
        raw = avg * (1 - SL_PCT / 100.0) if side == "buy" else avg * (1 + SL_PCT / 100.0)
        sl = round_to_tick(raw, tick) if side == "buy" else round_up_to_tick(raw, tick)
    return tp, sl


def place_exchange_tpsl(symbol, pos_id, side, avg):
    """Place TP (take_profit_market) + SL (stop_market) on the exchange for the
    position `pos_id`, measured off the real avg fill. Returns True when every
    leg that is switched on (TP_PCT>0 / SL_PCT>0) was accepted.
    Self-heals a price-tick rejection ("Price should be divisible by X"): learns
    X for this symbol, re-rounds, and retries once within the same call."""
    if not pos_id or not avg or avg <= 0:
        return False
    tick = tpsl_tick_cache.get(symbol) or get_tick_size(symbol)
    for attempt in (1, 2):
        tp, sl = _tpsl_levels(side, avg, tick)
        if tp is None and sl is None:
            return False
        body = {"id": pos_id}
        if tp is not None:
            body["take_profit"] = {"stop_price": str(tp), "order_type": "take_profit_market"}
        if sl is not None:
            body["stop_loss"] = {"stop_price": str(sl), "order_type": "stop_market"}
        try:
            resp = _sign_post("/exchange/v1/derivatives/futures/positions/create_tpsl", body)
            txt = resp.text[:400]
            if resp.status_code != 200:
                learned = _parse_step_from_error(txt)
                if attempt == 1 and learned and learned != tick:
                    log.info(f"🏦 EXCHANGE TP/SL tick learned for {symbol}: {tick} → {learned} — retrying")
                    tpsl_tick_cache[symbol] = learned
                    tick = learned
                    continue
                log.warning(f"⚠️ EXCHANGE TP/SL rejected {symbol}: HTTP {resp.status_code} {txt}")
                return False
            data = resp.json() if resp.content else {}
            errs = []
            if isinstance(data, dict):
                for leg in ("take_profit", "stop_loss"):
                    d = data.get(leg)
                    if isinstance(d, dict) and d.get("error"):
                        errs.append(f"{leg}: {d.get('error')}")
            if errs:
                log.warning(f"⚠️ EXCHANGE TP/SL partial for {symbol}: {'; '.join(errs)} | {txt}")
                return False
            exchange_tpsl[symbol] = {"pos_id": pos_id, "tp": tp, "sl": sl}
            log.info(f"🏦 EXCHANGE TP/SL set: {symbol} {side.upper()} avg={avg} "
                     f"TP={_fmt_px(tp)} SL={_fmt_px(sl)} tick={tick} (pos {pos_id})")
            return True
        except Exception as e:
            log.warning(f"⚠️ EXCHANGE TP/SL error for {symbol}: {e}")
            return False
    return False


def cancel_exchange_tpsl(symbol):
    """Cancel every open order on the symbol's position (TP/SL legs included).
    The position id is fixed per pair, so a leftover TP/SL would otherwise act
    on the NEXT position in this pair (e.g. the new leg of a flip)."""
    info = exchange_tpsl.pop(symbol, None)
    if not info or not info.get("pos_id"):
        return
    try:
        resp = _sign_post("/exchange/v1/derivatives/futures/positions/cancel_all_open_orders_for_position",
                          {"id": info["pos_id"]})
        if resp.status_code == 200:
            log.info(f"🏦 EXCHANGE TP/SL cancelled: {symbol}")
        else:
            log.warning(f"⚠️ EXCHANGE TP/SL cancel {symbol}: HTTP {resp.status_code} {resp.text[:200]}")
    except Exception as e:
        log.warning(f"⚠️ EXCHANGE TP/SL cancel error for {symbol}: {e}")


def cancel_native_sl(symbol):
    """Cancel existing native SL order (and any exchange TP/SL on the position)."""
    cancel_exchange_tpsl(symbol)
    if symbol not in native_sl_orders:
        return

    order_info = native_sl_orders.pop(symbol)
    order_id = order_info.get("order_id", "")

    if not order_id or order_id == "unknown":
        return

    try:
        body = {"id": order_id}
        resp = _sign_post("/exchange/v1/derivatives/futures/orders/cancel", body)
        if resp.status_code == 200:
            log.info(f"🛡️ Native SL cancelled: {symbol} | order={order_id}")
        else:
            log.warning(f"⚠️ Native SL cancel may have failed: {symbol} — likely already filled")
    except Exception as e:
        log.warning(f"⚠️ Native SL cancel error for {symbol}: {e}")


# ═══════════════════════════════════════════════════════════
#  WEBHOOK HANDLER — Pine drives all decisions
# ═══════════════════════════════════════════════════════════
@app.route("/webhook", methods=["POST"])
def webhook():
    try:
        data = request.get_json(force=True, silent=True)
        if data is None:
            try:
                data = json.loads((request.data or b"{}").decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                return jsonify({"status": "rejected", "reason": "invalid JSON body"}), 200
        log.info(f"📩 Webhook: {json.dumps(_redact(data))}")

        if not _secret_ok(data.get("secret")):
            return jsonify({"error": "unauthorized"}), 401

        action = data.get("action", "").lower()
        symbol = data.get("symbol", "")
        alert_type = data.get("type", "entry").lower()
        leverage = int(data.get("leverage", DEFAULT_LEVERAGE))
        margin_ccy = data.get("margin_currency", DEFAULT_MARGIN)
        coin_price = float(data.get("price", 0))

        tp_price = float(data.get("tp_price", 0)) if data.get("tp_price") else None
        sl_price = float(data.get("sl_price", 0)) if data.get("sl_price") else None
        book_pct = float(data.get("book_pct", 33)) / 100

        # Flat-only entry fields (see FLAT-ONLY ENTRIES near active_trades).
        flat_only = str(data.get("flat_only", "0")).strip().lower() in ("1", "true", "yes")
        try:
            setup_ms = int(float(data.get("setup_time") or 0))
        except (TypeError, ValueError, OverflowError):
            setup_ms = 0

        # Record the freshest price for this symbol — used by profit-lock monitor
        if symbol and coin_price > 0:
            record_webhook_price(symbol, coin_price)

        if action not in ("buy", "sell"):
            return jsonify({"status": "rejected", "reason": "invalid action"}), 200
        if not symbol:
            return jsonify({"status": "rejected", "reason": "missing symbol"}), 200

        # ─── SIGNAL REVERSAL — see REVERSE_SIGNALS ────────────
        if REVERSE_SIGNALS:
            tp_price = sl_price = None
            if alert_type in ("entry", "reverse"):
                global _reversed_count
                pine_action = action
                action = "sell" if pine_action == "buy" else "buy"
                _reversed_count += 1
                log.info(f"🔃 REVERSED SIGNAL: {symbol} Pine {pine_action.upper()} → "
                         f"taking {action.upper()}")

        # ─── LABELED GATE — reject unlabeled (resync/ghost) ENTRIES ─────────────
        # Entry-only Pine stamps every entry webhook with "labeled": "1" when the
        # chart entry LABEL drew on that bar, and "0" when it did not (the resync
        # catch-up path fires an entry webhook WITHOUT drawing a label — that is the
        # unlabeled ghost that wiped PENGU / XPL). Reject any ENTRY explicitly marked
        # labeled == "0". ALLOW-IF-ABSENT: an entry with no `labeled` field at all
        # still passes, so alerts not yet recreated on the labeled-flag Pine keep
        # working during the recreation sweep. Scoped to type==entry ONLY; book,
        # close and reverse are never gated (they must always process). Once every
        # alert is recreated on the new Pine, only labeled entries exist anyway.
        if alert_type == "entry" and str(data.get("labeled", "1")) == "0":
            log.info(f"🏷️ UNLABELED entry rejected: {symbol} {action} "
                     f"(resync/ghost — no chart label)")
            log_trade_event(symbol, action, "entry", "UNLABELED", "no chart label")
            return jsonify({"status": "rejected",
                            "reason": "unlabeled entry (no chart label)"}), 200

        # ─── DAILY CAP HARD-STOP GATE ─────────────────────────
        # If today's cumulative locked profit ≥ DAILY_CAP_PCT, reject new
        # ENTRY and REVERSE webhooks. State persists until IST midnight
        # rollover OR manual /daily-cap/reset.
        #
        # CLOSE and BOOK pass through — same reasoning as every other gate
        # below, and the same root cause as the TAO phantom-entry incident
        # (May 31 2026): a blocked close leaves a live position with no exit
        # primitive, and lets Pine's state drift out of sync with the book.
        # The old argument for blocking closes here was "everything is flat by
        # the time the cap trips" — but that is exactly the argument that
        # failed for the loss-lock cooldown. Partial fills, in-flight orders
        # and reconcile races are precisely the cases where it is not true,
        # and those are the cases where a close matters most.
        if daily_cap_active() and alert_type in ("entry", "reverse"):
            log.info(f"🛑 DAILY CAP: rejecting {alert_type} for {symbol} "
                     f"(cumulative {_daily_locked_pct_sum:.2f}% / cap {DAILY_CAP_PCT}%)")
            log_trade_event(symbol, action, alert_type, "DAILY_CAP",
                            f"sum={_daily_locked_pct_sum:.2f}%")
            return jsonify({
                "status": "rejected",
                "reason": f"daily cap reached ({_daily_locked_pct_sum:.2f}% ≥ {DAILY_CAP_PCT}%)"
            }), 200

        # ─── DAILY P&L TARGET GATE (INR) ──────────────────────
        # Rupee-denominated day stop. Scoped to ENTRY/REVERSE — closes and
        # books must always pass, same reasoning as every gate above.
        if daily_pnl_blocking() and alert_type in ("entry", "reverse"):
            pnl_str = f"₹{_dpnl_last_pnl:+.2f}" if _dpnl_last_pnl is not None else "unknown"
            log.info(f"🛑 DAILY P&L: rejecting {alert_type} for {symbol} — "
                     f"{_dpnl_hit_reason} (now {pnl_str})")
            log_trade_event(symbol, action, alert_type, "DAILY_PNL", _dpnl_hit_reason or "tripped")
            return jsonify({
                "status": "rejected",
                "reason": f"daily P&L target reached ({_dpnl_hit_reason}); "
                          f"resumes at IST midnight or /daily-pnl/reset"
            }), 200

        # ─── DAILY FLATTEN COOLDOWN GATE ──────────────────────
        # Short block after the scheduled daily flatten so in-flight Pine
        # entries can't reopen mid-close. CLOSE and BOOK always pass.
        if in_flatten_cooldown() and alert_type in ("entry", "reverse"):
            remaining = flatten_cooldown_remaining_sec()
            log.info(f"⏰ FLATTEN COOLDOWN: rejecting {alert_type} for {symbol} — {remaining}s left")
            log_trade_event(symbol, action, alert_type, "FLATTEN_COOLDOWN", f"{remaining}s remaining")
            return jsonify({"status": "rejected", "reason": f"daily-flatten cooldown ({remaining}s)"}), 200

        # ─── PROFIT-LOCK COOLDOWN GATE ────────────────────────
        # After an auto-close-all, reject ENTRY and REVERSE webhooks for
        # COOLDOWN_AFTER_LOCK_SEC seconds so Pine's internal state can
        # resync before new trades are accepted.
        # CLOSE and BOOK always pass through — blocking them would orphan
        # any position that survived the lock (partial fill, race, etc.)
        # and prevent Pine's sl_wait closes from reaching the server.
        if in_profit_lock_cooldown() and alert_type in ("entry", "reverse"):
            remaining = cooldown_remaining_sec()
            log.info(f"🔒 COOLDOWN: rejecting {alert_type} for {symbol} — {remaining}s left")
            log_trade_event(symbol, action, alert_type, "COOLDOWN", f"{remaining}s remaining")
            return jsonify({"status": "rejected", "reason": f"profit-lock cooldown ({remaining}s)"}), 200

        # ─── LOSS-LOCK COOLDOWN GATE ──────────────────────────
        # After a loss-lock auto-close-all, reject ENTRY and REVERSE webhooks
        # for LOSS_LOCK_COOLDOWN_SEC seconds so Pine's internal state can
        # resync before new trades are accepted.
        # CLOSE and BOOK always pass through — same reasoning as the
        # profit-lock gate above. Blocking closes during loss cooldown was
        # the root cause of the TAO phantom-entry incident (May 31 2026):
        # Pine's sl_wait close was rejected → the server cleared active_trades
        # → Pine's wait-bars countdown completed → entry fired into an empty
        # active_trades → server accepted it. Fix: closes must never be gated.
        if in_loss_lock_cooldown() and alert_type in ("entry", "reverse"):
            remaining = loss_cooldown_remaining_sec()
            log.info(f"🛑 LOSS COOLDOWN: rejecting {alert_type} for {symbol} — {remaining}s left")
            log_trade_event(symbol, action, alert_type, "LOSS_COOLDOWN", f"{remaining}s remaining")
            return jsonify({"status": "rejected", "reason": f"loss-lock cooldown ({remaining}s)"}), 200

        # ─── BASELINE COOLDOWN GATE ───────────────────────────
        # After a baseline trigger fires, reject ENTRY and REVERSE webhooks
        # for BASELINE_COOLDOWN_SEC seconds. BOOK and CLOSE are allowed
        # through so any in-flight Pine signals on positions that somehow
        # remained open can still be processed cleanly.
        if in_baseline_cooldown() and alert_type in ("entry", "reverse"):
            remaining = baseline_cooldown_remaining_sec()
            log.info(f"📐 BASELINE COOLDOWN: rejecting {alert_type} for {symbol} — {remaining}s left")
            log_trade_event(symbol, action, alert_type, "BASELINE_COOLDOWN", f"{remaining}s remaining")
            return jsonify({"status": "rejected", "reason": f"baseline cooldown ({remaining}s)"}), 200

        # ─── STREAK PAUSE GATE ────────────────────────────────
        # If STREAK_PAUSE_COUNT (default 3) profit locks fired in a row without
        # a loss lock in between, pause ENTRY and REVERSE for STREAK_PAUSE_SEC
        # (default 3600s = 1h). Books and closes still flow so any straggler
        # Pine signals on still-open positions can resolve. Reset on either
        # (a) loss lock fires, (b) pause expires, (c) /streak-pause/reset.
        if in_streak_pause() and alert_type in ("entry", "reverse"):
            remaining = streak_pause_remaining_sec()
            log.info(f"⏸️ STREAK PAUSE: rejecting {alert_type} for {symbol} — "
                     f"{_streak_profit_lock_count} consecutive profit locks, "
                     f"{remaining}s remaining")
            log_trade_event(symbol, action, alert_type, "STREAK_PAUSE",
                            f"{_streak_profit_lock_count} locks, {remaining}s remaining")
            return jsonify({"status": "rejected",
                            "reason": f"streak pause ({_streak_profit_lock_count} consecutive "
                                      f"profit locks, {remaining}s remaining)"}), 200

        # ─── SL LOCKOUT GATE ──────────────────────────────────
        # If this symbol's SL was hit within SL_LOCKOUT_SEC, reject
        # any new entry/reverse for it. Books and closes pass through
        # so any in-flight Pine signals on still-open positions can
        # resolve cleanly. After the lockout expires, the next Pine
        # entry/reverse for this symbol is accepted normally.
        if alert_type in ("entry", "reverse"):
            locked, remaining = in_sl_lockout(symbol)
            if locked:
                log.info(f"🚫 SL LOCKOUT: rejecting {alert_type} for {symbol} — {remaining}s left")
                log_trade_event(symbol, action, alert_type, "SL_LOCKOUT", f"{remaining}s remaining")
                return jsonify({"status": "rejected",
                                "reason": f"SL lockout on {symbol} ({remaining}s)"}), 200

        # ─── TARGET CURRENT VALUE GATE ────────────────────────
        # If wallet equity has hit TARGET_CURRENT_VALUE, reject all new
        # entries and reverses. Books and closes still pass through so
        # existing positions can resolve cleanly. Trading resumes only
        # when /target/set is called with a higher value (or /target/clear
        # is called explicitly).
        if TARGET_ENABLED and _target_hit and alert_type in ("entry", "reverse"):
            cur = _target_last_value
            cur_str = f"₹{cur:.2f}" if cur is not None else "unknown"
            log.info(f"🎯 TARGET HIT: rejecting {alert_type} for {symbol} — "
                     f"current={cur_str} >= target=₹{_target_value:.2f}")
            log_trade_event(symbol, action, alert_type, "TARGET_HIT",
                            f"current={cur_str} target=₹{_target_value:.2f}")
            return jsonify({"status": "rejected",
                            "reason": f"target ₹{_target_value:.2f} reached "
                                      f"(current={cur_str})"}), 200

        with _trade_lock:
            # ─── ENTRY — initial position ─────────────────────────
            if alert_type == "entry":
                # ─── FLAT-ONLY GATE ───────────────────────────────────
                # Only for entries that ask for it. Rule A: held on either side →
                # skip (no stacking, no flip). Rule B: setup formed at or before
                # this symbol's last exit → skip. Inside _trade_lock, so the book
                # cannot change between the check and the order.
                if flat_only:
                    held = active_trades.get(symbol)
                    if held is not None:
                        mins = int((time.time() - float(held.get("entry_time", 0) or 0)) // 60)
                        _flat_only_skips["held"] += 1
                        log.info(f"🚫 SKIP flat-only entry: {symbol} {action.upper()} — "
                                 f"holding {str(held.get('side', '?')).upper()} ({mins}m)")
                        log_trade_event(symbol, action, "entry", "SKIP",
                                        f"flat-only: holding {held.get('side', '?')} ({mins}m)")
                        return jsonify({"status": "skipped",
                                        "reason": f"flat-only: {symbol} already held "
                                                  f"({held.get('side', '?')})"}), 200
                    last_exit = _symbol_last_exit.get(symbol)
                    if FLAT_ONLY_SETUP_CHECK and last_exit and setup_ms > 0:
                        now_ms = time.time() * 1000.0
                        if setup_ms > now_ms + 60_000 or setup_ms < 1_000_000_000_000:
                            # In the future, or not epoch MILLISECONDS at all (seconds,
                            # a bar count, garbage) — do not act on it.
                            log.warning(f"⚠️ flat-only: implausible setup_time {setup_ms} "
                                        f"for {symbol} — rule B not applied")
                        elif setup_ms <= last_exit * 1000.0:
                            before_s = (last_exit * 1000.0 - setup_ms) / 1000.0
                            _flat_only_skips["stale_setup"] += 1
                            log.info(f"🚫 SKIP flat-only entry: {symbol} {action.upper()} — "
                                     f"setup formed {before_s:.1f}s before the last exit "
                                     f"(while the position was still open)")
                            log_trade_event(symbol, action, "entry", "SKIP",
                                            f"flat-only: setup {before_s:.1f}s before last exit")
                            return jsonify({"status": "skipped",
                                            "reason": "flat-only: setup formed before the "
                                                      "last exit"}), 200

                if symbol in active_trades:
                    trade = active_trades[symbol]
                    # ─── SKIP unless this is a flip on the new architecture ───
                    # Skip a repeat entry when it's the SAME direction (don't stack),
                    # OR when SERVER_EXITS_ENABLED is off. The flip path below is the
                    # entry-only-Pine behavior (opposite entry = close+reopen); it is
                    # coupled to SERVER_EXITS_ENABLED so an account NOT yet cut over to
                    # entry-only Pine keeps the old "skip if already active" rule
                    # exactly — provably dormant, no entry-handler behavior change
                    # until SERVER_EXITS_ENABLED is flipped true on that account.
                    if action == trade["side"] or not SERVER_EXITS_ENABLED:
                        mins = int((time.time() - trade["entry_time"]) // 60)
                        why = "same dir" if action == trade["side"] else "server-exits off"
                        log.info(f"🚫 SKIP entry: {symbol} already active "
                                 f"({mins}m, {trade['side']}, {why})")
                        log_trade_event(symbol, action, "entry", "SKIP",
                                        f"already active ({mins}m, {why})")
                        return jsonify({"status": "skipped",
                                        "reason": f"already active ({why})"}), 200

                    # ─── OPPOSITE DIRECTION — Pine-driven reverse (flip) ──
                    # Entry-only Pine no longer sends a `reverse` webhook; a flip
                    # arrives as an opposite-direction ENTRY. Honour the agreed rule
                    # "opposite Pine entry = close-current-open-new": flatten the
                    # existing leg, confirm flat on the exchange before reopening
                    # (never double-margin-lock — same guard the reverse branch
                    # uses), then open the new direction and let the ladder re-arm
                    # fresh on its next poll. Self-contained on purpose: mirrors the
                    # trusted reverse path without touching it, and skips the margin
                    # gate (the close just freed equivalent margin, and the avail
                    # cache would read stale pre-close — exactly why the reverse
                    # reopen has no margin gate either).
                    # ─── FRESH-LEG GUARD — see FLIP_FRESH_GRACE_SEC ───
                    try:
                        leg_age = time.time() - float(trade.get("entry_time") or 0)
                    except (TypeError, ValueError):
                        leg_age = 1e9
                    if FLIP_FRESH_GRACE_SEC > 0 and 0 <= leg_age < FLIP_FRESH_GRACE_SEC:
                        _flip_guard_stats["fresh_skips"] += 1
                        log.info(f"⏱️ SKIP flip: {symbol} {trade['side'].upper()} leg is only "
                                 f"{leg_age:.1f}s old (< {FLIP_FRESH_GRACE_SEC:.0f}s) — exchange "
                                 f"snapshot not reliable yet; keeping the current leg")
                        log_trade_event(symbol, action, "entry", "SKIP",
                                        f"flip on fresh leg ({leg_age:.1f}s)")
                        return jsonify({"status": "skipped",
                                        "reason": f"flip on fresh leg ({leg_age:.1f}s old)"}), 200

                    flip_prev_side  = trade["side"]
                    flip_entry_px   = trade["entry_price"]
                    flip_close_side = "sell" if flip_prev_side == "buy" else "buy"
                    flip_close_qty  = trade["qty"]
                    log.info(f"🔄 FLIP: {symbol} {flip_prev_side.upper()}→{action.upper()} "
                             f"(opposite-direction Pine entry)")
                    cancel_native_sl(symbol)
                    # REDUCE-ONLY CLAMP: never send more than the exchange holds.
                    # A stale tracker here would close nothing and open a fresh
                    # position on the OLD side, immediately before we open the new
                    # one — double exposure in opposite directions.
                    if flip_close_qty > 0:
                        flip_close_qty, flip_flat = clamp_close_qty(
                            symbol, flip_close_qty, label="flip_close")
                        if flip_flat:
                            log.info(f"🔄 FLIP: {symbol} old leg already flat — "
                                     f"skipping close, proceeding to reopen")
                    if flip_close_qty > 0:
                        log.info(f"🔻 FLIP close: {flip_close_side.upper()} {flip_close_qty} {symbol}")
                        flip_result, flip_close_qty = place_order_step_aware(
                            pair=symbol, side=flip_close_side, qty=flip_close_qty,
                            price=coin_price, leverage=trade.get("leverage", leverage),
                            margin_ccy=trade.get("margin_ccy", margin_ccy),
                            label="flip_close"
                        )
                        if isinstance(flip_result, dict) and flip_result.get("status") == "error":
                            log.warning(f"⚠️ Flip close failed (likely already closed): "
                                        f"{flip_result.get('message','')}")

                    # Record realized P&L on the closed leg for baseline tracking.
                    baseline_record_realized_pnl(
                        symbol=symbol, entry_price=flip_entry_px, exit_price=coin_price,
                        qty=flip_close_qty, side=flip_prev_side, leverage=leverage
                    )
                    clear_active_trade(symbol, f"flip {flip_prev_side}→{action}")
                    log_trade_event(symbol, flip_close_side, "flip_close", "FILLED",
                                    f"{flip_prev_side}→{action}")

                    # Poll-confirm flat before reopening (up to 4s, ~16 polls). If
                    # the close hasn't settled, ABORT the reopen — stay flat and let
                    # Pine's next entry re-enter cleanly. Better a missed flip than a
                    # double-margin-locked position (INJ/ZEC/HYPE pattern).
                    flat = wait_for_symbol_flat(symbol, timeout=4.0, poll_interval=0.25)
                    if flat is False:
                        log.error(f"❌ ABORT flip reopen for {symbol} — exchange still shows "
                                  f"position open after 4s. Reopening now would double-lock "
                                  f"margin. Staying flat; next Pine entry re-enters cleanly.")
                        log_trade_event(symbol, action, "flip_entry", "ABORT",
                                        "close did not settle within 4s")
                        # SAFETY NET: no close was sent (the clamp read "flat") yet the
                        # exchange holds a position → it is real and now untracked.
                        # Re-track it from the exchange so the ladder arms and manages
                        # it, instead of leaving an orphan with no exits.
                        if flip_close_qty <= 0:
                            try:
                                real_ = fetch_real_positions_map() or {}
                                rp_ = real_.get(symbol)
                                if rp_ and float(rp_.get("qty_abs", 0) or 0) > 0:
                                    set_active_trade(
                                        symbol, rp_["side"], float(rp_["qty_abs"]),
                                        float(rp_.get("avg_price") or 0) or coin_price,
                                        "readopted",
                                        leverage=rp_.get("leverage", leverage),
                                        margin_ccy=rp_.get("margin_ccy", margin_ccy))
                                    _flip_guard_stats["readopted"] += 1
                                    log.warning(f"🧲 RE-ADOPTED {symbol} {rp_['side'].upper()} "
                                                f"{rp_['qty_abs']} from the exchange — ladder "
                                                f"will arm on the next poll")
                                    log_trade_event(symbol, rp_["side"], "flip_entry", "READOPT",
                                                    "untracked leg re-tracked after abort")
                            except Exception as e_:
                                log.error(f"re-adopt {symbol} failed: {e_}")
                        return jsonify({"status": "aborted",
                                        "reason": f"flip close on {symbol} did not settle within 4s"}), 200
                    # flat True (verified) or None (API blip after ≥4s polling) → proceed.

                    # GOVERNOR — the old leg is closed (closes are never blocked);
                    # a symbol out of entries stays flat instead of reopening.
                    gov_why = governor_block(symbol, action, "flip_entry")
                    if gov_why:
                        return jsonify({"status": "closed", "from": flip_prev_side,
                                        "reason": f"{gov_why} — old trade closed, staying flat"}), 200

                    # Reopen in the new direction. Sizes/tracks like a fresh entry;
                    # ladder arms on its next poll. No margin gate (see above).
                    quantity = calc_quantity(coin_price, leverage, symbol=symbol)
                    if quantity <= 0:
                        log.error(f"❌ REJECT flip entry: {symbol} — qty=0")
                        log_trade_event(symbol, action, "flip_entry", "REJECT", "qty=0")
                        return jsonify({"status": "rejected", "reason": "flip entry qty=0"}), 200

                    log.info(f"🔄 FLIP entry: {action.upper()} {quantity} {symbol} "
                             f"| TP={tp_price} SL={sl_price}")
                    result, quantity = place_order_step_aware(
                        pair=symbol, side=action, qty=quantity, price=coin_price,
                        leverage=leverage, margin_ccy=margin_ccy, label="flip_entry"
                    )
                    if isinstance(result, dict) and result.get("status") == "error":
                        err = result.get("message", "")
                        log.error(f"❌ Flip entry failed: {err}")
                        log_trade_event(symbol, action, "flip_entry", "REJECT", err)
                        return jsonify({"status": "rejected", "reason": err}), 200

                    order_id = result.get("id", "unknown") if isinstance(result, dict) else "unknown"
                    filled_qty = float(result.get("total_quantity", quantity)) if isinstance(result, dict) else quantity
                    set_active_trade(symbol, action, filled_qty, coin_price, order_id,
                                     tp_price=tp_price, sl_price=sl_price,
                                     leverage=leverage, margin_ccy=margin_ccy)
                    governor_record(symbol)
                    log_trade_event(symbol, action, "flip_entry", "FILLED",
                                    f"{flip_prev_side}→{action} TP={tp_price} SL={sl_price}")
                    if sl_price:
                        place_native_sl(symbol, action, filled_qty, sl_price, leverage, margin_ccy)
                    return jsonify({"status": "flipped", "from": flip_prev_side,
                                    "to": action, "order": result}), 200

                # ─── GOVERNOR — max entries per symbol per window ─────
                gov_why = governor_block(symbol, action, "entry")
                if gov_why:
                    return jsonify({"status": "rejected", "reason": gov_why}), 200

                # ─── POSITION CAP — hard ceiling on concurrent symbols ───
                # A fresh entry on a NEW symbol is rejected once the bot already
                # holds MAX_POSITIONS distinct symbols. Re-entries on a tracked
                # symbol (handled just above) and reverses (1-for-1 flips on an
                # existing symbol) are NOT counted — they don't add a position.
                # Inside _trade_lock, so the count can't race another entry.
                # 0 = unlimited.
                if MAX_POSITIONS > 0 and len(active_trades) >= MAX_POSITIONS:
                    log.info(f"🧮 POSITION CAP: rejecting entry for {symbol} — "
                             f"{len(active_trades)}/{MAX_POSITIONS} open "
                             f"[{', '.join(active_trades.keys())}]")
                    log_trade_event(symbol, action, "entry", "POS_CAP",
                                    f"{len(active_trades)}/{MAX_POSITIONS}")
                    return jsonify({"status": "rejected",
                                    "reason": f"position cap reached "
                                              f"({len(active_trades)}/{MAX_POSITIONS})"}), 200

                # ─── MARGIN GATE — skip unfundable entries locally ───
                # Avoids firing 2 doomed blocking POSTs (the serial pile
                # that drives gunicorn WORKER TIMEOUT) when the wallet is
                # already fully committed. Fail-open: None = don't block.
                if MARGIN_GATE_ENABLED and FIXED_MARGIN_INR > 0:
                    required_inr = FIXED_MARGIN_INR * WALLET_USAGE_PCT
                    avail_inr = fetch_available_inr()
                    if avail_inr is not None and avail_inr < required_inr + MARGIN_GATE_BUFFER_INR:
                        log.info(f"🚧 SKIP entry: {symbol} — free margin ₹{avail_inr:.2f} "
                                 f"< need ₹{required_inr:.2f} + ₹{MARGIN_GATE_BUFFER_INR:.0f} buffer")
                        log_trade_event(symbol, action, "entry", "SKIP",
                                        f"low margin ₹{avail_inr:.2f}<₹{required_inr:.2f}")
                        return jsonify({"status": "skipped", "reason": "insufficient free margin"}), 200

                quantity = calc_quantity(coin_price, leverage, symbol=symbol)
                if quantity <= 0:
                    log.error(f"❌ REJECT: {symbol} — qty=0")
                    log_trade_event(symbol, action, "entry", "REJECT", "qty=0")
                    return jsonify({"status": "rejected", "reason": "qty=0"}), 200

                log.info(f"🚀 ENTRY {action.upper()} {quantity} {symbol} ({leverage}x) | TP={tp_price} SL={sl_price}")
                result, quantity = place_order_step_aware(
                    pair=symbol, side=action, qty=quantity, price=coin_price,
                    leverage=leverage, margin_ccy=margin_ccy, label="entry"
                )

                if isinstance(result, dict) and result.get("status") == "error":
                    err = result.get("message", "")
                    log.error(f"❌ REJECT: {symbol} — {err}")
                    log_trade_event(symbol, action, "entry", "REJECT", err)
                    return jsonify({"status": "rejected", "reason": err}), 200

                order_id = result.get("id", "unknown") if isinstance(result, dict) else "unknown"
                filled_qty = float(result.get("total_quantity", quantity)) if isinstance(result, dict) else quantity
                set_active_trade(symbol, action, filled_qty, coin_price, order_id,
                                 tp_price=tp_price, sl_price=sl_price,
                                 leverage=leverage, margin_ccy=margin_ccy)
                governor_record(symbol)
                _avail_inr_cache["ts"] = 0.0  # margin just changed — force re-check on next entry
                log_trade_event(symbol, action, "entry", "FILLED", f"TP={tp_price} SL={sl_price}")

                # Place native SL on CoinDCX as safety net
                if sl_price:
                    place_native_sl(symbol, action, filled_qty, sl_price, leverage, margin_ccy)

                return jsonify({"status": "success", "order": result}), 200

            # ─── BOOK — Pine says TP hit, execute partial close ───
            elif alert_type == "book":
                if symbol not in active_trades:
                    log.info(f"⚠️ SKIP book: {symbol} not tracked")
                    log_trade_event(symbol, action, "book", "SKIP", "not tracked")
                    return jsonify({"status": "skipped"}), 200

                trade = active_trades[symbol]
                book_qty = round_down_quantity(trade["original_qty"] * book_pct, coin_price, symbol=symbol)
                book_qty = min(book_qty, trade["qty"])

                if book_qty <= 0:
                    log.info(f"⚠️ SKIP book: {symbol} — book qty too small")
                    return jsonify({"status": "skipped", "reason": "book qty too small"}), 200

                # Cancel old native SL (qty is changing)
                cancel_native_sl(symbol)

                close_side = "sell" if trade["side"] == "buy" else "buy"
                log.info(f"📦 BOOK #{trade['books_done']+1}: closing {book_qty} of {trade['qty']} {symbol}")

                result, book_qty = place_order_step_aware(
                    pair=symbol, side=close_side, qty=book_qty, price=coin_price,
                    leverage=trade.get("leverage", leverage),
                    margin_ccy=trade.get("margin_ccy", margin_ccy), label="book"
                )

                if isinstance(result, dict) and result.get("status") == "error":
                    err = result.get("message", "")
                    log.error(f"❌ Book failed: {symbol} — {err}")
                    log_trade_event(symbol, action, "book", "REJECT", err)
                    # Re-place old SL since book failed
                    if trade.get("sl_price"):
                        place_native_sl(symbol, trade["side"], trade["qty"], trade["sl_price"], leverage, margin_ccy)
                    return jsonify({"status": "rejected", "reason": err}), 200

                # Update tracked qty and TP/SL from Pine
                trade["qty"] -= book_qty
                # Snap to the symbol's qty step to absorb floating-point drift.
                # Without this, e.g. 0.013 - 0.004 = 0.008999999999999998 in Python,
                # which CoinDCX then rejects as not divisible by 0.001. The
                # step-aware retry rounds DOWN to 0.008, leaving 0.001 as a naked
                # orphan on the exchange. Rounding (not flooring) to the nearest
                # step undoes float error in both directions and lands us back on
                # the clean grid (0.008999... → 0.009).
                step = get_qty_step(symbol)
                if step and step > 0:
                    decimals = max(0, -math.floor(math.log10(step)))
                    trade["qty"] = round(round(trade["qty"] / step) * step, decimals)
                    if trade["qty"] < 0:
                        trade["qty"] = 0.0
                trade["books_done"] += 1
                if tp_price:
                    trade["tp_price"] = tp_price
                if sl_price:
                    trade["sl_price"] = sl_price
                _save_active_trades()

                # Record realized P&L for baseline tracking (partial book)
                baseline_record_realized_pnl(
                    symbol=symbol,
                    entry_price=trade["entry_price"],
                    exit_price=coin_price,
                    qty=book_qty,
                    side=trade["side"],
                    leverage=leverage
                )

                log.info(f"✅ Booked {book_qty} {symbol} — remaining: {trade['qty']:.4f} | new TP={tp_price} SL={sl_price}")
                log_trade_event(symbol, action, "book", "FILLED", f"book #{trade['books_done']}, remaining={trade['qty']:.4f}")

                # Re-place native SL with updated qty and new SL level
                if trade["qty"] > 0 and sl_price:
                    place_native_sl(symbol, trade["side"], trade["qty"], sl_price, leverage, margin_ccy)

                return jsonify({"status": "booked", "remaining_qty": trade["qty"]}), 200

            # ─── REVERSE — SL hit, close remaining + open opposite ──
            elif alert_type == "reverse":
                # Captured once, up front, before anything below can mutate
                # active_trades (clear_active_trade() removes this symbol's
                # entry partway through this branch). Everything new added by
                # this patch reads was_tracked instead of re-deriving it.
                was_tracked = symbol in active_trades

                # ─── SAME-SIDE GUARD — the flip already happened ──────────
                # A reverse means "SL hit, now hold <action>". If we already hold
                # <action> on this symbol, there is nothing to flip. Observed
                # INJ 2026-10-01 10:05:59: Pine's follow-up `entry` (SELL)
                # ARRIVED BEFORE its `reverse` (SELL) — webhook delivery is not
                # ordered. The entry opened the short; the reverse then closed
                # and reopened the SAME short 1s later: 2 wasted fills of fees,
                # and CoinDCX left the first leg's isolated margin attached, so
                # a 1×-size position carried 2× margin. No-op instead.
                if was_tracked and active_trades[symbol].get("side") == action:
                    held = active_trades[symbol]
                    mins = int((time.time() - float(held.get("entry_time", time.time()) or time.time())) // 60)
                    log.info(f"↩️ REVERSE to the side already held: {symbol} {action.upper()} "
                             f"(held {mins}m) — no-op, nothing to flip (entry likely arrived first)")
                    log_trade_event(symbol, action, "reverse", "SKIP", "already on target side")
                    return jsonify({"status": "skipped",
                                    "reason": f"reverse to {action} on {symbol} — already held"}), 200

                # ─── POSITION CAP on REVERSE ──────────────────────────
                # A reverse for a symbol we are NOT tracking is a net-new
                # position: there's nothing to close, so the opposite leg below
                # opens fresh. Without this guard a flip on a symbol whose
                # ENTRY was cap-rejected re-enters through the reverse door and
                # pushes us over the ceiling (observed: tracker hit 6/5 when a
                # cap-rejected FET fired a reverse). Gate it exactly like a
                # fresh entry. A reverse on a TRACKED symbol is a 1-for-1 flip
                # (net zero) and passes untouched. Inside _trade_lock, so the
                # count can't race. 0 = unlimited.
                if (MAX_POSITIONS > 0 and symbol not in active_trades
                        and len(active_trades) >= MAX_POSITIONS):
                    log.info(f"🧮 POSITION CAP (reverse): rejecting {symbol} — "
                             f"{len(active_trades)}/{MAX_POSITIONS} open, symbol "
                             f"untracked [{', '.join(active_trades.keys())}]")
                    log_trade_event(symbol, action, "reverse", "POS_CAP",
                                    f"{len(active_trades)}/{MAX_POSITIONS} untracked")
                    return jsonify({"status": "rejected",
                                    "reason": f"position cap reached "
                                              f"({len(active_trades)}/{MAX_POSITIONS}), "
                                              f"reverse on untracked {symbol}"}), 200

                cancel_native_sl(symbol)

                # Track whether we actually placed a close on the exchange. Only
                # if we did do we need to wait for the close to settle before
                # reopening. If the symbol wasn't tracked, there's nothing to
                # settle and we go straight to the reverse-entry below.
                close_was_placed = False
                if symbol in active_trades:
                    trade = active_trades[symbol]
                    close_side = "sell" if trade["side"] == "buy" else "buy"
                    close_qty = trade["qty"]

                    if close_qty > 0:
                        log.info(f"🔻 REVERSE close: {close_side.upper()} {close_qty} {symbol}")
                        close_result, close_qty = place_order_step_aware(
                            pair=symbol, side=close_side, qty=close_qty, price=coin_price,
                            leverage=trade.get("leverage", leverage),
                            margin_ccy=trade.get("margin_ccy", margin_ccy),
                            label="reverse_close"
                        )
                        close_was_placed = True
                        if isinstance(close_result, dict) and close_result.get("status") == "error":
                            err = close_result.get("message", "")
                            log.warning(f"⚠️ Reverse close failed (likely already closed): {err}")

                    # Record realized P&L for baseline tracking (full close on SL)
                    baseline_record_realized_pnl(
                        symbol=symbol,
                        entry_price=trade["entry_price"],
                        exit_price=coin_price,
                        qty=close_qty,
                        side=trade["side"],
                        leverage=leverage
                    )

                    clear_active_trade(symbol, "reverse — SL hit")
                    log_trade_event(symbol, close_side, "reverse_close", "FILLED", "Pine reverse")

                # ─── UNTRACKED GUARD — reverse is now a strict flip-only op ──
                # A reverse with nothing to flip (was_tracked=False) used to
                # fall through to the open logic below unconditionally once it
                # cleared the POSITION CAP check above — meaning any reverse
                # that had ROOM under the cap opened a fresh position anyway,
                # with none of "reverse"'s implied semantics (a real prior
                # entry, a real prior price). This bot's own design already
                # fires a plain `entry` webhook ~1 bar after every reverse
                # (Pine's "REVERSE ENTRY" block, original behavior, not new),
                # and that path already re-checks POSITION CAP and the
                # already-tracked skip on its own. So an untracked reverse no
                # longer needs to be the one that opens — it's a no-op, and
                # the follow-up entry webhook is the sole path back in for a
                # cap-rejected/untracked symbol. The POSITION CAP (reverse)
                # guard above is left in place as defense-in-depth.
                if not was_tracked:
                    log.info(f"↩️ REVERSE on untracked {symbol} — nothing to flip, "
                             f"no-op. Pine's follow-up entry webhook will open it "
                             f"if the position cap allows.")
                    log_trade_event(symbol, action, "reverse", "SKIP",
                                    "untracked — no position to flip")
                    return jsonify({"status": "skipped",
                                    "reason": f"reverse on untracked {symbol} — "
                                              f"no position to flip"}), 200

                # ─── POLL-CONFIRM-FLAT BEFORE REOPEN ──────────────────
                # Previous behavior: blind `time.sleep(1)` here, then reopen.
                # 1s wasn't enough during CoinDCX isolated-margin settlement
                # races — the reopen would lock fresh margin while the close's
                # margin-release was still in flight, leaving the surviving
                # position carrying margin from both legs (single position size,
                # double margin). Real incidents: INJ 2026-05-28, ZEC 2026-05-29,
                # HYPE 2026-05-29. See wait_for_symbol_flat() docstring for the
                # forensic detail.
                #
                # New behavior: actively poll the exchange until the symbol
                # reads flat (up to 4s, ~16 polls). If it's still open at the
                # timeout, ABORT the reopen — the bot stays flat and Pine's
                # next entry signal will re-enter cleanly. Better one missed
                # reverse than a stuck double-margin position.
                #
                # If we never placed a close (symbol wasn't tracked), skip the
                # wait entirely — there's nothing to settle.
                if close_was_placed:
                    flat = wait_for_symbol_flat(symbol, timeout=4.0, poll_interval=0.25)
                    if flat is False:
                        log.error(f"❌ ABORT reverse reopen for {symbol} — exchange still "
                                  f"shows position open after 4s. Reopening now would "
                                  f"double-lock margin (real-incident pattern). Staying flat; "
                                  f"next Pine signal will re-enter cleanly.")
                        log_trade_event(symbol, action, "reverse_entry", "ABORT",
                                        "exchange close did not settle within 4s")
                        return jsonify({"status": "aborted",
                                        "reason": f"close on {symbol} did not settle within 4s"}), 200
                    # flat is True (verified flat) or None (API blip mid-poll).
                    # On None we've already waited up to 4s polling — strictly
                    # more conservative than the old blind 1s sleep — so proceed.

                # GOVERNOR — same rule as a flip: closed, not reopened.
                gov_why = governor_block(symbol, action, "reverse_entry")
                if gov_why:
                    return jsonify({"status": "closed",
                                    "reason": f"{gov_why} — old trade closed, staying flat"}), 200

                quantity = calc_quantity(coin_price, leverage, symbol=symbol)
                if quantity <= 0:
                    log.error(f"❌ REJECT reverse entry: {symbol} — qty=0")
                    return jsonify({"status": "rejected", "reason": "reverse entry qty=0"}), 200

                log.info(f"🔄 REVERSE entry: {action.upper()} {quantity} {symbol} | TP={tp_price} SL={sl_price}")
                result, quantity = place_order_step_aware(
                    pair=symbol, side=action, qty=quantity, price=coin_price,
                    leverage=leverage, margin_ccy=margin_ccy, label="reverse_entry"
                )

                if isinstance(result, dict) and result.get("status") == "error":
                    err = result.get("message", "")
                    log.error(f"❌ Reverse entry failed: {err}")
                    log_trade_event(symbol, action, "reverse_entry", "REJECT", err)
                    return jsonify({"status": "rejected", "reason": err}), 200

                order_id = result.get("id", "unknown") if isinstance(result, dict) else "unknown"
                filled_qty = float(result.get("total_quantity", quantity)) if isinstance(result, dict) else quantity
                set_active_trade(symbol, action, filled_qty, coin_price, order_id,
                                 tp_price=tp_price, sl_price=sl_price,
                                 leverage=leverage, margin_ccy=margin_ccy)
                governor_record(symbol)
                log_trade_event(symbol, action, "reverse_entry", "FILLED", f"TP={tp_price} SL={sl_price}")

                if sl_price:
                    place_native_sl(symbol, action, filled_qty, sl_price, leverage, margin_ccy)

                return jsonify({"status": "reversed", "order": result}), 200

            # ─── CLOSE — kill switch / SL-wait close-only ─────────
            elif alert_type == "close":
                reason = data.get("reason", "unknown")
                ret_pct = data.get("return_pct", "?")
                # Distinguish SL-wait from kill switch in logs
                if reason == "sl_wait":
                    log.info(f"⏳ SL-WAIT close: {symbol}")
                    # Only arm lockout if we actually held this position. Pine emits
                    # sl_wait for every SL on every watched symbol, but the lockout
                    # is only meaningful for positions the server was tracking —
                    # otherwise we'd block the next legitimate fresh entry on a
                    # symbol we never had a position on in the first place.
                    if symbol in active_trades:
                        mark_sl_lockout(symbol, reason="Pine sl_wait close on tracked position")
                    else:
                        log.info(f"⏳ SL-WAIT for {symbol} ignored for lockout — not in active_trades")
                elif reason == "tp_hit":
                    log.info(f"✓ TP HIT: {symbol} — return={ret_pct}%")
                elif reason == "sl_hit":
                    log.info(f"✗ SL HIT: {symbol} — return={ret_pct}%")
                elif reason == "timer_expired":
                    log.info(f"⏱ TIMER EXIT: {symbol} — return={ret_pct}%")
                elif reason == "kill_switch":
                    log.info(f"☠️ KILL SWITCH: {symbol} — return={ret_pct}%")
                else:
                    log.info(f"☠️ CLOSE ({reason}): {symbol} — return={ret_pct}%")

                cancel_native_sl(symbol)

                if symbol in active_trades:
                    trade = active_trades[symbol]
                    close_qty = trade["qty"]
                    close_side = "sell" if trade["side"] == "buy" else "buy"

                    # ─── REDUCE-ONLY CLAMP ────────────────────────
                    # This branch fires on EXTERNAL timing (a Pine gate-block
                    # close, an operator kill, an sl_wait) rather than off a
                    # poll that just saw the position — so it is the path most
                    # likely to be acting on a stale tracker. Without the clamp
                    # a close against a phantom opens a reverse position.
                    if close_qty > 0:
                        close_qty, already_flat = clamp_close_qty(
                            symbol, close_qty, label=f"close_{reason}")
                        if already_flat:
                            # Do NOT record baseline P&L here: whatever closed
                            # this position (ladder, manual, liquidation) either
                            # already accounted for it or never did. Recording
                            # again would double-count. The ladder's own closes
                            # don't touch the baseline either — stay consistent.
                            clear_active_trade(symbol, f"{reason} — already flat on exchange")
                            log_trade_event(symbol, close_side, "close", "SKIP",
                                            f"reason={reason}, already flat")
                            return jsonify({"status": "closed", "symbol": symbol,
                                            "reason": reason,
                                            "detail": "already flat on exchange"}), 200

                    if close_qty > 0:
                        reason_label = {
                            "sl_wait": "SL-WAIT",
                            "tp_hit": "TP",
                            "sl_hit": "SL",
                            "timer_expired": "TIMER",
                            "kill_switch": "KILL",
                            "gate_block": "GATE-BLOCK",
                        }.get(reason, reason.upper())
                        log.info(f"🔻 {reason_label} close: "
                                 f"{close_side.upper()} {close_qty} {symbol}")
                        result, close_qty = place_order_step_aware(
                            pair=symbol, side=close_side, qty=close_qty, price=coin_price,
                            leverage=trade.get("leverage", leverage),
                            margin_ccy=trade.get("margin_ccy", margin_ccy),
                            label=f"close_{reason}"
                        )
                        if isinstance(result, dict) and result.get("status") == "error":
                            log.warning(f"⚠️ Close may have failed: {result.get('message','')}")

                    # Record realized P&L for baseline tracking
                    baseline_record_realized_pnl(
                        symbol=symbol,
                        entry_price=trade["entry_price"],
                        exit_price=coin_price,
                        qty=close_qty,
                        side=trade["side"],
                        leverage=leverage
                    )

                    clear_active_trade(symbol, f"{reason}")
                    log_trade_event(symbol, close_side,
                                    reason if reason in ("sl_wait", "tp_hit", "sl_hit", "timer_expired", "kill_switch") else "close",
                                    "FILLED",
                                    f"reason={reason}")
                else:
                    log.info(f"⚠️ Close for {symbol} but not tracked — no action needed")
                    log_trade_event(symbol, action,
                                    reason if reason in ("sl_wait", "tp_hit", "sl_hit", "timer_expired", "kill_switch") else "close",
                                    "SKIP", "not tracked")

                return jsonify({"status": "closed", "symbol": symbol, "reason": reason}), 200

            else:
                return jsonify({"status": "unknown_type", "type": alert_type}), 200

    except Exception as e:
        log.error(f"❌ Error: {e}", exc_info=True)
        return jsonify({"error": str(e)}), 200


# ═══════════════════════════════════════════════════════════
#  UTILITY ENDPOINTS
# ═══════════════════════════════════════════════════════════
@app.route("/status", methods=["GET"])
def status():
    # AUTH REQUIRED: /status returns the full active_trades book (symbols, sizes,
    # entries, and exact SL levels) plus risk config. On a public URL that's a
    # stop-hunting surface, so it's gated. Pass ?secret= or the X-Auth-Secret header.
    if not _secret_ok(_request_secret()):
        return jsonify({"status": "error", "reason": "invalid or missing secret"}), 403
    pnl, margin, pct = compute_net_roe()
    pct_str = f"{pct:.2f}" if pct is not None else "unavailable"
    _check_and_reset_daily_counter()  # ensure counter reflects current IST date
    return jsonify({
        "active_trades": active_trades,
        "native_sl_orders": native_sl_orders,
        "positions": len(active_trades),
        "max_positions": {
            "cap": MAX_POSITIONS,
            "open": len(active_trades),
            "at_cap": (MAX_POSITIONS > 0 and len(active_trades) >= MAX_POSITIONS),
        },
        "reverse_signals": {
            "enabled": REVERSE_SIGNALS,
            "reversed_since_boot": _reversed_count,
        },
        "governor": {
            "enabled": _gov_on(),
            "max_entries": GOVERNOR_MAX_ENTRIES,
            "window_hours": GOVERNOR_WINDOW_HOURS,
            "blocked_since_boot": _gov_blocked,
            "symbols": {
                s_: {"entries": len(_gov_recent(s_)), "next_slot_sec": _gov_next_slot_sec(s_)}
                for s_ in list(_gov_entries) if _gov_recent(s_)
            },
        },
        "phantom_clear": {
            "after_sec": PHANTOM_CLEAR_SEC,
            "cleared_since_boot": _phantom_clears,
        },
        "server_exits": {
            "enabled": SERVER_EXITS_ENABLED,
            "phase": "full_ladder" if EXIT_MODE == "ladder" else "single_tp",
            "exit_mode": EXIT_MODE,
            "tp_pct": TP_PCT,
            "mark_source": "rt_feed",
            "verbose": LADDER_VERBOSE,
            "sl_pct": SL_PCT,
            "tp_step_pct": TP_STEP_PCT,
            "book_pct": BOOK_PCT,
            "max_books": MAX_BOOKS,
            "poll_sec": EXIT_POLL_SEC,
            "closes_total": _server_exit_closes,
            "last_check_at": _server_exit_last_check_at,
            "last_error": _server_exit_last_error,
        },
        "profit_lock": {
            "enabled": PROFIT_LOCK_ENABLED,
            "threshold_pct": PROFIT_LOCK_PCT,
            "current_net_pct": pct_str,
            "net_pnl_inr": round(pnl, 2) if pnl is not None else None,
            "total_margin_inr": round(margin, 2) if margin is not None else None,
            "in_cooldown": in_profit_lock_cooldown(),
            "cooldown_remaining_sec": cooldown_remaining_sec(),
        },
        "loss_lock": {
            "enabled": LOSS_LOCK_ENABLED,
            "threshold_pct": -LOSS_LOCK_PCT,
            "current_net_pct": pct_str,
            "in_cooldown": in_loss_lock_cooldown(),
            "cooldown_remaining_sec": loss_cooldown_remaining_sec(),
        },
        "max_hold": {
            "enabled": MAX_HOLD_ENABLED,
            "cap_sec": MAX_HOLD_SEC,
            "cap_hours": round(MAX_HOLD_SEC / 3600, 2) if MAX_HOLD_SEC > 0 else 0,
            "poll_sec": MAX_HOLD_POLL_SEC,
            "closes_total": _max_hold_closes,
            "last_check_at": _max_hold_last_check_at,
            "last_error": _max_hold_last_error,
            "open_ages": {
                s_: {
                    "held_sec": round(time.time() - float(t_.get("entry_time", 0) or 0), 1),
                    "held_hours": round((time.time() - float(t_.get("entry_time", 0) or 0)) / 3600, 2),
                    "closes_in_sec": (
                        round(MAX_HOLD_SEC - (time.time() - float(t_.get("entry_time", 0) or 0)), 1)
                        if MAX_HOLD_SEC > 0 else None
                    ),
                }
                for s_, t_ in list(active_trades.items())
                if float(t_.get("entry_time", 0) or 0) > 0
            },
        },
        "daily_pnl": {
            "enabled": DAILY_PNL_ENABLED,
            "basis": DAILY_PNL_BASIS,
            "target_inr": DAILY_PNL_TARGET_INR,
            "stop_inr": DAILY_PNL_STOP_INR,
            "ist_date": str(_dpnl_date) if _dpnl_date else None,
            "baseline_inr": round(_dpnl_baseline, 2) if _dpnl_baseline is not None else None,
            "current_value_inr": round(_dpnl_last_value, 2) if _dpnl_last_value is not None else None,
            "pnl_today_inr": round(_dpnl_last_pnl, 2) if _dpnl_last_pnl is not None else None,
            "peak_pnl_inr": round(_dpnl_peak_pnl, 2) if _dpnl_peak_pnl is not None else None,
            "trough_pnl_inr": round(_dpnl_trough_pnl, 2) if _dpnl_trough_pnl is not None else None,
            "remaining_to_target_inr": (
                None if (_dpnl_last_pnl is None or DAILY_PNL_TARGET_INR <= 0)
                else round(DAILY_PNL_TARGET_INR - _dpnl_last_pnl, 2)
            ),
            "hit": _dpnl_hit,
            "hit_at": _dpnl_hit_at,
            "hit_reason": _dpnl_hit_reason,
            "close_on_hit": DAILY_PNL_CLOSE_ON_HIT,
            "poll_sec": DAILY_PNL_POLL_SEC,
            "last_check_at": _dpnl_last_check_at,
            "last_error": _dpnl_last_error,
        },
        "daily_cap": {
            "enabled": DAILY_CAP_ENABLED,
            "cap_pct": DAILY_CAP_PCT,
            "cumulative_locked_pct": round(_daily_locked_pct_sum, 2),
            "lock_count_today": _daily_lock_count,
            "is_paused": _daily_paused,
            "ist_date": str(_daily_counter_date) if _daily_counter_date else None,
            "ist_now": datetime.now(IST_TZ).isoformat(),
        },
        "streak_pause": {
            "enabled": STREAK_PAUSE_ENABLED,
            "count_required": STREAK_PAUSE_COUNT,
            "pause_sec": STREAK_PAUSE_SEC,
            "current_count": _streak_profit_lock_count,
            "is_paused": in_streak_pause(),
            "pause_remaining_sec": streak_pause_remaining_sec(),
            "last_lock_at": _streak_last_lock_at,
        },
        "daily_flatten": {
            "enabled": DAILY_FLATTEN_ENABLED,
            "time_ist": DAILY_FLATTEN_TIME,
            "next_fire_ist": _flatten_next_fire_ist(),
            "cooldown_sec": DAILY_FLATTEN_COOLDOWN_SEC,
            "grace_sec": DAILY_FLATTEN_GRACE_SEC,
            "in_cooldown": in_flatten_cooldown(),
            "cooldown_remaining_sec": flatten_cooldown_remaining_sec(),
            "last_date": _flatten_last_date,
            "last_result": _flatten_last_result,
            "last_at": _flatten_last_at,
            "last_closed": _flatten_last_closed,
            "fires_since_boot": _flatten_count,
            "last_error": _flatten_last_error,
        },
        "flip_guard": {
            "fresh_grace_sec": FLIP_FRESH_GRACE_SEC,
            "fresh_skips": _flip_guard_stats["fresh_skips"],
            "readopted": _flip_guard_stats["readopted"],
        },
        "flat_only": {
            "supported": True,
            "setup_check": FLAT_ONLY_SETUP_CHECK,
            "skips_held": _flat_only_skips["held"],
            "skips_stale_setup": _flat_only_skips["stale_setup"],
            "last_exit_age_sec": {
                s_: round(time.time() - ts_, 1)
                for s_, ts_ in list(_symbol_last_exit.items())
            },
        },
        "time": datetime.now().isoformat()
    })

@app.route("/governor/reset", methods=["POST", "GET"])
def governor_reset():
    """Give a symbol its entries back. ?symbol=B-X_USDT for one, no symbol = all.
    Requires the secret. Places no orders."""
    if not _secret_ok(_request_secret()):
        return jsonify({"error": "unauthorized"}), 401
    symbol = request.args.get("symbol")
    with _trade_lock:
        cleared = [s_ for s_ in list(_gov_entries) if not symbol or s_ == symbol]
        for s_ in cleared:
            _gov_entries.pop(s_, None)
        _gov_save()
    log.info(f"🚦 GOVERNOR reset: {cleared}")
    return jsonify({"status": "ok", "cleared": cleared}), 200


@app.route("/profit-lock/check", methods=["GET"])
def profit_lock_check():
    """Force a manual profit-lock check; does NOT trigger close unless threshold met."""
    pnl, margin, pct = compute_net_roe()
    # Per-symbol price diagnostics
    price_sources = {}
    now = time.time()
    for sym, trade in active_trades.items():
        lkp = trade.get("last_known_price")
        lkp_time = trade.get("last_known_price_time", 0)
        age = int(now - lkp_time) if lkp_time else None
        cached = _ticker_cache.get(sym)
        price_sources[sym] = {
            "webhook_price": lkp,
            "webhook_price_age_sec": age,
            "public_endpoint_cache": cached[0] if cached else None,
            "using": (
                "webhook" if (lkp and age is not None and age < 600)
                else ("public_endpoint" if cached else "none/fallback_to_entry")
            ),
        }
    return jsonify({
        "net_pnl_inr": pnl,
        "total_margin_inr": margin,
        "net_pct": pct,
        "threshold_pct": PROFIT_LOCK_PCT,
        "would_trigger": (pct is not None and pct >= PROFIT_LOCK_PCT),
        "in_cooldown": in_profit_lock_cooldown(),
        "cooldown_remaining_sec": cooldown_remaining_sec(),
        "price_sources": price_sources,
    })

@app.route("/profit-lock/force", methods=["POST", "GET"])
def profit_lock_force():
    """Manually trigger close-all-and-lock (for emergencies / testing).
    Requires ?secret=... matching WEBHOOK_SECRET.
    Computes current net% and contributes it to the daily cap counter."""
    if not _secret_ok(_request_secret()):
        return jsonify({"error": "unauthorized"}), 401
    if not active_trades:
        return jsonify({"status": "no_positions", "active": 0})
    count = len(active_trades)
    pnl, margin, pct = compute_net_roe()
    # If net% can't be computed, default to 0 — manual force shouldn't trip cap
    close_all_positions(
        trigger_reason="manual force",
        trigger_pct=(pct if pct is not None else 0.0)
    )
    return jsonify({"status": "locked", "closed": count,
                    "trigger_pct": pct,
                    "cooldown_remaining_sec": cooldown_remaining_sec(),
                    "daily_cumulative_pct": _daily_locked_pct_sum,
                    "daily_paused": _daily_paused})

@app.route("/loss-lock/check", methods=["GET"])
def loss_lock_check():
    """Force a manual loss-lock check; does NOT trigger close unless threshold met.
    Read-only diagnostic — mirrors /profit-lock/check on the negative side."""
    pnl, margin, pct = compute_net_roe()
    return jsonify({
        "enabled": LOSS_LOCK_ENABLED,
        "net_pnl_inr": pnl,
        "total_margin_inr": margin,
        "net_pct": pct,
        "threshold_pct": -LOSS_LOCK_PCT,
        "would_trigger": (pct is not None and pct <= -LOSS_LOCK_PCT),
        "in_cooldown": in_loss_lock_cooldown(),
        "cooldown_remaining_sec": loss_cooldown_remaining_sec(),
    })

@app.route("/loss-lock/force", methods=["POST", "GET"])
def loss_lock_force():
    """Manually trigger close-all-and-loss-lock (for emergencies / testing).
    Requires ?secret=... matching WEBHOOK_SECRET. Does NOT bump the daily-cap
    counter (consistent with the auto loss-lock — daily cap is profit-only)."""
    if not _secret_ok(_request_secret()):
        return jsonify({"error": "unauthorized"}), 401
    if not active_trades:
        return jsonify({"status": "no_positions", "active": 0})
    count = len(active_trades)
    pnl, margin, pct = compute_net_roe()
    close_all_positions(
        trigger_reason="manual force (loss-lock)",
        trigger_pct=None,
        lock_type="loss"
    )
    return jsonify({"status": "locked", "closed": count,
                    "trigger_pct": pct,
                    "cooldown_remaining_sec": loss_cooldown_remaining_sec()})

# ═══════════════════════════════════════════════════════════
#  DAILY P&L ENDPOINTS (INR)
# ═══════════════════════════════════════════════════════════
@app.route("/daily-pnl/status", methods=["GET"])
def daily_pnl_status():
    """Read-only view of today's rupee P&L against the IST-midnight baseline."""
    if not _secret_ok(_request_secret()):
        return jsonify({"error": "unauthorized"}), 401
    return jsonify({
        "enabled": DAILY_PNL_ENABLED,
        "basis": DAILY_PNL_BASIS,
        "ist_date": str(_dpnl_date) if _dpnl_date else None,
        "ist_now": datetime.now(IST_TZ).isoformat(),
        "baseline_inr": _dpnl_baseline,
        "current_value_inr": _dpnl_last_value,
        "pnl_today_inr": _dpnl_last_pnl,
        "peak_pnl_inr": _dpnl_peak_pnl,
        "trough_pnl_inr": _dpnl_trough_pnl,
        "target_inr": DAILY_PNL_TARGET_INR,
        "stop_inr": DAILY_PNL_STOP_INR,
        "remaining_to_target_inr": (
            None if (_dpnl_last_pnl is None or DAILY_PNL_TARGET_INR <= 0)
            else round(DAILY_PNL_TARGET_INR - _dpnl_last_pnl, 2)
        ),
        "hit": _dpnl_hit,
        "hit_at": _dpnl_hit_at,
        "hit_reason": _dpnl_hit_reason,
        "close_on_hit": DAILY_PNL_CLOSE_ON_HIT,
        "poll_sec": DAILY_PNL_POLL_SEC,
        "last_check_at": _dpnl_last_check_at,
        "last_error": _dpnl_last_error,
    }), 200


@app.route("/daily-pnl/set", methods=["POST", "GET"])
def daily_pnl_set():
    """Change today's rupee target and/or stop without a redeploy.
    ?target=8000 and/or ?stop=-4000 . Raising the target above the current
    P&L clears the trip flag so trading resumes."""
    global DAILY_PNL_TARGET_INR, DAILY_PNL_STOP_INR, _dpnl_hit, _dpnl_hit_at, _dpnl_hit_reason
    if not _secret_ok(_request_secret()):
        return jsonify({"error": "unauthorized"}), 401
    old_t, old_s = DAILY_PNL_TARGET_INR, DAILY_PNL_STOP_INR
    raw_t = request.args.get("target")
    raw_s = request.args.get("stop")
    if raw_t is None and raw_s is None:
        return jsonify({"error": "pass ?target=N and/or ?stop=-N"}), 400
    try:
        if raw_t is not None:
            DAILY_PNL_TARGET_INR = float(raw_t)
        if raw_s is not None:
            DAILY_PNL_STOP_INR = float(raw_s)
    except ValueError:
        return jsonify({"error": "target/stop must be numeric"}), 400
    if DAILY_PNL_STOP_INR > 0:
        DAILY_PNL_STOP_INR = old_s
        return jsonify({"error": "stop must be negative (or 0 to disable)"}), 400
    cleared = False
    if _dpnl_hit and _dpnl_last_pnl is not None:
        above_t = DAILY_PNL_TARGET_INR <= 0 or _dpnl_last_pnl < DAILY_PNL_TARGET_INR
        above_s = DAILY_PNL_STOP_INR >= 0 or _dpnl_last_pnl > DAILY_PNL_STOP_INR
        if above_t and above_s:
            _dpnl_hit, _dpnl_hit_at, _dpnl_hit_reason = False, None, None
            cleared = True
            save_daily_pnl_state()
    log.info(f"💰 DAILY P&L SET: target ₹{old_t}→₹{DAILY_PNL_TARGET_INR}, "
             f"stop ₹{old_s}→₹{DAILY_PNL_STOP_INR}, trip_cleared={cleared}")
    return jsonify({"status": "ok", "target_inr": DAILY_PNL_TARGET_INR,
                    "stop_inr": DAILY_PNL_STOP_INR, "trip_cleared": cleared,
                    "pnl_today_inr": _dpnl_last_pnl}), 200


@app.route("/daily-pnl/rebaseline", methods=["POST", "GET"])
def daily_pnl_rebaseline():
    """Re-anchor today's baseline to the CURRENT account value. Use after a
    deposit or withdrawal — a transfer is indistinguishable from P&L in a
    value delta, so today's number is wrong until you do this. Also clears
    the trip flag."""
    global _dpnl_baseline, _dpnl_date, _dpnl_hit, _dpnl_hit_at, _dpnl_hit_reason
    global _dpnl_peak_pnl, _dpnl_trough_pnl, _dpnl_last_pnl
    if not _secret_ok(_request_secret()):
        return jsonify({"error": "unauthorized"}), 401
    value, wallet, unreal = _dpnl_read_value()
    if value is None:
        return jsonify({"error": "account value fetch failed — try again"}), 503
    old = _dpnl_baseline
    _dpnl_date       = _current_ist_date()
    _dpnl_baseline   = value
    _dpnl_last_pnl   = 0.0
    _dpnl_peak_pnl   = 0.0
    _dpnl_trough_pnl = 0.0
    _dpnl_hit, _dpnl_hit_at, _dpnl_hit_reason = False, None, None
    save_daily_pnl_state()
    log.warning(f"📆 DAILY P&L REBASELINE: ₹{old} → ₹{value:.2f} "
                f"(operator-initiated; today's P&L restarts from zero)")
    return jsonify({"status": "ok", "old_baseline_inr": old,
                    "new_baseline_inr": round(value, 2),
                    "wallet_inr": wallet, "unrealized_inr": unreal,
                    "ist_date": str(_dpnl_date)}), 200


@app.route("/daily-pnl/reset", methods=["POST", "GET"])
def daily_pnl_reset():
    """Clear the trip flag and resume trading today WITHOUT moving the
    baseline. The day's P&L keeps accumulating from the same anchor, so if
    you are still above target it will trip again on the next poll — raise
    the target with /daily-pnl/set if that is not what you want."""
    global _dpnl_hit, _dpnl_hit_at, _dpnl_hit_reason
    if not _secret_ok(_request_secret()):
        return jsonify({"error": "unauthorized"}), 401
    was, reason = _dpnl_hit, _dpnl_hit_reason
    _dpnl_hit, _dpnl_hit_at, _dpnl_hit_reason = False, None, None
    save_daily_pnl_state()
    log.info(f"💰 DAILY P&L trip manually cleared (was_hit={was}, reason={reason})")
    return jsonify({"status": "reset", "was_hit": was, "previous_reason": reason,
                    "pnl_today_inr": _dpnl_last_pnl,
                    "note": "baseline unchanged — will re-trip if still past target"}), 200


@app.route("/daily-cap/reset", methods=["POST", "GET"])
def daily_cap_reset():
    """Manually unpause the daily cap and reset the cumulative counter to 0.
    Useful when you want to start a new cycle without waiting for IST midnight.
    Requires ?secret=... matching WEBHOOK_SECRET.
    Does NOT clear active_trades or affect the profit-lock cooldown."""
    global _daily_locked_pct_sum, _daily_lock_count, _daily_paused, _daily_counter_date
    if not _secret_ok(_request_secret()):
        return jsonify({"error": "unauthorized"}), 401
    prev_sum = _daily_locked_pct_sum
    prev_count = _daily_lock_count
    prev_paused = _daily_paused
    _daily_locked_pct_sum = 0.0
    _daily_lock_count = 0
    _daily_paused = False
    _daily_counter_date = _current_ist_date()
    log.info(f"🔄 Daily cap manually reset by operator "
             f"(was: locks={prev_count}, sum={prev_sum:.2f}%, paused={prev_paused})")
    return jsonify({
        "status": "reset",
        "previous": {
            "lock_count": prev_count,
            "cumulative_pct": round(prev_sum, 2),
            "was_paused": prev_paused,
        },
        "current": {
            "lock_count": 0,
            "cumulative_pct": 0.0,
            "is_paused": False,
            "ist_date": str(_daily_counter_date),
        }
    })

@app.route("/daily-cap/check", methods=["GET"])
def daily_cap_check():
    """Read-only view of daily cap state."""
    _check_and_reset_daily_counter()
    return jsonify({
        "enabled": DAILY_CAP_ENABLED,
        "cap_pct": DAILY_CAP_PCT,
        "cumulative_locked_pct": round(_daily_locked_pct_sum, 2),
        "remaining_pct": round(max(0, DAILY_CAP_PCT - _daily_locked_pct_sum), 2),
        "lock_count_today": _daily_lock_count,
        "is_paused": _daily_paused,
        "ist_date": str(_daily_counter_date) if _daily_counter_date else None,
        "ist_now": datetime.now(IST_TZ).isoformat(),
    })


# ═══════════════════════════════════════════════════════════
#  STREAK PAUSE ENDPOINTS
# ═══════════════════════════════════════════════════════════
@app.route("/streak-pause/status", methods=["GET"])
def streak_pause_status():
    """Read-only view of consecutive-profit-lock streak state.
    No auth required. Use this to verify the counter is where you expect
    or to check how much time is left on an active pause."""
    return jsonify({
        "enabled": STREAK_PAUSE_ENABLED,
        "count_required": STREAK_PAUSE_COUNT,
        "pause_sec": STREAK_PAUSE_SEC,
        "current_count": _streak_profit_lock_count,
        "is_paused": in_streak_pause(),
        "pause_remaining_sec": streak_pause_remaining_sec(),
        "last_lock_at": _streak_last_lock_at,
        "history_count": len(_streak_history),
        "history_recent": _streak_history[-10:],
    }), 200


@app.route("/streak-pause/reset", methods=["POST", "GET"])
def streak_pause_reset():
    """Manually clear the streak pause and reset the counter to 0.
    Useful for unpausing without waiting for the 1-hour timer.
    Does NOT affect active_trades, profit-lock cooldown, or daily cap.
    Requires ?secret=... matching WEBHOOK_SECRET."""
    global _streak_profit_lock_count, _streak_pause_until
    if not _secret_ok(_request_secret()):
        return jsonify({"error": "unauthorized"}), 401
    prev_count = _streak_profit_lock_count
    prev_paused = in_streak_pause()
    prev_remaining = streak_pause_remaining_sec()
    _streak_profit_lock_count = 0
    _streak_pause_until = 0.0
    _streak_history.append({
        "ts": datetime.now(timezone.utc).isoformat(),
        "event": "manual_reset",
        "previous_count": prev_count,
    })
    save_streak_state()
    log.info(f"🔄 Streak manually reset by operator "
             f"(was: count={prev_count}, paused={prev_paused}, "
             f"remaining={prev_remaining}s)")
    return jsonify({
        "status": "reset",
        "previous": {
            "count": prev_count,
            "was_paused": prev_paused,
            "remaining_sec": prev_remaining,
        },
        "current": {
            "count": 0,
            "is_paused": False,
        }
    })

@app.route("/stats", methods=["GET"])
def stats():
    filled = [e for e in trade_log if e["result"] == "FILLED"]
    skipped = [e for e in trade_log if e["result"] == "SKIP"]
    rejected = [e for e in trade_log if e["result"] == "REJECT"]
    return jsonify({
        "active_trades": active_trades,
        "positions": len(active_trades),
        "summary": {"filled": len(filled), "skipped": len(skipped), "rejected": len(rejected)},
        "recent_events": list(reversed(trade_log[-20:])),
        "time": datetime.now().isoformat()
    })

@app.route("/clear-lock", methods=["POST"])
def clear_lock():
    """Clear bot's tracking for a single symbol. POST only — GET is intentionally
    rejected because browsers re-fire GET requests on tab reloads, bookmarks, and
    history restoration, which previously caused silent mass-clears. The symbol
    parameter is required; clearing all symbols at once is no longer supported
    via this endpoint (it used to also cancel every native SL on CoinDCX as a
    side effect, leaving positions naked). To reset everything, hit this endpoint
    once per symbol explicitly."""
    symbol = request.args.get("symbol") or (request.get_json(silent=True) or {}).get("symbol")
    if not symbol:
        return jsonify({
            "status": "error",
            "reason": "symbol required — pass ?symbol=B-XYZ_USDT. Mass-clear is no longer supported."
        }), 400
    was_tracked = symbol in active_trades
    clear_active_trade(symbol, "manual clear via /clear-lock")
    log.info(f"🧹 /clear-lock invoked for {symbol} (was_tracked={was_tracked})")
    return jsonify({"status": "ok", "cleared": symbol, "was_tracked": was_tracked})


@app.route("/clear-tracking", methods=["GET", "POST"])
def clear_tracking():
    """URL-friendly version of clear-lock for use from phone bookmarks.
    Accepts GET (so it works from any browser address bar) but is hardened in
    four ways to make accidental tab-reloads safe:
      1. Requires ?secret= matching WEBHOOK_SECRET — random URL discovery fails
      2. Requires ?symbol= — never mass-clears, only ever affects one symbol
      3. Idempotent — re-firing on an already-cleared symbol is a no-op
      4. By default does NOT cancel native SL on CoinDCX (the dangerous side
         effect that left positions naked). Pass ?cancel_sl=true to opt in.

    Example URL (bookmarkable on phone):
      https://your-app.up.railway.app/clear-tracking?secret=YOUR_SECRET&symbol=B-ORDI_USDT

    Tab-reload damage scope: at worst, ONE symbol's bot tracking is cleared.
    Native SL on CoinDCX continues to protect the position. The bot will pick
    up the symbol again on the next Pine entry alert."""
    if not _secret_ok(_request_secret()):
        return jsonify({"status": "error", "reason": "invalid or missing secret"}), 403
    symbol = request.args.get("symbol")
    if not symbol:
        return jsonify({"status": "error", "reason": "symbol required (e.g. ?symbol=B-ORDI_USDT)"}), 400

    was_tracked = symbol in active_trades
    cancel_sl = request.args.get("cancel_sl", "").lower() == "true"

    if was_tracked:
        active_trades.pop(symbol, None)
        _save_active_trades()
        if cancel_sl:
            cancel_native_sl(symbol)
            log.info(f"🧹 /clear-tracking: {symbol} — cleared tracking + canceled native SL")
        else:
            log.info(f"🧹 /clear-tracking: {symbol} — cleared tracking only (native SL preserved)")
    else:
        log.info(f"🧹 /clear-tracking: {symbol} — no-op (not currently tracked)")

    return jsonify({
        "status": "ok",
        "symbol": symbol,
        "was_tracked": was_tracked,
        "sl_canceled": cancel_sl and was_tracked
    })


@app.route("/reconcile", methods=["GET", "POST"])
def reconcile_endpoint():
    """Manually prune phantom positions (tracked-but-flat-on-CoinDCX) from
    active_trades. Same logic the profit/loss-lock workers run each cycle.
    Places NO orders — only removes stale tracking entries. Requires
    ?secret=... matching WEBHOOK_SECRET.

    Use when /status shows more positions than CoinDCX actually has, or when
    the net% in logs disagrees with the exchange. Returns what was pruned and
    the resulting tracked set.

    Bookmarkable:
      https://your-app.up.railway.app/reconcile?secret=YOUR_SECRET"""
    if not _secret_ok(_request_secret()):
        return jsonify({"error": "unauthorized"}), 401
    before = list(active_trades.keys())
    real = fetch_real_positions_map()
    if real is None:
        return jsonify({
            "status": "skipped",
            "reason": "positions fetch failed — no pruning done (safe)",
            "tracked": before,
        }), 200
    pruned = reconcile_active_trades(context="manual")
    return jsonify({
        "status": "ok",
        "pruned": pruned or [],
        "pruned_count": len(pruned or []),
        "tracked_before": before,
        "tracked_after": list(active_trades.keys()),
        "exchange_open": sorted(real.keys()),
    }), 200
@app.route("/sl-lockout/status", methods=["GET"])
def sl_lockout_status():
    """Returns currently locked symbols with remaining seconds.
    No auth required (read-only, no sensitive info)."""
    now = time.time()
    locked = {}
    for sym, until in list(_sl_lockout.items()):
        remaining = int(until - now)
        if remaining > 0:
            locked[sym] = remaining
        else:
            _sl_lockout.pop(sym, None)
    return jsonify({
        "enabled": SL_LOCKOUT_ENABLED,
        "duration_sec": SL_LOCKOUT_SEC,
        "check_interval_sec": SL_LOCKOUT_CHECK_SEC,
        "locked_count": len(locked),
        "locked": locked,
    }), 200


@app.route("/sl-lockout/clear", methods=["POST", "GET"])
def sl_lockout_clear():
    """Manually clear SL lockouts. ?symbol=X clears one, no arg clears all.
    Requires ?secret=... matching WEBHOOK_SECRET."""
    if not _secret_ok(_request_secret()):
        return jsonify({"error": "unauthorized"}), 401
    symbol = request.args.get("symbol")
    if symbol:
        existed = _sl_lockout.pop(symbol, None) is not None
        if existed:
            log.info(f"🔓 SL LOCKOUT manually cleared: {symbol}")
        return jsonify({"status": "ok", "cleared": symbol if existed else None})
    else:
        count = len(_sl_lockout)
        _sl_lockout.clear()
        if count:
            log.info(f"🔓 SL LOCKOUT manually cleared all ({count} symbols)")
        return jsonify({"status": "ok", "cleared_count": count})


# ═══════════════════════════════════════════════════════════
#  TARGET CURRENT VALUE ENDPOINTS
# ═══════════════════════════════════════════════════════════
@app.route("/target/status", methods=["GET"])
def target_status():
    """Public read-only status of the target system. Includes the most
    recent computed current_value (from the worker's last poll), so this
    is also a quick way to see real wallet equity."""
    return jsonify({
        "enabled": TARGET_ENABLED,
        "target_value": _target_value,
        "hit": _target_hit,
        "hit_at": _target_hit_at,
        "last_current_value": _target_last_value,
        "last_check_at": _target_last_check_at,
        "last_error": _target_last_error,
        "poll_sec": TARGET_POLL_SEC,
        "distance_to_target": (
            None if _target_last_value is None or _target_value is None or _target_value <= 0
            else round(_target_value - _target_last_value, 2)
        ),
    }), 200


@app.route("/target/set", methods=["POST", "GET"])
def target_set():
    """Set or update the target value. If the new value is above the
    current wallet value, the hit flag is cleared and trading resumes.
    Requires ?value=N&secret=... ."""
    global _target_value, _target_hit, _target_hit_at
    if not _secret_ok(_request_secret()):
        return jsonify({"error": "unauthorized"}), 401
    raw = request.args.get("value")
    if raw is None:
        return jsonify({"error": "value required, e.g. /target/set?value=2400&secret=..."}), 400
    try:
        new_value = float(raw)
    except ValueError:
        return jsonify({"error": f"value must be numeric, got: {raw}"}), 400
    if new_value < 0:
        return jsonify({"error": "value must be >= 0 (use 0 to disable)"}), 400
    old_value = _target_value
    old_hit   = _target_hit
    _target_value = new_value
    # If the new target is strictly above current measured value (or current
    # is unknown), clear the hit flag so trading can resume.
    cur = _target_last_value
    if cur is None or new_value > cur:
        _target_hit = False
        _target_hit_at = None
    save_target_state()
    log.info(f"🎯 TARGET SET: ₹{old_value} -> ₹{new_value} | "
             f"hit: {old_hit} -> {_target_hit} | "
             f"current={'₹{:.2f}'.format(cur) if cur is not None else 'unknown'}")
    return jsonify({
        "status": "ok",
        "old_value": old_value,
        "new_value": new_value,
        "hit": _target_hit,
        "last_current_value": cur,
    }), 200


@app.route("/target/clear", methods=["POST", "GET"])
def target_clear():
    """Disable the target system entirely (sets value to 0, clears hit flag).
    Requires ?secret=... ."""
    global _target_value, _target_hit, _target_hit_at
    if not _secret_ok(_request_secret()):
        return jsonify({"error": "unauthorized"}), 401
    old_value = _target_value
    _target_value = 0.0
    _target_hit = False
    _target_hit_at = None
    save_target_state()
    log.info(f"🎯 TARGET CLEARED: was ₹{old_value} -> 0 (disabled)")
    return jsonify({"status": "ok", "old_value": old_value, "new_value": 0.0}), 200


# ═══════════════════════════════════════════════════════════
#  BASELINE ENDPOINTS
# ═══════════════════════════════════════════════════════════
@app.route("/baseline/status", methods=["GET"])
def baseline_status():
    if _baseline_inr is None:
        return jsonify({
            "enabled": BASELINE_ENABLED,
            "baseline": None,
            "message": "Baseline not set. Call /baseline/set?value=N&secret=... to initialize.",
            "trigger_pct": BASELINE_TRIGGER_PCT,
            "rollover_pct": BASELINE_ROLLOVER_PCT,
            "cooldown_sec": BASELINE_COOLDOWN_SEC,
        }), 200
    pnl_open, _, _ = compute_net_roe()
    pnl_open_safe = pnl_open if pnl_open is not None else 0.0
    current_equity = _baseline_inr + _baseline_realized_pnl + pnl_open_safe
    target = _baseline_inr * (1 + BASELINE_TRIGGER_PCT / 100)
    next_target_after_lock = (_baseline_inr * (1 + BASELINE_ROLLOVER_PCT / 100)) * (1 + BASELINE_TRIGGER_PCT / 100)
    return jsonify({
        "enabled": BASELINE_ENABLED,
        "baseline_inr": round(_baseline_inr, 2),
        "realized_pnl_since_baseline": round(_baseline_realized_pnl, 2),
        "unrealized_pnl_open": round(pnl_open_safe, 2) if pnl_open is not None else "unavailable",
        "current_equity": round(current_equity, 2),
        "trigger_pct": BASELINE_TRIGGER_PCT,
        "target_value": round(target, 2),
        "pct_to_target": round((current_equity / target - 1) * 100, 2),
        "rollover_pct": BASELINE_ROLLOVER_PCT,
        "next_baseline_after_lock": round(_baseline_inr * (1 + BASELINE_ROLLOVER_PCT / 100), 2),
        "next_target_after_lock": round(next_target_after_lock, 2),
        "in_cooldown": in_baseline_cooldown(),
        "cooldown_remaining_sec": baseline_cooldown_remaining_sec(),
        "lock_count": _baseline_lock_count,
        "last_lock_at": _baseline_last_lock_at,
        "history_count": len(_baseline_history),
        "history_recent": _baseline_history[-5:],
    }), 200


@app.route("/baseline/set", methods=["POST", "GET"])
def baseline_set():
    if not _secret_ok(_request_secret()):
        return jsonify({"error": "unauthorized"}), 401
    raw = request.args.get("value")
    if raw is None:
        return jsonify({"error": "missing 'value' query param (e.g. ?value=2000)"}), 400
    try:
        value = float(raw)
        if value <= 0:
            raise ValueError("must be positive")
    except ValueError:
        return jsonify({"error": f"invalid value '{raw}'"}), 400

    global _baseline_inr, _baseline_realized_pnl
    old = _baseline_inr
    _baseline_inr = value
    _baseline_realized_pnl = 0.0  # reset since this is a fresh anchor
    save_baseline_state()
    log.info(f"📐 Baseline manually set: ₹{old} → ₹{value} (realized P&L reset to 0)")
    return jsonify({
        "status": "set",
        "baseline_inr": value,
        "previous_baseline": old,
        "trigger_value": round(value * (1 + BASELINE_TRIGGER_PCT / 100), 2),
        "trigger_pct": BASELINE_TRIGGER_PCT,
    }), 200


@app.route("/baseline/reset", methods=["POST", "GET"])
def baseline_reset():
    if not _secret_ok(_request_secret()):
        return jsonify({"error": "unauthorized"}), 401
    global _baseline_inr, _baseline_realized_pnl, _baseline_lock_count
    global _baseline_last_lock_at, _baseline_history, _baseline_cooldown_until
    _baseline_inr = None
    _baseline_realized_pnl = 0.0
    _baseline_lock_count = 0
    _baseline_last_lock_at = None
    _baseline_history = []
    _baseline_cooldown_until = 0.0
    save_baseline_state()
    log.info("📐 Baseline RESET — uninitialized, all history cleared")
    return jsonify({"status": "reset"}), 200


@app.route("/daily-flatten/status", methods=["GET"])
def daily_flatten_status():
    if not _secret_ok(_request_secret()):
        return jsonify({"error": "unauthorized"}), 401
    return jsonify({
        "enabled": DAILY_FLATTEN_ENABLED,
        "time_ist": DAILY_FLATTEN_TIME,
        "ist_now": datetime.now(IST_TZ).isoformat(),
        "next_fire_ist": _flatten_next_fire_ist(),
        "in_cooldown": in_flatten_cooldown(),
        "cooldown_remaining_sec": flatten_cooldown_remaining_sec(),
        "last_date": _flatten_last_date,
        "last_result": _flatten_last_result,
        "last_at": _flatten_last_at,
        "last_closed": _flatten_last_closed,
        "last_error": _flatten_last_error,
    }), 200


@app.route("/daily-flatten/force", methods=["POST", "GET"])
def daily_flatten_force():
    """Run the daily flatten right now (does not affect today's scheduled fire)."""
    if not _secret_ok(_request_secret()):
        return jsonify({"error": "unauthorized"}), 401
    syms = run_daily_flatten("manual /daily-flatten/force")
    return jsonify({"status": "flattened", "symbols": syms,
                    "cooldown_remaining_sec": flatten_cooldown_remaining_sec()}), 200


@app.route("/health", methods=["GET"])
def health():
    # Public, unauthenticated uptime probe. Deliberately leaks NO position
    # detail (symbol list/sizes/SLs are sensitive) — counts only. Use the
    # auth'd /status for the full book.
    return jsonify({
        "status": "ok",
        "positions": len(active_trades),
        "time": datetime.now().isoformat()
    })

# ─── Startup ──────────────────────────────────────────────────
load_tick_sizes()
_load_active_trades()
log.info("🤖 Trail TP/SL Rev Bot ready — Pine-driven bookings + native SL")

# Initialize daily-cap counter for today's IST date
_check_and_reset_daily_counter()
log.info(f"📅 Daily cap initialized — IST date {_daily_counter_date}, "
         f"cap={DAILY_CAP_PCT}%, enabled={DAILY_CAP_ENABLED}")

# Load streak state from disk (persists across redeploys if volume mounted).
# Without this, a mid-streak Railway restart silently wipes the counter and
# could let a 4th profit lock fire without triggering the pause.
load_streak_state()
log.info(f"📊 Streak pause initialized — enabled={STREAK_PAUSE_ENABLED}, "
         f"count_required={STREAK_PAUSE_COUNT}, pause_sec={STREAK_PAUSE_SEC}, "
         f"current_count={_streak_profit_lock_count}, "
         f"is_paused={in_streak_pause()}")

# Load baseline state from disk (persists across redeploys if volume mounted)
load_baseline_state()
log.info(f"📐 Baseline initialized — enabled={BASELINE_ENABLED}, "
         f"current=₹{_baseline_inr if _baseline_inr is not None else 'unset'}, "
         f"trigger={BASELINE_TRIGGER_PCT}%, rollover={BASELINE_ROLLOVER_PCT}%")

# ═══════════════════════════════════════════════════════════════════════════
#  SERVER-OWNED EXITS — PHASE 1: hard SL leg (poll-driven)
#
#  Self-gates on SERVER_EXITS_ENABLED (default false ⇒ idle/dark). When live it
#  polls the public futures mark feed every EXIT_POLL_SEC and flattens any
#  tracked position whose mark has crossed entry ± SL_PCT.
#
#  On breach: close the FULL REAL position size (step-aware), clear tracking, go
#  FLAT. It does NOT reverse (the next ENTRY-ONLY Pine signal drives direction),
#  does NOT arm any lockout, and does NOT enter any cooldown. Closes bypass the
#  webhook gates — they only ever reduce exposure. The SL level is computed from
#  SL_PCT off the stored entry price (fully server-owned, independent of
#  whatever Pine sends) and is STATIC in phase 1 (books/trail are phase 2/3).
# ═══════════════════════════════════════════════════════════════════════════
def _fetch_all_marks():
    """One fresh bulk pull of the public futures mark feed.
    Returns {symbol: mark_float} or None on failure. Also refreshes
    _ticker_cache so the profit/loss-lock workers ride the same poll."""
    try:
        resp = _req.get(
            "https://public.coindcx.com/market_data/v3/current_prices/futures/rt",
            timeout=5,
        )
        if resp.status_code != 200:
            return None
        prices = (resp.json() or {}).get("prices")
        if not isinstance(prices, dict):
            return None
        now = time.time()
        out = {}
        for sym, row in prices.items():
            if not isinstance(row, dict):
                continue
            px_raw = row.get("mp")
            if px_raw is None:
                px_raw = row.get("ls")
            if px_raw is None:
                px_raw = row.get("last_price")
            if px_raw is None:
                continue
            try:
                px = float(px_raw)
            except (TypeError, ValueError):
                continue
            if px <= 0:
                continue
            out[sym] = px
            _ticker_cache[sym] = (px, now)
        return out or None
    except Exception as e:
        log.debug(f"server-exit mark fetch failed: {e}")
        return None


def _sl_level(side, entry):
    """Static phase-1 SL price: entry ∓ SL_PCT. Long stop below, short above.
    SL_PCT <= 0 → no server stop (None) — never a stop AT entry."""
    if not entry or entry <= 0 or SL_PCT <= 0:
        return None
    if side == "buy":
        return entry * (1.0 - SL_PCT / 100.0)
    return entry * (1.0 + SL_PCT / 100.0)


def _sl_breached(side, mark, sl):
    """Long breaches at/below the stop; short breaches at/above it."""
    if not sl or sl <= 0 or not mark or mark <= 0:
        return False
    return mark <= sl if side == "buy" else mark >= sl


def _rungs_crossed(side, mark, avg):
    """How many whole TP_STEP_PCT rungs the mark has moved INTO PROFIT off avg.
    Long: price above avg. Short: price below avg. 0 if not yet in profit."""
    if avg <= 0 or mark <= 0:
        return 0
    prof = (mark - avg) / avg if side == "buy" else (avg - mark) / avg
    if prof <= 0:
        return 0
    return int(math.floor(prof / (TP_STEP_PCT / 100.0)))


def _ladder_sl_target(side, avg, k):
    """SL price implied by k rungs crossed:
        k <= 0 → initial stop, avg ∓ SL_PCT
        k == 1 → breakeven (avg)
        k >= 2 → one rung behind the highest crossed: avg ± TP_STEP_PCT*(k-1)
    Long adds, short subtracts. Matches the fixed ladder
    (entry → −3% / BE / +4% / then trail one 4% rung behind)."""
    if k <= 0:
        return _sl_level(side, avg)
    step = TP_STEP_PCT / 100.0
    if side == "buy":
        return avg * (1.0 + step * (k - 1))
    return avg * (1.0 - step * (k - 1))


def _ratchet_sl(side, cur_sl, target):
    """SL only ever moves toward profit — up for long, down for short. Never loosens."""
    if cur_sl is None:
        return target
    if target is None:
        return cur_sl
    return max(cur_sl, target) if side == "buy" else min(cur_sl, target)


def _ladder_close(sym, close_side, qty, price, lev, mcy, reason):
    """Step-aware reduce order. Returns (ok, qty_used). ok=False on exchange error
    so the caller can keep the tracker and retry next poll (never orphan)."""
    result, used = place_order_step_aware(
        pair=sym, side=close_side, qty=qty, price=price,
        leverage=lev, margin_ccy=mcy, label=reason,
    )
    if isinstance(result, dict) and result.get("status") == "error":
        log.warning(f"⚠️ ladder {reason} failed for {sym}: {result.get('message','')}")
        return False, used
    return True, used


def _ladder_step(sym, pos, mark):
    """One ladder evaluation for one symbol, under _trade_lock.
    `pos` is the real position dict from fetch_real_positions_map (source of the
    real avg fill + real open size), or None if the symbol isn't on the exchange
    yet (entry lag) / already flat. `mark` is the LIVE price from the public rt
    feed (_fetch_all_marks) — NOT the positions-endpoint mark_price, which proved
    stale/intermittent and silently froze the rungs. avg+qty come from the
    positions snapshot (correct); price comes from the rt feed (fresh).

    Order each cycle:
      1. ARM on first confirmation — anchor to the REAL avg fill (overwrites the
         Pine seed), capture the real opened size, set SL to the initial stop.
      2. BREACH CHECK against the committed (ratcheted) SL → flatten all remaining,
         go flat. No reverse — Pine's next entry drives direction.
      3. ADVANCE — book BOOK_PCT of original at each new rung up to MAX_BOOKS
         (catches up multiple rungs if price gapped), then ratchet the trailing SL
         to one rung behind the highest rung crossed. SL never loosens.
    """
    global _server_exit_closes
    with _trade_lock:
        trade = active_trades.get(sym)
        if trade and not pos and trade.get("tpsl_set"):
            # Exchange TP/SL already closed it — drop tracking so the next Pine
            # entry is not skipped as "already active". Grace covers entry lag.
            age = time.time() - float(trade.get("entry_time", 0) or 0)
            if age >= RECONCILE_GRACE_SEC:
                clear_active_trade(sym, "exchange TP/SL filled (position flat)")
                log_trade_event(sym, trade.get("side", ""), "exchange_tpsl", "FILLED",
                                "position flat on CoinDCX")
                _server_exit_closes += 1
            return
        if not trade or not pos:
            return  # not tracked, or not confirmed on the exchange yet
        side    = pos["side"]
        # ── SIDE-CONSISTENCY GUARD (flip→arm race) ────────────
        # After a flip (close-old + open-new), the CoinDCX positions endpoint can
        # lag 1–2s and still report the OLD, opposite position. Arming off that
        # stale snapshot anchors the new leg to the wrong side/avg/qty and yields a
        # wrong-side stop that false-triggers on the very next poll (observed live:
        # ETC flip BUY→SELL armed as BUY avg=7.37 qty=89.05 → SL below entry →
        # stopped the fresh short 6s later). Defer ARMING while the exchange side
        # disagrees with the side we just tracked; let the snapshot catch up, then
        # arm off the real fill. Gates ONLY the pre-arm window — once armed, the
        # committed side/SL govern and the breach check below must always run.
        if not trade.get("avg_entry") and trade.get("side") and side != trade["side"]:
            if LADDER_VERBOSE:
                log.info(f"🪜 ladder[{sym}] arm deferred — exchange side '{side}' "
                         f"≠ tracked '{trade['side']}' (post-flip snapshot lag)")
            return
        avg     = float(pos.get("avg_price", 0) or 0)
        mark    = float(mark or 0)                 # LIVE rt-feed price (passed in)
        qty_abs = float(pos.get("qty_abs", 0) or 0)
        lev     = trade.get("leverage", pos["leverage"])
        mcy     = trade.get("margin_ccy", pos["margin_ccy"])
        if avg <= 0 or mark <= 0 or qty_abs <= 0:
            return

        # ── 1. ARM on first confirmation ──────────────────────
        if not trade.get("avg_entry"):
            trade["avg_entry"]       = avg
            trade["ladder_orig_qty"] = qty_abs
            trade["ladder_books"]    = 0
            trade["ladder_sl"]       = _sl_level(side, avg)
            trade["entry_price"]     = avg          # keep human-visible entry honest
            _save_active_trades()
            log.info(f"🪜 LADDER armed: {sym} {side.upper()} avg={avg} qty={qty_abs} "
                     f"SL0={_fmt_px(trade['ladder_sl'])} (−{SL_PCT}% / +{SL_PCT}%) "
                     f"exit_mode={EXIT_MODE}"
                     + (f" TP={TP_PCT}% → "
                        f"{avg * (1 + TP_PCT / 100.0) if side == 'buy' else avg * (1 - TP_PCT / 100.0):.8f}"
                        if EXIT_MODE != "ladder" else ""))

        # ── 1b. EXCHANGE TP/SL (single mode) — hand the exits to CoinDCX ──
        if EXCHANGE_TPSL_ENABLED and EXIT_MODE != "ladder":
            if trade.get("tpsl_set"):
                if sym not in exchange_tpsl and pos.get("id"):
                    # after a restart: remember the position id so a later
                    # close / flip still cancels the resting TP/SL legs
                    exchange_tpsl[sym] = {"pos_id": pos.get("id"), "tp": None, "sl": None}
                return  # exchange owns TP/SL for this position
            tries = int(trade.get("tpsl_tries", 0))
            if tries < EXCHANGE_TPSL_MAX_TRIES:
                trade["tpsl_tries"] = tries + 1
                if place_exchange_tpsl(sym, pos.get("id"), side, float(trade["avg_entry"])):
                    trade["tpsl_set"] = True
                    _save_active_trades()
                    return
                if trade["tpsl_tries"] >= EXCHANGE_TPSL_MAX_TRIES:
                    log.warning(f"⚠️ EXCHANGE TP/SL gave up for {sym} after {EXCHANGE_TPSL_MAX_TRIES} "
                                f"tries — server poll TP/SL stays in charge of this position")
            # not set → fall through to the server's own poll TP/SL

        avg    = float(trade["avg_entry"])
        cur_sl = trade.get("ladder_sl")
        cur_sl = float(cur_sl) if cur_sl is not None else None
        books  = int(trade.get("ladder_books", 0))
        orig   = float(trade.get("ladder_orig_qty", qty_abs))
        close_side = "sell" if side == "buy" else "buy"

        # ── 2. BREACH CHECK FIRST (committed stop) ────────────
        if _sl_breached(side, mark, cur_sl):
            reason = "server_sl" if books == 0 else "server_trail_sl"
            log.warning(f"🛡️ LADDER STOP: {sym} {side.upper()} mark={mark} hit SL={_fmt_px(cur_sl)} "
                        f"(books={books}) — flatten {close_side.upper()} {qty_abs}")
            ok, _ = _ladder_close(sym, close_side, qty_abs, mark, lev, mcy, reason)
            if not ok:
                return  # keep tracker, retry next poll — never orphan
            clear_active_trade(sym, f"ladder stop (books={books})")
            log_trade_event(sym, close_side, reason, "FILLED",
                            f"mark={mark} sl={_fmt_px(cur_sl)} books={books}")
            _server_exit_closes += 1
            log.info(f"🛡️ LADDER closed {sym} (total ladder closes: {_server_exit_closes})")
            return

        # ── 3a. SINGLE TAKE-PROFIT — close everything, no books / trail ──
        if EXIT_MODE != "ladder":
            if TP_PCT <= 0:
                return
            prof = ((mark - avg) / avg if side == "buy" else (avg - mark) / avg) * 100.0
            if LADDER_VERBOSE:
                log.info(f"🎯 tp[{sym}] {side} mark={mark} avg={avg} prof={prof:+.2f}% "
                         f"roe≈{prof*float(lev):+.1f}% / TP {TP_PCT}% sl={_fmt_px(cur_sl)}")
            if prof >= TP_PCT:
                log.info(f"🎯 TAKE PROFIT: {sym} {side.upper()} +{prof:.2f}% ≥ {TP_PCT}% "
                         f"(mark={mark} avg={avg}) — close {close_side.upper()} {qty_abs}")
                ok, _ = _ladder_close(sym, close_side, qty_abs, mark, lev, mcy, "server_tp")
                if not ok:
                    return  # keep tracker, retry next poll — never orphan
                clear_active_trade(sym, f"take profit +{prof:.2f}%")
                log_trade_event(sym, close_side, "server_tp", "FILLED",
                                f"mark={mark} avg={avg} prof={prof:+.2f}%")
                _server_exit_closes += 1
                log.info(f"🎯 TP closed {sym} (total server closes: {_server_exit_closes})")
            return

        # ── 3. ADVANCE — books at rungs, then ratchet trail ───
        k = _rungs_crossed(side, mark, avg)
        if LADDER_VERBOSE:
            prof = ((mark - avg) / avg if side == "buy" else (avg - mark) / avg) * 100.0
            log.info(f"🪜 ladder[{sym}] {side} mark={mark} avg={avg} "
                     f"prof={prof:+.2f}% roe≈{prof*float(lev):+.1f}% k={k} "
                     f"books={books}/{MAX_BOOKS} sl={_fmt_px(cur_sl)}")
        target_books = min(MAX_BOOKS, k)
        remaining  = qty_abs
        booked_any = False
        while books < target_books and remaining > 0:
            book_qty = round_down_quantity(orig * (BOOK_PCT / 100.0), mark, symbol=sym)
            book_qty = min(book_qty, remaining)
            if book_qty <= 0:
                break
            log.info(f"🪜 LADDER BOOK #{books+1}/{MAX_BOOKS}: {sym} close {close_side.upper()} "
                     f"{book_qty} of {remaining} (rung {books+1}, mark={mark})")
            ok, used = _ladder_close(sym, close_side, book_qty, mark, lev, mcy,
                                     f"server_book_{books+1}")
            if not ok:
                break  # retry this book next poll; don't advance the counter
            remaining -= used
            books += 1
            booked_any = True
            log_trade_event(sym, close_side, "server_book", "FILLED",
                            f"book #{books} qty={used} remaining≈{remaining:.8f}")

        target_sl = _ladder_sl_target(side, avg, k)
        new_sl    = _ratchet_sl(side, cur_sl, target_sl)

        if booked_any:
            trade["ladder_books"] = books
            trade["qty"] = remaining            # keep tracked qty sane for /status
        if new_sl != cur_sl:
            log.info(f"🪜 LADDER trail: {sym} SL {_fmt_px(cur_sl)} → {_fmt_px(new_sl)} "
                     f"(rungs={k}, books={books})")
            trade["ladder_sl"] = new_sl
        if booked_any or new_sl != cur_sl:
            _save_active_trades()


# ═══════════════════════════════════════════════════════════
#  MAX HOLD TIMER WORKER
# ═══════════════════════════════════════════════════════════
def _max_hold_close(sym, trade, age):
    """Market-close whatever remains of `sym` because its hold time expired.
    Runs under _trade_lock (caller holds it). Returns True if the tracker was
    cleared, False if the close failed and the tracker must be kept for retry.

    REDUCE-ONLY CLAMP applies here exactly as on every other close path. This
    fires on a CLOCK, not off a poll that just saw the position, so it is a
    prime candidate for acting on a stale tracker — and on CoinDCX an
    over-sized close does not close nothing, it OPENS A REVERSE POSITION."""
    global _max_hold_closes
    close_qty = float(trade.get("qty", 0) or 0)
    if close_qty <= 0:
        clear_active_trade(sym, "max-hold — nothing to close")
        return True

    close_qty, already_flat = clamp_close_qty(sym, close_qty, label="max_hold")
    if already_flat:
        log.info(f"⏱ MAX-HOLD: {sym} already flat on the exchange after "
                 f"{age/3600:.2f}h — clearing tracker only")
        clear_active_trade(sym, "max-hold — already flat on exchange")
        return True

    close_side = "sell" if trade.get("side") == "buy" else "buy"
    lev = trade.get("leverage", DEFAULT_LEVERAGE)
    mcy = trade.get("margin_ccy", DEFAULT_MARGIN)
    log.warning(f"⏱ MAX-HOLD EXPIRED: {sym} held {age/3600:.2f}h "
                f"(cap {MAX_HOLD_SEC/3600:.2f}h) — closing {close_qty} "
                f"{close_side.upper()} at market")

    ok, used = _ladder_close(sym, close_side, close_qty, None, lev, mcy, "max_hold")
    if not ok:
        # Keep the tracker so the next poll retries. Never orphan a position by
        # clearing state after a failed close — same rule the ladder follows.
        log.error(f"❌ MAX-HOLD close FAILED for {sym} — keeping tracker, will retry "
                  f"in {MAX_HOLD_POLL_SEC}s")
        return False

    cancel_native_sl(sym)
    # Record realized P&L against the baseline, same as any other exit path.
    try:
        mark = fetch_mark_price(sym)
        if mark:
            baseline_record_realized_pnl(
                symbol=sym, entry_price=trade.get("avg_entry") or trade.get("entry_price"),
                exit_price=mark, qty=used or close_qty,
                side=trade.get("side"), leverage=lev)
    except Exception as e:
        log.warning(f"max-hold: baseline record failed for {sym}: {e}")

    _max_hold_closes += 1
    clear_active_trade(sym, f"max-hold {age/3600:.2f}h")
    log_trade_event(sym, close_side, "timer_expired", "FILLED",
                    f"held {age/3600:.2f}h ≥ cap {MAX_HOLD_SEC/3600:.2f}h")
    return True


def max_hold_worker():
    """Background thread: every MAX_HOLD_POLL_SEC, closes any tracked position
    whose age since entry_time exceeds MAX_HOLD_SEC.

    Deliberately INDEPENDENT of SERVER_EXITS_ENABLED — if the ladder is off,
    this is still the guarantee that nothing is held forever.

    The clock is read from the PERSISTED entry_time, so a container restart
    does not reset it: a position opened at 00:00 with a 12h cap still closes
    at 12:00 even if the process only started at 06:00."""
    global _max_hold_last_check_at, _max_hold_last_error
    log.info(f"⏱ Max-hold timer started — enabled={MAX_HOLD_ENABLED}, "
             f"cap={MAX_HOLD_SEC}s ({MAX_HOLD_SEC/3600:.2f}h), "
             f"poll={MAX_HOLD_POLL_SEC}s"
             + ("" if MAX_HOLD_SEC > 0 else "  [DISABLED — MAX_HOLD_SEC=0]"))
    while True:
        try:
            time.sleep(MAX_HOLD_POLL_SEC)
            if not MAX_HOLD_ENABLED or MAX_HOLD_SEC <= 0:
                continue
            if not active_trades:
                continue
            now = time.time()
            _max_hold_last_check_at = datetime.now(timezone.utc).isoformat()
            expired = []
            for sym, trade in list(active_trades.items()):
                try:
                    et = float(trade.get("entry_time", 0) or 0)
                except (TypeError, ValueError):
                    et = 0.0
                if et <= 0:
                    # No usable stamp (hand-injected tracker). Stamp it now so the
                    # cap starts from this moment rather than closing instantly.
                    trade["entry_time"] = now
                    _save_active_trades()
                    log.warning(f"⏱ MAX-HOLD: {sym} had no entry_time — stamping now, "
                                f"cap starts from this moment")
                    continue
                age = now - et
                if age >= MAX_HOLD_SEC:
                    expired.append((sym, age))
            if not expired:
                _max_hold_last_error = None
                continue
            with _trade_lock:
                for sym, age in expired:
                    trade = active_trades.get(sym)
                    if not trade:
                        continue  # closed by the ladder / a webhook in the meantime
                    try:
                        _max_hold_close(sym, trade, age)
                    except Exception as e:
                        log.error(f"max-hold close error for {sym}: {e}", exc_info=True)
            _max_hold_last_error = None
        except Exception as e:
            _max_hold_last_error = str(e)
            log.error(f"max_hold_worker error: {e}", exc_info=True)


def server_exit_worker():
    """Server-owned exit ladder (SL + partial books + ratcheting trail). Every
    EXIT_POLL_SEC it pulls one positions snapshot from CoinDCX and evaluates the
    ladder per tracked symbol. Self-gates on SERVER_EXITS_ENABLED (default false
    ⇒ idle/dark). The anchor is the exchange's real avg fill (read here, not at
    entry), so rungs/stop measure off the actual fill, not Pine's signal price."""
    global _server_exit_last_check_at, _server_exit_last_error
    if EXIT_MODE != "ladder":
        log.info(f"🎯 Server-exit (SINGLE TP) started — enabled={SERVER_EXITS_ENABLED}, "
                 f"TP={TP_PCT}% price (no books, no trail) SL={SL_PCT}% "
                 f"{'(OFF)' if SL_PCT <= 0 else '(fixed)'} poll={EXIT_POLL_SEC}s")
    else:
        log.info(f"🪜 Server-exit (full ladder) started — enabled={SERVER_EXITS_ENABLED}, "
                 f"SL={SL_PCT}% TP_STEP={TP_STEP_PCT}% BOOK={BOOK_PCT}%×{MAX_BOOKS} "
                 f"poll={EXIT_POLL_SEC}s")
    while True:
        try:
            time.sleep(EXIT_POLL_SEC)
            if not SERVER_EXITS_ENABLED or not active_trades:
                continue
            real  = fetch_real_positions_map()
            marks = _fetch_all_marks()
            _server_exit_last_check_at = datetime.now(timezone.utc).isoformat()
            if real is None:
                _server_exit_last_error = "positions fetch failed"
                continue
            if not marks:
                _server_exit_last_error = "mark feed fetch failed"
                continue
            _server_exit_last_error = None
            for sym in list(active_trades.keys()):
                try:
                    _ladder_step(sym, real.get(sym), marks.get(sym))
                except Exception as e:
                    log.error(f"ladder step error for {sym}: {e}", exc_info=True)
                try:
                    _clear_if_phantom(sym, sym in real)
                except Exception as e:
                    log.error(f"phantom check error for {sym}: {e}", exc_info=True)
        except Exception as e:
            _server_exit_last_error = str(e)
            log.error(f"server_exit_worker error: {e}", exc_info=True)


# Start the profit-lock monitor thread (unconditional — it self-gates on the
# PROFIT_LOCK_ENABLED env var so you can flip it without a redeploy).
_profit_lock_thread = threading.Thread(target=profit_lock_worker, daemon=True)
_profit_lock_thread.start()

# Start the max-hold timer thread (unconditional — self-gates on
# MAX_HOLD_ENABLED and MAX_HOLD_SEC > 0). Independent of SERVER_EXITS_ENABLED:
# even with the ladder off, this guarantees nothing is held past the cap.
_max_hold_thread = threading.Thread(target=max_hold_worker, daemon=True)
_max_hold_thread.start()
log.info(f"⏱ Max-hold initialized — enabled={MAX_HOLD_ENABLED}, "
         f"cap={MAX_HOLD_SEC}s ({MAX_HOLD_SEC/3600:.2f}h), poll={MAX_HOLD_POLL_SEC}s")

# Start the loss-lock monitor thread (unconditional — self-gates on
# LOSS_LOCK_ENABLED env var, which defaults to false. Set it to "true" on
# Railway when you want loss-side circuit-breaking active).
_loss_lock_thread = threading.Thread(target=loss_lock_worker, daemon=True)
_loss_lock_thread.start()

# Start the baseline monitor thread (unconditional — self-gates on BASELINE_ENABLED).
_baseline_thread = threading.Thread(target=baseline_worker, daemon=True)
_baseline_thread.start()

# Start the SL lockout monitor thread (unconditional — self-gates on SL_LOCKOUT_ENABLED).
_sl_lockout_thread = threading.Thread(target=sl_lockout_worker, daemon=True)
_sl_lockout_thread.start()

# Load target state from disk (persists across redeploys if volume mounted)
load_target_state()
log.info(f"🎯 Target initialized — enabled={TARGET_ENABLED}, "
         f"value=₹{_target_value}, hit={_target_hit}, poll={TARGET_POLL_SEC}s")

# Start the target monitor thread (unconditional — self-gates on TARGET_ENABLED
# and on _target_value > 0). Polls CoinDCX wallet+positions endpoints directly,
# so it's orphan-proof.
_target_thread = threading.Thread(target=target_worker, daemon=True)
_target_thread.start()

# Start the server-owned exit worker (PHASE 1: SL leg). Unconditional launch;
# self-gates on SERVER_EXITS_ENABLED (default false ⇒ idle/dark, zero change).
load_daily_pnl_state()
log.info(f"💰 Daily P&L initialized — enabled={DAILY_PNL_ENABLED}, "
         f"target=₹{DAILY_PNL_TARGET_INR}, stop=₹{DAILY_PNL_STOP_INR}, "
         f"basis={DAILY_PNL_BASIS}, close_on_hit={DAILY_PNL_CLOSE_ON_HIT}, "
         f"baseline={'₹%.2f' % _dpnl_baseline if _dpnl_baseline is not None else 'pending first poll'}")
_daily_pnl_thread = threading.Thread(target=daily_pnl_worker, daemon=True)
_daily_pnl_thread.start()

_server_exit_thread = threading.Thread(target=server_exit_worker, daemon=True)
_server_exit_thread.start()
log.info(f"🛡️ Server-exit initialized — enabled={SERVER_EXITS_ENABLED}, "
         f"mode={EXIT_MODE} TP={TP_PCT}% SL={SL_PCT}%, poll={EXIT_POLL_SEC}s")
log.info(f"🏦 Exchange TP/SL (create_tpsl): {'ON' if EXCHANGE_TPSL_ENABLED and EXIT_MODE != 'ladder' else 'OFF'}"
         f" — needs SERVER_EXITS_ENABLED=true and EXIT_MODE=single")
# Pine-flip on opposite-direction entry is coupled to SERVER_EXITS_ENABLED (see the
# entry handler). Log it so the build is confirmable from the boot line.
log.info(f"🔄 Pine-flip on opposite entry: {'ON' if SERVER_EXITS_ENABLED else 'OFF'} "
         f"(close-current-open-new; gated on SERVER_EXITS_ENABLED)")

load_governor_state()
log.info("🚦 Governor: " + (f"ON — max {GOVERNOR_MAX_ENTRIES} entries per symbol per {GOVERNOR_WINDOW_HOURS:g}h"
                            if _gov_on() else "OFF"))
log.info(f"🔃 Reverse signals: {'ON — Pine BUY opens SHORT, Pine SELL opens LONG' if REVERSE_SIGNALS else 'OFF'}")

# Daily auto-flatten scheduler (self-gates on DAILY_FLATTEN_ENABLED).
load_daily_flatten_state()
_daily_flatten_thread = threading.Thread(target=daily_flatten_worker, daemon=True)
_daily_flatten_thread.start()
log.info(f"⏰ Daily flatten initialized — enabled={DAILY_FLATTEN_ENABLED}, "
         f"time={DAILY_FLATTEN_TIME} IST, last={_flatten_last_date} ({_flatten_last_result})")

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port)

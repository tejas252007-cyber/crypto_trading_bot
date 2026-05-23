"""
Live Paper Trading Bot — BTC/USDT  MA9/MA30 Crossover
Uses Binance Futures mark price (matches Lighter perps).
Tracks duration in current state + gap dynamics.

Requirements:  pip install requests pandas
"""

import requests
import pandas as pd
import time
import json
import os
from datetime import datetime, timezone, timedelta

IST = timezone(timedelta(hours=5, minutes=30))

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

try:
    import winsound
    HAS_WINSOUND = True
except ImportError:
    HAS_WINSOUND = False


def play_sound(kind):
    """Play distinct Windows system sounds for BUY / SELL."""
    try:
        if HAS_WINSOUND:
            if kind == "buy":
                for _ in range(3):
                    winsound.MessageBeep(winsound.MB_ICONEXCLAMATION)
                    time.sleep(0.25)
            elif kind == "sell":
                for _ in range(3):
                    winsound.MessageBeep(winsound.MB_ICONHAND)
                    time.sleep(0.25)
        else:
            print("\a", end="", flush=True)
    except Exception:
        pass


def play_alarm(kind):
    """Loud, sustained alarm for ORB fires. ~5s of clear ascending (long)
    or descending (short) tones so it cuts through anything else.
    Blocks the main loop briefly -- ORB only fires once per day so it's fine.
    """
    try:
        if HAS_WINSOUND:
            if kind == "long":
                pattern = [(880, 200), (1320, 200), (1760, 400)]   # ascending
            else:
                pattern = [(1760, 200), (1320, 200), (880, 400)]   # descending
            for _ in range(5):
                for freq, dur in pattern:
                    winsound.Beep(freq, dur)
                time.sleep(0.15)
        else:
            for _ in range(20):
                print("\a", end="", flush=True)
                time.sleep(0.25)
    except Exception:
        pass

SYMBOL = "BTCUSDT"
INTERVAL = "5m"
SHORT_WINDOW = 9
LONG_WINDOW = 30

STARTING_CASH = 25.00
FEE = 0.001
CHECK_EVERY_SECONDS = 60

# Zone alerts: notify when price enters within X% of PDL (low zone) or PDH (high zone)
ZONE_PCT = 0.15

# Periodic summary notification interval (seconds)
SUMMARY_INTERVAL_SECONDS = 600

# Your Lighter trades use this leverage — alerts/PnL displayed on margin basis
MY_TRADE_LEVERAGE = 15

# One-shot phone alert when your real Lighter trade hits this profit % on MARGIN (leveraged)
MY_TRADE_PROFIT_ALERT_PCT = 1.5

# ================================================================
# YOUR REAL TRADES ON LIGHTER
# ================================================================
# Edit my_position.json to open/close a real trade. Bot reads it live.
# Format:
#   {"entry": 3420.50, "side": "long", "size": 0.001}
#   or {"entry": null}  (means no open position)
#
# my_trades.json auto-accumulates your closed real trades with PnL.

MY_POSITION_FILE = "my_position.json"
MY_TRADES_FILE = "my_trades.json"

STATE_FILE = "paper_state.json"

TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID")

NTFY_TOPIC = "tejas-eth-bot-9xk2p"

# ================================================================
# OPENING RANGE BREAKOUT (ORB) STRATEGY  — "Traffic Light"
# ================================================================
# Build the opening range from a window of 5m candles starting at
# ORB_REF_HOUR_UTC:ORB_REF_MIN_UTC, lasting ORB_WINDOW_MINUTES.
# Default: 8:30-9:00 IST (3:00-3:30 UTC) = 6 candles of 5m.
# Long when price breaks above window high; short when below window low.
# SL = opposite side of the range.  TP1 = +1R (close 50%, SL->BE).
# TP2 = +2R (close rest).  Skip day if range < 0.5xATR.
# One-shot: after SL or TP2, no re-entry the same day.
# EOD (midnight IST) force-closes any still-open trade at market.
#
# LIVE OVERRIDES via orb_config.json (edit while bot runs):
#   {
#     "ref_hour_utc": null,     # null = use module default (3)
#     "ref_min_utc": null,      # null = use module default (0)
#     "window_minutes": null,   # null = use module default (30)
#     "ref_high": null,         # set a number to force the window high
#     "ref_low": null,          # set a number to force the window low
#     "range_atr_mult": null,   # null = use module default (0.5)
#     "tp1_r": null,            # null = use module default (1.0)
#     "tp2_r": null,            # null = use module default (2.0)
#     "skip_today": false       # true = skip ORB for the current IST day
#   }
ORB_REF_HOUR_UTC = 3            # window opens at 3:00 UTC = 8:30 IST
ORB_REF_MIN_UTC = 0
ORB_WINDOW_MINUTES = 30         # 30-minute opening range = 6x 5m candles
ORB_RANGE_ATR_MULT = 0.5
ORB_TP1_R = 1.0
ORB_TP2_R = 2.0
ORB_TP1_FRACTION = 0.5
ORB_CONFIG_FILE = "orb_config.json"


def send_telegram(message):
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        return
    try:
        url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
        requests.post(url, json={"chat_id": TELEGRAM_CHAT_ID, "text": message,
                                  "parse_mode": "Markdown"}, timeout=5)
    except Exception:
        pass


def send_phone(title, message, priority="default", tags=""):
    """Push a notification to the ntfy.sh topic — appears on your phone."""
    if not NTFY_TOPIC:
        return
    priority_map = {"min": 1, "low": 2, "default": 3, "high": 4, "max": 5, "urgent": 5}
    try:
        payload = {
            "topic": NTFY_TOPIC,
            "title": title,
            "message": message,
            "priority": priority_map.get(priority, 3),
        }
        if tags:
            payload["tags"] = [t.strip() for t in tags.split(",") if t.strip()]
        body = json.dumps(payload)
        r = requests.post("https://ntfy.sh",
                          data=body.encode("utf-8"),
                          headers={"Content-Type": "application/json"},
                          timeout=5)
        if r.status_code != 200:
            print(f"  [ntfy warn] status={r.status_code}  {r.text[:120]}")
    except Exception as e:
        print(f"  [ntfy fail] {e}")


def compute_atr(df, period=14):
    """Wilder's ATR (Average True Range)."""
    high = df["high"]
    low = df["low"]
    prev_close = df["close"].shift(1)
    tr1 = high - low
    tr2 = (high - prev_close).abs()
    tr3 = (low - prev_close).abs()
    tr = pd.concat([tr1, tr2, tr3], axis=1).max(axis=1)
    atr = tr.ewm(alpha=1/period, adjust=False).mean()
    return atr.iloc[-1]


def compute_rsi(closes, period=14):
    """Wilder's RSI on a price series. Returns last value (0–100)."""
    delta = closes.diff()
    gain = delta.where(delta > 0, 0.0)
    loss = (-delta).where(delta < 0, 0.0)
    avg_gain = gain.ewm(alpha=1/period, adjust=False).mean()
    avg_loss = loss.ewm(alpha=1/period, adjust=False).mean()
    rs = avg_gain / avg_loss.replace(0, 1e-9)
    rsi = 100 - (100 / (1 + rs))
    return float(rsi.iloc[-1])


def fetch_signal():
    """Returns MA/ATR/vol/momentum/BB/MACD from CLOSED candles."""
    url = "https://fapi.binance.com/fapi/v1/klines"
    params = {"symbol": SYMBOL, "interval": INTERVAL, "limit": 250}
    r = requests.get(url, params=params, timeout=10)
    r.raise_for_status()
    df = pd.DataFrame(r.json())
    df["open_time"] = df[0].astype(int)
    df["open"] = df[1].astype(float)
    df["high"] = df[2].astype(float)
    df["low"] = df[3].astype(float)
    df["close"] = df[4].astype(float)
    df["volume"] = df[5].astype(float)
    # Field 9 = taker buy base asset volume (aggressive buyers); sell vol = total - taker_buy
    df["taker_buy_vol"] = df[9].astype(float)

    # Use Binance Futures MARK PRICE for the live price (matches Lighter's PnL/liquidation oracle).
    # Fall back to the unclosed kline's last-traded price only if the markPrice API fails.
    mark = fetch_mark_price()
    live_price = mark if mark is not None else df["close"].iloc[-1]
    closed = df.iloc[:-1]

    ma_short = closed["close"].rolling(SHORT_WINDOW).mean().iloc[-1]
    ma_long = closed["close"].rolling(LONG_WINDOW).mean().iloc[-1]
    atr = compute_atr(closed, 14)

    last_vol = closed["volume"].iloc[-1]
    avg_vol = closed["volume"].rolling(20).mean().iloc[-1]
    vol_ratio = last_vol / avg_vol if avg_vol > 0 else 1.0

    # Volume tier: extreme spike vs normal surge vs dead vol
    if vol_ratio >= 2.5:
        vol_tier = "extreme"
    elif vol_ratio >= 1.5:
        vol_tier = "surge"
    elif vol_ratio <= 0.5:
        vol_tier = "low"
    else:
        vol_tier = "normal"

    # Vol trend: are recent bars heavier than the bars before them?
    recent_vol_avg = closed["volume"].iloc[-3:].mean()
    prior_vol_avg = closed["volume"].iloc[-10:-3].mean()
    vol_trend_ratio = recent_vol_avg / prior_vol_avg if prior_vol_avg > 0 else 1.0

    # Last candle's true direction (for confirming volume meaning)
    last_open = closed["open"].iloc[-1]
    last_close = closed["close"].iloc[-1]
    last_high = closed["high"].iloc[-1]
    last_low = closed["low"].iloc[-1]
    last_candle_bull = last_close > last_open
    last_body_pct = abs(last_close - last_open) / last_open * 100 if last_open > 0 else 0

    # ===== FLOW ANALYSIS =====
    # Cumulative Volume Delta — taker buyers vs sellers (the "who's aggressive" metric)
    bar_delta = 2 * closed["taker_buy_vol"] - closed["volume"]
    last_bar_delta = bar_delta.iloc[-1]
    last_bar_vol = closed["volume"].iloc[-1]
    delta_pct = (last_bar_delta / last_bar_vol * 100) if last_bar_vol > 0 else 0.0
    cvd_recent = bar_delta.iloc[-10:].sum()
    cvd_prior = bar_delta.iloc[-20:-10].sum()
    if cvd_recent > abs(cvd_prior) * 1.1 and cvd_recent > 0:
        cvd_trend = "up"
    elif cvd_recent < -abs(cvd_prior) * 1.1 and cvd_recent < 0:
        cvd_trend = "down"
    else:
        cvd_trend = "flat"

    # On-Balance Volume — classic confirmation/divergence
    close_diff = closed["close"].diff().fillna(0)
    obv_step = pd.Series(0.0, index=closed.index)
    obv_step[close_diff > 0] = closed["volume"][close_diff > 0]
    obv_step[close_diff < 0] = -closed["volume"][close_diff < 0]
    obv = obv_step.cumsum()
    obv_now = obv.iloc[-1]
    obv_10ago = obv.iloc[-11] if len(obv) > 11 else obv.iloc[0]
    obv_change_pct = ((obv_now - obv_10ago) / abs(obv_10ago) * 100) if obv_10ago != 0 else 0.0

    # Divergence: price prints new 10-bar extreme but OBV doesn't follow
    price_10 = closed["close"].iloc[-10:]
    obv_10 = obv.iloc[-10:]
    bearish_div = (last_close >= price_10.max()) and (obv_now < obv_10.max())
    bullish_div = (last_close <= price_10.min()) and (obv_now > obv_10.min())

    # Climax (exhaustion): extreme vol + close at WRONG end of candle range
    range_size = last_high - last_low
    close_pos = (last_close - last_low) / range_size if range_size > 0 else 0.5
    bull_climax = vol_ratio >= 2.5 and last_candle_bull and close_pos < 0.4
    bear_climax = vol_ratio >= 2.5 and (not last_candle_bull) and close_pos > 0.6

    # Effort vs Result (absorption): big volume but body is small = level being defended
    last_body = abs(last_close - last_open)
    avg_body = (closed["close"] - closed["open"]).abs().rolling(20).mean().iloc[-1]
    body_ratio = last_body / avg_body if avg_body > 0 else 1.0
    absorption = vol_ratio >= 1.8 and body_ratio < 0.6

    # Money Flow Index — volume-weighted RSI
    typical_price = (closed["high"] + closed["low"] + closed["close"]) / 3
    money_flow = typical_price * closed["volume"]
    tp_diff = typical_price.diff()
    pos_flow = money_flow.where(tp_diff > 0, 0).rolling(14).sum()
    neg_flow = money_flow.where(tp_diff < 0, 0).rolling(14).sum()
    mfi_ratio = pos_flow / neg_flow.replace(0, 1e-9)
    mfi = float((100 - (100 / (1 + mfi_ratio))).iloc[-1])

    momentum_6h = (closed["close"].iloc[-1] - closed["close"].iloc[-7]) / closed["close"].iloc[-7] * 100

    bb_period = 20
    bb_mid = closed["close"].rolling(bb_period).mean()
    bb_std = closed["close"].rolling(bb_period).std()
    bb_upper = bb_mid + 2 * bb_std
    bb_lower = bb_mid - 2 * bb_std
    bb_width = (bb_upper.iloc[-1] - bb_lower.iloc[-1]) / bb_mid.iloc[-1] * 100
    bb_width_avg = ((bb_upper - bb_lower) / bb_mid * 100).rolling(50).mean().iloc[-1]
    bb_squeeze = bb_width < bb_width_avg * 0.7

    if live_price > bb_upper.iloc[-1]:
        bb_pos = "above_upper"
    elif live_price < bb_lower.iloc[-1]:
        bb_pos = "below_lower"
    else:
        bb_pos = "inside"

    ema12 = closed["close"].ewm(span=12, adjust=False).mean()
    ema26 = closed["close"].ewm(span=26, adjust=False).mean()
    macd = ema12 - ema26
    signal_line = macd.ewm(span=9, adjust=False).mean()
    macd_hist_series = macd - signal_line
    macd_hist = macd_hist_series.iloc[-1]
    macd_hist_prev = macd_hist_series.iloc[-2]
    macd_growing = macd_hist > macd_hist_prev

    # MACD/signal crossover (histogram zero-line cross) — the classic buy/sell trigger
    macd_cross_up = macd_hist_prev <= 0 < macd_hist
    macd_cross_down = macd_hist_prev >= 0 > macd_hist

    # MACD line zero crossover (slower trend-change signal: EMA12 == EMA26)
    macd_line_now = macd.iloc[-1]
    macd_line_prev = macd.iloc[-2]
    macd_line_cross_up = macd_line_prev <= 0 < macd_line_now
    macd_line_cross_down = macd_line_prev >= 0 > macd_line_now

    # Histogram momentum streak: consecutive bars where |hist| is growing in same direction
    macd_streak = 1
    direction_pos = macd_hist > 0
    hist_window = macd_hist_series.iloc[-7:].values
    for i in range(len(hist_window) - 2, -1, -1):
        cur, prev = hist_window[i + 1], hist_window[i]
        if direction_pos and cur > 0 and prev > 0 and cur > prev:
            macd_streak += 1
        elif (not direction_pos) and cur < 0 and prev < 0 and cur < prev:
            macd_streak += 1
        else:
            break

    # MACD strength: current |hist| relative to recent average |hist|
    recent_hist_mag = macd_hist_series.iloc[-30:].abs().mean()
    macd_strength = abs(macd_hist) / recent_hist_mag if recent_hist_mag > 0 else 1.0

    if len(closed) >= 200:
        ema200 = closed["close"].ewm(span=200, adjust=False).mean().iloc[-1]
        ema200_dist_pct = (live_price - ema200) / ema200 * 100
    else:
        ema200_dist_pct = None

    rsi = compute_rsi(closed["close"], 14)

    last_closed_time = closed["open_time"].iloc[-1]
    state = "bull" if ma_short > ma_long else "bear"

    return {
        "price": live_price,
        "ma_short": ma_short,
        "ma_long": ma_long,
        "state": state,
        "atr": atr,
        "vol_ratio": vol_ratio,
        "vol_tier": vol_tier,
        "vol_trend_ratio": vol_trend_ratio,
        "last_candle_bull": last_candle_bull,
        "last_body_pct": last_body_pct,
        "delta_pct": delta_pct,
        "cvd_trend": cvd_trend,
        "obv_change_pct": obv_change_pct,
        "bearish_div": bearish_div,
        "bullish_div": bullish_div,
        "bull_climax": bull_climax,
        "bear_climax": bear_climax,
        "absorption": absorption,
        "mfi": mfi,
        "momentum_6h": momentum_6h,
        "bb_squeeze": bb_squeeze,
        "bb_pos": bb_pos,
        "bb_width": bb_width,
        "macd_hist": macd_hist,
        "macd_growing": macd_growing,
        "macd_cross_up": macd_cross_up,
        "macd_cross_down": macd_cross_down,
        "macd_line_cross_up": macd_line_cross_up,
        "macd_line_cross_down": macd_line_cross_down,
        "macd_streak": macd_streak,
        "macd_strength": macd_strength,
        "ema200_dist_pct": ema200_dist_pct,
        "rsi": rsi,
        "last_closed_time": last_closed_time,
    }


def compute_levels(price, sig, stats, pd_levels):
    """Build a list of key support/resistance levels relevant to current price."""
    levels = []

    levels.append((pd_levels["pdh"], "PDH (yesterday's high)"))
    levels.append((pd_levels["pdl"], "PDL (yesterday's low)"))
    levels.append((stats["high"], "24h high"))
    levels.append((stats["low"], "24h low"))

    url = "https://fapi.binance.com/fapi/v1/klines"
    try:
        params = {"symbol": SYMBOL, "interval": INTERVAL, "limit": 100}
        r = requests.get(url, params=params, timeout=10)
        r.raise_for_status()
        df = pd.DataFrame(r.json())
        df["high"] = df[2].astype(float)
        df["low"] = df[3].astype(float)
        closed = df.iloc[:-1].reset_index(drop=True)

        levels.append((closed["high"].max(), "100h high"))
        levels.append((closed["low"].min(), "100h low"))

        win = 3
        for i in range(win, len(closed) - win):
            h = closed["high"].iloc[i]
            l = closed["low"].iloc[i]
            if h == closed["high"].iloc[i-win:i+win+1].max() and h != closed["high"].iloc[i-1]:
                hours_ago = len(closed) - 1 - i
                levels.append((h, f"swing high ({hours_ago}h ago)"))
            if l == closed["low"].iloc[i-win:i+win+1].min() and l != closed["low"].iloc[i-1]:
                hours_ago = len(closed) - 1 - i
                levels.append((l, f"swing low ({hours_ago}h ago)"))
    except Exception:
        pass

    if sig.get("ema200_dist_pct") is not None:
        ema200 = price / (1 + sig["ema200_dist_pct"]/100)
        levels.append((ema200, "200 EMA"))

    bb_period_data = sig.get("bb_width")
    if bb_period_data is not None:
        try:
            params = {"symbol": SYMBOL, "interval": INTERVAL, "limit": 30}
            r = requests.get(url, params=params, timeout=10)
            df = pd.DataFrame(r.json())
            df["close"] = df[4].astype(float)
            closed = df.iloc[:-1]
            bb_mid = closed["close"].rolling(20).mean().iloc[-1]
            bb_std = closed["close"].rolling(20).std().iloc[-1]
            levels.append((bb_mid + 2*bb_std, "BB upper"))
            levels.append((bb_mid - 2*bb_std, "BB lower"))
            levels.append((bb_mid, "BB mid (20 SMA)"))
        except Exception:
            pass

    step = 1000 if price > 10000 else 50 if price > 1000 else 5 if price > 100 else 0.5
    nearest_below = (price // step) * step
    nearest_above = nearest_below + step
    if abs(price - nearest_below) / price < 0.05:
        levels.append((nearest_below, "round number"))
    if abs(price - nearest_above) / price < 0.05:
        levels.append((nearest_above, "round number"))

    return levels


def fetch_long_short_ratio():
    """Get long/short account ratio from Binance Futures."""
    try:
        url = "https://fapi.binance.com/futures/data/globalLongShortAccountRatio"
        params = {"symbol": SYMBOL, "period": "1h", "limit": 1}
        r = requests.get(url, params=params, timeout=10)
        r.raise_for_status()
        d = r.json()[-1]
        return float(d["longShortRatio"])
    except Exception:
        return 1.0


def fetch_funding_rate():
    """Current 8h perp funding rate as a fraction (0.0001 = 0.01%). +ve = longs pay shorts."""
    try:
        url = "https://fapi.binance.com/fapi/v1/premiumIndex"
        r = requests.get(url, params={"symbol": SYMBOL}, timeout=10)
        r.raise_for_status()
        return float(r.json()["lastFundingRate"])
    except Exception:
        return 0.0


def fetch_mark_price():
    """Binance Futures MARK PRICE — what Lighter perps use for PnL and liquidations.
    Mark price = fair value (weighted across major CEXs), NOT last-traded price.
    Falls back to None on failure; caller should use kline close as backup."""
    try:
        url = "https://fapi.binance.com/fapi/v1/premiumIndex"
        r = requests.get(url, params={"symbol": SYMBOL}, timeout=10)
        r.raise_for_status()
        return float(r.json()["markPrice"])
    except Exception:
        return None


def fetch_orb_reference_window(ref_hour_utc, ref_min_utc, window_minutes):
    """
    Fetch today's ORB reference window: every 5m candle within
    [ref_hour_utc:ref_min_utc, +window_minutes).
    Returns (high, low, range) or None if the window hasn't fully closed yet.
    """
    now_utc = datetime.now(timezone.utc)
    ref_open = now_utc.replace(
        hour=ref_hour_utc, minute=ref_min_utc, second=0, microsecond=0,
    )
    ref_close = ref_open + timedelta(minutes=window_minutes)
    if now_utc < ref_close:
        return None
    try:
        url = "https://fapi.binance.com/fapi/v1/klines"
        n_candles = max(1, (window_minutes + 4) // 5)
        params = {
            "symbol": SYMBOL,
            "interval": "5m",
            "startTime": int(ref_open.timestamp() * 1000),
            "limit": n_candles,
        }
        r = requests.get(url, params=params, timeout=10)
        r.raise_for_status()
        candles = r.json()
        if not candles:
            return None
        highs = [float(c[2]) for c in candles]
        lows = [float(c[3]) for c in candles]
        return max(highs), min(lows), max(highs) - min(lows)
    except Exception:
        return None


def load_orb_config():
    """Read ORB live-override config from orb_config.json. Auto-creates with
    null defaults so user can edit while the bot runs."""
    defaults = {
        "ref_hour_utc": None,
        "ref_min_utc": None,
        "window_minutes": None,
        "ref_high": None,
        "ref_low": None,
        "range_atr_mult": None,
        "tp1_r": None,
        "tp2_r": None,
        "skip_today": False,
    }
    if not os.path.exists(ORB_CONFIG_FILE):
        with open(ORB_CONFIG_FILE, "w") as f:
            json.dump(defaults, f, indent=2)
        return defaults
    try:
        with open(ORB_CONFIG_FILE) as f:
            cfg = json.load(f)
        for k, v in defaults.items():
            cfg.setdefault(k, v)
        return cfg
    except Exception:
        return defaults


def process_orb(state, price, sig, ts_str, ts_ist):
    """
    Manage the Opening Range Breakout strategy. Mutates state['orb'].
    Returns a one-line status string for the tick output.
    """
    cfg = load_orb_config()
    eff_hour    = cfg["ref_hour_utc"]    if cfg["ref_hour_utc"]    is not None else ORB_REF_HOUR_UTC
    eff_min     = cfg["ref_min_utc"]     if cfg["ref_min_utc"]     is not None else ORB_REF_MIN_UTC
    eff_window  = cfg["window_minutes"]  if cfg["window_minutes"]  is not None else ORB_WINDOW_MINUTES
    eff_atrmult = cfg["range_atr_mult"]  if cfg["range_atr_mult"]  is not None else ORB_RANGE_ATR_MULT
    eff_tp1r    = cfg["tp1_r"]           if cfg["tp1_r"]           is not None else ORB_TP1_R
    eff_tp2r    = cfg["tp2_r"]           if cfg["tp2_r"]           is not None else ORB_TP2_R

    orb = state["orb"]
    today_ist = ts_ist.date().isoformat()

    # ---- new day → force-close, then reset ----
    if orb["ref_date"] != today_ist:
        if orb["side"] is not None:
            pnl = orb["size_remaining"] * (
                (price - orb["entry"]) if orb["side"] == "long"
                else (orb["entry"] - price)
            )
            orb["equity"] += pnl
            orb["realized_pnl"] += pnl
            orb["trades"].append({
                "time": ts_str, "side": orb["side"], "entry": orb["entry"],
                "exit": price, "size": orb["size_remaining"], "pnl": pnl,
                "reason": "EOD",
            })
            send_phone(
                f"🚦 ORB EOD close — {SYMBOL}",
                f"{orb['side'].upper()} closed @ ${price:,.2f}\nPnL ${pnl:+.2f}",
                priority="high", tags="vertical_traffic_light",
            )
            print(f"\n  🚦 ORB EOD close: {orb['side'].upper()} @ ${price:,.2f}  PnL ${pnl:+.2f}\n")
        for k, v in {
            "ref_date": today_ist, "ref_high": None, "ref_low": None,
            "ref_range": None, "ref_atr": None,
            "armed": False, "skipped": False,
            "side": None, "entry": None, "sl": None, "tp1": None, "tp2": None,
            "size": 0.0, "size_remaining": 0.0, "tp1_hit": False,
        }.items():
            orb[k] = v

    # honor "skip today" override from orb_config.json
    if cfg["skip_today"] and not orb["skipped"] and orb["side"] is None:
        orb["skipped"] = True
        print("\n  🚦 ORB skipped via orb_config.json (skip_today=true)\n")

    # ---- capture reference window once it has closed (or via manual override) ----
    if orb["ref_high"] is None and not orb["skipped"]:
        if cfg["ref_high"] is not None and cfg["ref_low"] is not None:
            hi = float(cfg["ref_high"])
            lo = float(cfg["ref_low"])
            ref = (hi, lo, hi - lo)
            print(f"\n  🚦 ORB using MANUAL window from orb_config.json: H=${hi:,.2f} L=${lo:,.2f}\n")
        else:
            ref = fetch_orb_reference_window(eff_hour, eff_min, eff_window)
        if ref is not None:
            high, low, rng = ref
            orb["ref_high"] = high
            orb["ref_low"] = low
            orb["ref_range"] = rng
            orb["ref_atr"] = sig["atr"]
            min_range = eff_atrmult * orb["ref_atr"]
            if rng >= min_range:
                orb["armed"] = True
                send_phone(
                    f"🚦 ORB armed — {SYMBOL}",
                    f"Ref H ${high:,.2f}\nRef L ${low:,.2f}\n"
                    f"Range ${rng:.2f}  (ATR ${orb['ref_atr']:.2f})",
                    tags="vertical_traffic_light",
                )
                print(f"\n  🚦 ORB armed: H=${high:,.2f} L=${low:,.2f} range=${rng:.2f}\n")
            else:
                orb["skipped"] = True
                print(f"\n  🚦 ORB skipped: range ${rng:.2f} < {eff_atrmult}×ATR (${min_range:.2f})\n")

    # ---- watch for breakout (only when armed and flat) ----
    if orb["armed"] and orb["side"] is None:
        if price >= orb["ref_high"]:
            entry = price
            sl = orb["ref_low"]
            r = entry - sl
            orb["side"] = "long"
            orb["entry"] = entry
            orb["sl"] = sl
            orb["tp1"] = entry + eff_tp1r * r
            orb["tp2"] = entry + eff_tp2r * r
            orb["size"] = orb["equity"] / entry
            orb["size_remaining"] = orb["size"]
            send_phone(
                f"🚨🟢 ORB LONG FIRED — {SYMBOL}",
                f"Entry ${entry:,.2f}\nSL ${sl:,.2f} (R=${r:.2f})\n"
                f"TP1 ${orb['tp1']:,.2f}  TP2 ${orb['tp2']:,.2f}",
                priority="urgent", tags="rotating_light,green_circle",
            )
            play_alarm("long")
            print(f"\n  🚨🟢 ORB LONG FIRED @ ${entry:,.2f}  SL=${sl:,.2f} TP1=${orb['tp1']:,.2f} TP2=${orb['tp2']:,.2f}  R=${r:.2f}\n")
        elif price <= orb["ref_low"]:
            entry = price
            sl = orb["ref_high"]
            r = sl - entry
            orb["side"] = "short"
            orb["entry"] = entry
            orb["sl"] = sl
            orb["tp1"] = entry - eff_tp1r * r
            orb["tp2"] = entry - eff_tp2r * r
            orb["size"] = orb["equity"] / entry
            orb["size_remaining"] = orb["size"]
            send_phone(
                f"🚨🔴 ORB SHORT FIRED — {SYMBOL}",
                f"Entry ${entry:,.2f}\nSL ${sl:,.2f} (R=${r:.2f})\n"
                f"TP1 ${orb['tp1']:,.2f}  TP2 ${orb['tp2']:,.2f}",
                priority="urgent", tags="rotating_light,red_circle",
            )
            play_alarm("short")
            print(f"\n  🚨🔴 ORB SHORT FIRED @ ${entry:,.2f}  SL=${sl:,.2f} TP1=${orb['tp1']:,.2f} TP2=${orb['tp2']:,.2f}  R=${r:.2f}\n")

    # ---- manage open position ----
    if orb["side"] is not None:
        side = orb["side"]
        if side == "long":
            sl_hit  = price <= orb["sl"]
            tp1_hit = price >= orb["tp1"]
            tp2_hit = price >= orb["tp2"]
        else:
            sl_hit  = price >= orb["sl"]
            tp1_hit = price <= orb["tp1"]
            tp2_hit = price <= orb["tp2"]

        if sl_hit:
            pnl = orb["size_remaining"] * (
                (price - orb["entry"]) if side == "long" else (orb["entry"] - price)
            )
            orb["equity"] += pnl
            orb["realized_pnl"] += pnl
            reason = "SL@BE" if orb["tp1_hit"] else "SL"
            orb["trades"].append({
                "time": ts_str, "side": side, "entry": orb["entry"],
                "exit": price, "size": orb["size_remaining"], "pnl": pnl,
                "reason": reason,
            })
            send_phone(
                f"🚦🛑 ORB stopped — {SYMBOL}",
                f"{side.upper()} @ ${price:,.2f}\nPnL ${pnl:+.2f}  ({reason})",
                priority="high", tags="warning",
            )
            print(f"\n  🚦🛑 ORB SL: {side.upper()} @ ${price:,.2f}  PnL ${pnl:+.2f}  ({reason})\n")
            orb["side"] = None
            orb["armed"] = False        # one-shot: no re-entry today

        elif not orb["tp1_hit"] and tp1_hit:
            close_size = orb["size_remaining"] * ORB_TP1_FRACTION
            pnl = close_size * (
                (price - orb["entry"]) if side == "long" else (orb["entry"] - price)
            )
            orb["equity"] += pnl
            orb["realized_pnl"] += pnl
            orb["size_remaining"] -= close_size
            orb["tp1_hit"] = True
            orb["sl"] = orb["entry"]    # move SL to breakeven
            send_phone(
                f"🚦💰 ORB TP1 — {SYMBOL}",
                f"{side.upper()} TP1 @ ${price:,.2f}\n"
                f"+{ORB_TP1_FRACTION*100:.0f}% closed, PnL ${pnl:+.2f}\n"
                f"SL → breakeven ${orb['sl']:,.2f}",
                priority="high", tags="moneybag",
            )
            print(f"\n  🚦💰 ORB TP1: {side.upper()} {ORB_TP1_FRACTION*100:.0f}% closed @ ${price:,.2f}  PnL ${pnl:+.2f}  SL→BE\n")

        elif orb["tp1_hit"] and tp2_hit:
            pnl = orb["size_remaining"] * (
                (price - orb["entry"]) if side == "long" else (orb["entry"] - price)
            )
            orb["equity"] += pnl
            orb["realized_pnl"] += pnl
            orb["trades"].append({
                "time": ts_str, "side": side, "entry": orb["entry"],
                "exit": price, "size": orb["size_remaining"], "pnl": pnl,
                "reason": "TP2",
            })
            send_phone(
                f"🚦💰 ORB TP2 — {SYMBOL}",
                f"{side.upper()} TP2 @ ${price:,.2f}\nFinal PnL ${pnl:+.2f}",
                priority="high", tags="moneybag",
            )
            print(f"\n  🚦💰 ORB TP2: {side.upper()} closed @ ${price:,.2f}  PnL ${pnl:+.2f}\n")
            orb["side"] = None
            orb["armed"] = False        # one-shot

    # ---- build status line ----
    if orb["side"] is not None:
        dot = "🟢" if orb["side"] == "long" else "🔴"
        upnl = orb["size_remaining"] * (
            (price - orb["entry"]) if orb["side"] == "long" else (orb["entry"] - price)
        )
        stage = "post-TP1" if orb["tp1_hit"] else "live"
        return (f"🚦{dot} ORB {orb['side'].upper()} @ ${orb['entry']:,.2f}  "
                f"SL ${orb['sl']:,.2f}  TP1 ${orb['tp1']:,.2f}  TP2 ${orb['tp2']:,.2f}  "
                f"uPnL ${upnl:+.2f}  ({stage})")
    if orb["skipped"]:
        return f"🚦 ORB skipped today (range ${orb['ref_range']:.2f} too small)"
    if orb["armed"]:
        dist_h = (orb["ref_high"] - price) / price * 100
        dist_l = (price - orb["ref_low"]) / price * 100
        return (f"🚦 ORB armed — H ${orb['ref_high']:,.2f} ({dist_h:+.2f}%)  "
                f"L ${orb['ref_low']:,.2f} ({-dist_l:+.2f}%)  "
                f"equity ${orb['equity']:,.2f}  realised ${orb['realized_pnl']:+.2f}")
    if orb["ref_high"] is None:
        ref_open_utc = datetime.now(timezone.utc).replace(
            hour=eff_hour, minute=eff_min, second=0, microsecond=0,
        )
        ref_close_utc = ref_open_utc + timedelta(minutes=eff_window)
        ist_open  = ref_open_utc.astimezone(IST).strftime("%H:%M")
        ist_close = ref_close_utc.astimezone(IST).strftime("%H:%M")
        return f"🚦 ORB pending (window {ist_open}-{ist_close} IST not yet closed)"
    return "🚦 ORB inactive"


def fetch_24h_stats():
    """Get 24h high/low from Binance Futures."""
    url = "https://fapi.binance.com/fapi/v1/ticker/24hr"
    params = {"symbol": SYMBOL}
    r = requests.get(url, params=params, timeout=10)
    r.raise_for_status()
    d = r.json()
    return {
        "high": float(d["highPrice"]),
        "low": float(d["lowPrice"]),
        "change_pct": float(d["priceChangePercent"]),
    }


def fetch_prev_day_levels():
    """Get yesterday's daily candle high/low (the 'day's range')."""
    url = "https://fapi.binance.com/fapi/v1/klines"
    params = {"symbol": SYMBOL, "interval": "1d", "limit": 2}
    r = requests.get(url, params=params, timeout=10)
    r.raise_for_status()
    candles = r.json()
    prev = candles[-2]

    
    return {
        "pdh": float(prev[2]),
        "pdl": float(prev[3]),
        "open_time": int(prev[0]),
    }


def load_state():
    defaults = {
        "equity": STARTING_CASH,
        "position_side": None,
        "position_entry": None,
        "position_size": 0.0,
        "last_state": None,
        "state_since": None,
        "last_gap_abs": None,
        "trades": [],
        "low_zone_alerted": False,
        "high_zone_alerted": False,
        "pdh_break_alerted": False,
        "pdl_break_alerted": False,
        "my_pos_profit_alerted_at_entry": None,
        "last_summary_at": 0,
        "last_candle_time": None,
        "orb": {
            "ref_date": None, "ref_high": None, "ref_low": None,
            "ref_range": None, "ref_atr": None,
            "armed": False, "skipped": False,
            "side": None, "entry": None, "sl": None, "tp1": None, "tp2": None,
            "size": 0.0, "size_remaining": 0.0, "tp1_hit": False,
            "equity": STARTING_CASH, "realized_pnl": 0.0, "trades": [],
        },
    }
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE) as f:
            saved = json.load(f)
        for k, v in defaults.items():
            saved.setdefault(k, v)
        # ensure all sub-keys of nested dicts exist (forward-compat)
        if isinstance(saved.get("orb"), dict):
            for sk, sv in defaults["orb"].items():
                saved["orb"].setdefault(sk, sv)
        return saved
    return defaults


def close_position(state, price):
    if state["position_side"] is None:
        return 0.0
    size = state["position_size"]
    entry = state["position_entry"]
    if state["position_side"] == "long":
        pnl = size * (price - entry)
    else:
        pnl = size * (entry - price)
    fee = size * price * FEE
    state["equity"] += pnl - fee
    state["position_side"] = None
    state["position_entry"] = None
    state["position_size"] = 0.0
    return pnl - fee


def open_position(state, side, price):
    fee = state["equity"] * FEE
    state["equity"] -= fee
    state["position_size"] = state["equity"] / price
    state["position_side"] = side
    state["position_entry"] = price


def unrealized_pnl(state, price):
    if state["position_side"] is None:
        return 0.0
    size = state["position_size"]
    entry = state["position_entry"]
    if state["position_side"] == "long":
        return size * (price - entry)
    else:
        return size * (entry - price)


def save_state(state):
    with open(STATE_FILE, "w") as f:
        json.dump(state, f, indent=2, default=str)


def load_my_position():
    """Read user's real Lighter position from JSON (editable while bot runs)."""
    if not os.path.exists(MY_POSITION_FILE):
        with open(MY_POSITION_FILE, "w") as f:
            json.dump({"entry": None, "side": None, "size": None}, f, indent=2)
        return {"entry": None, "side": None, "size": None}
    try:
        with open(MY_POSITION_FILE) as f:
            return json.load(f)
    except Exception:
        return {"entry": None, "side": None, "size": None}


def load_my_trades():
    if os.path.exists(MY_TRADES_FILE):
        with open(MY_TRADES_FILE) as f:
            return json.load(f)
    return {"trades": [], "realized_pnl": 0.0}


def save_my_trades(data):
    with open(MY_TRADES_FILE, "w") as f:
        json.dump(data, f, indent=2, default=str)


def format_duration(seconds):
    if seconds < 3600:
        return f"{int(seconds/60)}m"
    if seconds < 86400:
        h = seconds / 3600
        return f"{h:.1f}h"
    d = seconds / 86400
    return f"{d:.1f}d"


def run():
    print("=" * 80)
    print(f"  LIVE PAPER TRADING — {SYMBOL}  ({INTERVAL} MA{SHORT_WINDOW}/MA{LONG_WINDOW})")
    print(f"  Uses Binance Futures MARK PRICE")
    print(f"  Starting cash : ${STARTING_CASH}    Press Ctrl+C to stop")
    print("=" * 80)

    state = load_state()
    my_trades = load_my_trades()
    my_pos_last = load_my_position()

    pos_str = f"{state['position_side'].upper()} {state['position_size']:.6f} @ ${state['position_entry']:,.2f}" if state["position_side"] else "FLAT"
    print(f"  Loaded state  : equity=${state['equity']:,.2f}  position={pos_str}"
          f"  trades={len(state['trades'])}")
    print(f"  Your trades   : {len(my_trades['trades'])} closed, realized P/L=${my_trades['realized_pnl']:+.2f}")
    print(f"  Edit {MY_POSITION_FILE} to open/close real Lighter trades.\n")

    send_telegram(f"🤖 *Crypto Bot Started*\nWatching {SYMBOL} on mark price")
    send_phone(f"🤖 Bot started — {SYMBOL}",
               f"Live paper trading + real trade tracking started.\n"
               f"You'll get status updates every {SUMMARY_INTERVAL_SECONDS//60} min.",
               tags="robot")

    try:
        while True:
            try:
                sig = fetch_signal()
                price = sig["price"]
                ma_s = sig["ma_short"]
                ma_l = sig["ma_long"]
                market = sig["state"]
                atr = sig["atr"]
                vol_ratio = sig["vol_ratio"]
                momentum_6h = sig["momentum_6h"]
                bb_squeeze = sig["bb_squeeze"]
                bb_pos = sig["bb_pos"]
                bb_width = sig["bb_width"]
                macd_hist = sig["macd_hist"]
                macd_growing = sig["macd_growing"]
                ema200_dist = sig["ema200_dist_pct"]
                rsi = sig["rsi"]
                last_closed = sig["last_closed_time"]

                stats = fetch_24h_stats()
                pd_levels = fetch_prev_day_levels()
                ls_ratio = fetch_long_short_ratio()
                funding_rate = fetch_funding_rate()
                my_pos = load_my_position()
            except Exception as e:
                
                print(f"  [warn] {e}")
                time.sleep(CHECK_EVERY_SECONDS)
                continue

            day_range = pd_levels["pdh"] - pd_levels["pdl"]
            zone_size = day_range * ZONE_PCT
            low_zone_top = pd_levels["pdl"] + zone_size
            high_zone_bot = pd_levels["pdh"] - zone_size
            in_low_zone = price <= low_zone_top
            in_high_zone = price >= high_zone_bot

            broke_pdh = price > pd_levels["pdh"]
            broke_pdl = price < pd_levels["pdl"]

            if broke_pdh and not state.get("pdh_break_alerted"):
                print("\n" + "=" * 80)
                print(f"  🚀 BROKE ABOVE PDH ${pd_levels['pdh']:,.2f} → now ${price:,.2f}")
                print("=" * 80 + "\n")
                play_sound("buy")
                send_phone(f"🚀 PDH Break — {SYMBOL}",
                           f"Price ${price:,.2f}\nBroke above PDH ${pd_levels['pdh']:,.2f}\nBullish breakout — consider LONG / continuation",
                           priority="high", tags="rocket")
                state["pdh_break_alerted"] = True
            elif not broke_pdh:
                state["pdh_break_alerted"] = False

            if broke_pdl and not state.get("pdl_break_alerted"):
                print("\n" + "=" * 80)
                print(f"  ⚠️  BROKE BELOW PDL ${pd_levels['pdl']:,.2f} → now ${price:,.2f}")
                print("=" * 80 + "\n")
                play_sound("sell")
                send_phone(f"⚠️ PDL Break — {SYMBOL}",
                           f"Price ${price:,.2f}\nBroke below PDL ${pd_levels['pdl']:,.2f}\nBearish breakdown — consider SHORT / continuation",
                           priority="high", tags="warning")
                state["pdl_break_alerted"] = True
            elif not broke_pdl:
                state["pdl_break_alerted"] = False

            if in_low_zone and not state["low_zone_alerted"]:
                print("\n" + "=" * 80)
                print(f"  🟢 NEAR DAY LOW — within ${zone_size:.2f} of PDL ${pd_levels['pdl']:,.2f}")
                print(f"     range=${day_range:.2f}  threshold=${low_zone_top:,.2f}  current=${price:,.2f}")
                print("=" * 80 + "\n")
                play_sound("buy")
                send_phone(f"🟢 Near Day Low — {SYMBOL}",
                           f"Price ${price:,.2f}\nPDL ${pd_levels['pdl']:,.2f} + ${zone_size:.2f} (15% of range ${day_range:.2f})\nConsider LONG",
                           priority="high", tags="green_circle")
                state["low_zone_alerted"] = True
            elif not in_low_zone:
                state["low_zone_alerted"] = False

            if in_high_zone and not state["high_zone_alerted"]:
                print("\n" + "=" * 80)
                print(f"  🔴 NEAR DAY HIGH — within ${zone_size:.2f} of PDH ${pd_levels['pdh']:,.2f}")
                print(f"     range=${day_range:.2f}  threshold=${high_zone_bot:,.2f}  current=${price:,.2f}")
                print("=" * 80 + "\n")
                play_sound("sell")
                send_phone(f"🔴 Near Day High — {SYMBOL}",
                           f"Price ${price:,.2f}\nPDH ${pd_levels['pdh']:,.2f} − ${zone_size:.2f} (15% of range ${day_range:.2f})\nConsider SHORT",
                           priority="high", tags="red_circle")
                state["high_zone_alerted"] = True
            elif not in_high_zone:
                state["high_zone_alerted"] = False

            ts_now = datetime.now(timezone.utc)
            ts_str = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")

            prev_entry = my_pos_last.get("entry")
            curr_entry = my_pos.get("entry")

            if prev_entry and not curr_entry:
                side = my_pos_last.get("side")
                size = my_pos_last.get("size") or 0
                user_exit = my_pos.get("exit_price")
                exit_price_used = user_exit if user_exit else price
                source = "your fill" if user_exit else "live market"
                if side == "long":
                    pnl = size * (exit_price_used - prev_entry)
                else:
                    pnl = size * (prev_entry - exit_price_used)
                my_trades["trades"].append({
                    "time": ts_str, "side": side, "entry": prev_entry,
                    "exit": exit_price_used, "size": size, "pnl": pnl,
                    "exit_source": source,
                })
                my_trades["realized_pnl"] += pnl
                save_my_trades(my_trades)
                state["my_pos_profit_alerted_at_entry"] = None  # re-arm +1.5% alert for next trade
                print(f"\n  📝 REAL TRADE CLOSED: {side.upper()} {size:.6f} @ entry=${prev_entry:,.2f} → exit=${exit_price_used:,.2f} ({source})  PnL=${pnl:+.2f}\n")
                send_phone(f"📝 Real trade closed — {SYMBOL}",
                           f"{side.upper()} {size:.6f} BTC\nEntry ${prev_entry:,.2f} → Exit ${exit_price_used:,.2f} ({source})\nPnL ${pnl:+.2f}",
                           priority="high", tags="memo")
            elif not prev_entry and curr_entry:
                print(f"\n  📝 REAL TRADE OPENED: {my_pos['side'].upper()} {my_pos.get('size','?')} @ ${curr_entry:,.2f}\n")
                send_phone(f"📝 Real trade opened — {SYMBOL}",
                           f"{my_pos['side'].upper()} {my_pos.get('size','?')} BTC @ ${curr_entry:,.2f}",
                           tags="memo")

            my_pos_last = my_pos

            gap = ma_s - ma_l
            gap_pct = (gap / ma_l) * 100
            gap_abs = abs(gap)

            if state["last_gap_abs"] is None:
                gap_trend = "→"
            elif gap_abs > state["last_gap_abs"]:
                gap_trend = "↑ widening"
            elif gap_abs < state["last_gap_abs"]:
                gap_trend = "↓ narrowing"
            else:
                gap_trend = "→ flat"
            state["last_gap_abs"] = gap_abs

            action = ""
            state_changed = False

            new_candle = state.get("last_candle_time") != last_closed

            if state["last_state"] is None:
                state["last_state"] = market
                state["state_since"] = ts_now.isoformat()
                state["last_candle_time"] = last_closed
                if market == "bull":
                    open_position(state, "long", price)
                    action = f"🟢 OPEN LONG @ ${price:,.2f}"
                else:
                    open_position(state, "short", price)
                    action = f"🔴 OPEN SHORT @ ${price:,.2f}"
                state["trades"].append({"time": ts_str, "type": action.split()[1] + " " + action.split()[2], "price": price})
            elif market != state["last_state"] and new_candle:
                realized = close_position(state, price)
                state["trades"].append({"time": ts_str, "type": "CLOSE", "price": price, "pnl": realized})

                if market == "bull":
                    open_position(state, "long", price)
                    action = f"🔄🟢 FLIP → LONG @ ${price:,.2f}  (closed PnL: ${realized:+.2f})"
                    send_telegram(f"🟢 *LONG — {SYMBOL}*\nPrice: `${price:,.2f}`\n"
                                  f"Closed PnL: ${realized:+.2f}\n"
                                  f"➡️ Open *LONG* on Lighter")
                    send_phone(f"🟢 LONG — {SYMBOL}",
                               f"Open LONG @ ${price:,.2f}\nClosed: ${realized:+.2f}",
                               priority="high", tags="green_circle")
                    play_sound("buy")
                else:
                    open_position(state, "short", price)
                    action = f"🔄🔴 FLIP → SHORT @ ${price:,.2f}  (closed PnL: ${realized:+.2f})"
                    send_telegram(f"🔴 *SHORT — {SYMBOL}*\nPrice: `${price:,.2f}`\n"
                                  f"Closed PnL: ${realized:+.2f}\n"
                                  f"➡️ Open *SHORT* on Lighter")
                    send_phone(f"🔴 SHORT — {SYMBOL}",
                               f"Open SHORT @ ${price:,.2f}\nClosed: ${realized:+.2f}",
                               priority="high", tags="red_circle")
                    play_sound("sell")

                state["last_state"] = market
                state["state_since"] = ts_now.isoformat()
                state["last_candle_time"] = last_closed

            save_state(state)

            if state["state_since"]:
                try:
                    raw = state["state_since"].replace(" IST", "")
                    since_dt = datetime.fromisoformat(raw)
                    if since_dt.tzinfo is None:
                        since_dt = since_dt.replace(tzinfo=timezone.utc)
                    duration = (ts_now - since_dt).total_seconds()
                    duration_str = format_duration(duration)
                except Exception:
                    duration_str = "—"
            else:
                duration_str = "—"

            upnl = unrealized_pnl(state, price)
            portfolio = state["equity"] + upnl
            profit = portfolio - STARTING_CASH
            emoji = "📈" if market == "bull" else "📉"

            if state["position_side"] == "long":
                holding = f"LONG {state['position_size']:.6f} BTC @ ${state['position_entry']:,.2f} (uPnL ${upnl:+.2f})"
            elif state["position_side"] == "short":
                holding = f"SHORT {state['position_size']:.6f} BTC @ ${state['position_entry']:,.2f} (uPnL ${upnl:+.2f})"
            else:
                holding = f"FLAT (${state['equity']:,.2f})"

            if action:
                print("\n" + "=" * 80)
                print(f"  {action}")
                print("=" * 80 + "\n")
                print("\a", end="", flush=True)

            zone_label = ""
            if in_low_zone:
                zone_label = "  🟢 LOW-zone"
            elif in_high_zone:
                zone_label = "  🔴 HIGH-zone"

            range_pct = ((price - pd_levels["pdl"]) / day_range * 100) if day_range > 0 else 0

            score = 0
            reasons = []

            if market == "bull":
                score += 1
                reasons.append("MA bull")
            else:
                score -= 1
                reasons.append("MA bear")

            if gap_trend == "↑ widening":
                score += 1 if market == "bull" else -1
                reasons.append("trend strengthening")
            elif gap_trend == "↓ narrowing":
                score -= 1 if market == "bull" else 1
                reasons.append("trend weakening")

            vol_tier = sig["vol_tier"]
            vol_trend_ratio = sig["vol_trend_ratio"]
            last_candle_bull = sig["last_candle_bull"]
            vol_dir = 1 if last_candle_bull else -1
            vol_dir_label = "bull" if last_candle_bull else "bear"
            vol_rising = vol_trend_ratio > 1.15
            vol_falling = vol_trend_ratio < 0.85
            vol_aligns_ma = (last_candle_bull and market == "bull") or (not last_candle_bull and market == "bear")

            if vol_tier == "extreme":
                pts = 3 * vol_dir
                if vol_aligns_ma:
                    pts = int(pts * 1.0)
                else:
                    pts = pts // 2  # divergent extreme = potential reversal, half weight
                score += pts
                tag = "" if vol_aligns_ma else " (divergent!)"
                reasons.append(f"vol EXTREME {vol_ratio:.1f}x {vol_dir_label}{tag} ×{abs(pts)}")
            elif vol_tier == "surge":
                base = 3 if vol_rising else 2
                pts = base * vol_dir
                score += pts
                rise = "↑" if vol_rising else ""
                reasons.append(f"vol surge {vol_ratio:.1f}x{rise} {vol_dir_label} ×{abs(pts)}")
            elif vol_tier == "low":
                reasons.append(f"low vol {vol_ratio:.1f}x — weak conviction")
            elif vol_falling:
                reasons.append(f"vol fading {vol_trend_ratio:.2f}x — move losing fuel")

            # ===== FLOW (the technical layer) =====
            delta_pct = sig["delta_pct"]
            if delta_pct >= 30:
                score += 2; reasons.append(f"Δ +{delta_pct:.0f}% buy aggression ×2")
            elif delta_pct <= -30:
                score -= 2; reasons.append(f"Δ {delta_pct:.0f}% sell aggression ×2")
            elif delta_pct >= 15:
                score += 1; reasons.append(f"Δ +{delta_pct:.0f}% buyers")
            elif delta_pct <= -15:
                score -= 1; reasons.append(f"Δ {delta_pct:.0f}% sellers")

            if sig["cvd_trend"] == "up":
                score += 1; reasons.append("CVD↑ 10-bar (sustained buying)")
            elif sig["cvd_trend"] == "down":
                score -= 1; reasons.append("CVD↓ 10-bar (sustained selling)")

            obv_chg = sig["obv_change_pct"]
            if sig["bearish_div"]:
                score -= 2; reasons.append(f"OBV BEAR DIV (price↑ flow↓) ×2")
            elif sig["bullish_div"]:
                score += 2; reasons.append(f"OBV BULL DIV (price↓ flow↑) ×2")
            elif obv_chg >= 5:
                score += 1; reasons.append(f"OBV +{obv_chg:.0f}% confirms")
            elif obv_chg <= -5:
                score -= 1; reasons.append(f"OBV {obv_chg:.0f}% confirms")

            if sig["bull_climax"]:
                score -= 2; reasons.append("BULL CLIMAX (exhaustion top?) ×2")
            elif sig["bear_climax"]:
                score += 2; reasons.append("BEAR CLIMAX (exhaustion bottom?) ×2")

            if sig["absorption"]:
                reasons.append(f"absorption: {vol_ratio:.1f}x vol but small body")

            mfi = sig["mfi"]
            if mfi >= 80:
                score -= 1; reasons.append(f"MFI {mfi:.0f} overbought (vol-weighted)")
            elif mfi <= 20:
                score += 1; reasons.append(f"MFI {mfi:.0f} oversold (vol-weighted)")

            if momentum_6h >= 1.5:
                score += 1
                reasons.append(f"+{momentum_6h:.1f}% 6h mom")
            elif momentum_6h <= -1.5:
                score -= 1
                reasons.append(f"{momentum_6h:.1f}% 6h mom")

            if range_pct < 30:
                score += 1
                reasons.append("near day low")
            elif range_pct > 70:
                score -= 1
                reasons.append("near day high")

            if broke_pdh:
                score += 1
                reasons.append("broke PDH")
            elif broke_pdl:
                score -= 1
                reasons.append("broke PDL")

            macd_streak = sig.get("macd_streak", 1)
            macd_strength = sig.get("macd_strength", 1.0)

            if sig.get("macd_line_cross_up"):
                score += 3
                reasons.append("MACD line ⤴ 0 (trend turn↑) ×3")
            elif sig.get("macd_line_cross_down"):
                score -= 3
                reasons.append("MACD line ⤵ 0 (trend turn↓) ×3")
            elif sig.get("macd_cross_up"):
                score += 3
                reasons.append("MACD/sig bull cross ×3")
            elif sig.get("macd_cross_down"):
                score -= 3
                reasons.append("MACD/sig bear cross ×3")
            elif macd_hist > 0:
                if macd_growing:
                    base = 2
                    if macd_strength >= 1.5: base += 1   # unusually strong vs recent
                    if macd_streak >= 3: base += 1       # sustained acceleration
                    score += base
                    reasons.append(f"MACD bull↑ s{macd_streak} str{macd_strength:.1f}x ×{base}")
                else:
                    reasons.append(f"MACD bull fading (str{macd_strength:.1f}x)")
            else:
                if not macd_growing:
                    base = 2
                    if macd_strength >= 1.5: base += 1
                    if macd_streak >= 3: base += 1
                    score -= base
                    reasons.append(f"MACD bear↓ s{macd_streak} str{macd_strength:.1f}x ×{base}")
                else:
                    reasons.append(f"MACD bear fading (str{macd_strength:.1f}x)")

            if bb_pos == "above_upper":
                reasons.append("above BB (overext)")
            elif bb_pos == "below_lower":
                reasons.append("below BB (overext)")
            if bb_squeeze:
                reasons.append("BB squeeze")

            if ema200_dist is not None:
                if ema200_dist > 8:
                    score -= 1
                    reasons.append(f"+{ema200_dist:.1f}% over 200EMA (stretched)")
                elif ema200_dist < -8:
                    score += 1
                    reasons.append(f"{ema200_dist:.1f}% under 200EMA (stretched)")

            if ls_ratio > 2.0:
                score -= 1
                reasons.append(f"L/S {ls_ratio:.2f} longs crowded")
            elif ls_ratio < 0.5:
                score += 1
                reasons.append(f"L/S {ls_ratio:.2f} shorts crowded")

            if rsi > 75:
                score -= 1
                reasons.append(f"RSI {rsi:.0f} overbought")
            elif rsi < 25:
                score += 1
                reasons.append(f"RSI {rsi:.0f} oversold")

            funding_pct = funding_rate * 100
            if funding_rate > 0.0003:
                score -= 1
                reasons.append(f"fund {funding_pct:+.3f}% longs paying")
            elif funding_rate < -0.0001:
                score += 1
                reasons.append(f"fund {funding_pct:+.3f}% shorts paying")

            if score >= 3:
                rec = "💪🟢 STRONG LONG"
            elif score >= 1:
                rec = "🟢 LONG OK"
            elif score <= -3:
                rec = "💪🔴 STRONG SHORT"
            elif score <= -1:
                rec = "🔴 SHORT OK"
            else:
                rec = "⏸️ WAIT (mixed)"

            current_side = state["position_side"]
            if current_side == "long" and score < 0:
                rec += "  ⚠️ exit your LONG?"
            elif current_side == "short" and score > 0:
                rec += "  ⚠️ exit your SHORT?"

            if my_pos.get("entry"):
                me_pnl = (price - my_pos["entry"]) / my_pos["entry"] * 100
                if my_pos["side"] == "short":
                    me_pnl = -me_pnl
                my_col = f"MY {my_pos['side'].upper()} @ ${my_pos['entry']:,.2f} ({me_pnl:+.2f}%)"
            else:
                my_col = "MY flat"

            vol_tag = " 🔊" if vol_ratio >= 1.5 else (" 🔇" if vol_ratio <= 0.5 else "")
            mom_tag = " 🚀" if momentum_6h >= 1.5 else (" 📉" if momentum_6h <= -1.5 else "")
            ema_str = f"EMA200 {ema200_dist:+.1f}%" if ema200_dist is not None else "EMA200 —"
            bb_str = f"BB {bb_pos.replace('_', ' ')}{' SQZ' if bb_squeeze else ''}"
            macd_arrow = "↑" if macd_growing else "↓"
            macd_event = ""
            if sig.get("macd_line_cross_up"):  macd_event = " ⤴0"
            elif sig.get("macd_line_cross_down"): macd_event = " ⤵0"
            elif sig.get("macd_cross_up"):     macd_event = " ⤴sig"
            elif sig.get("macd_cross_down"):   macd_event = " ⤵sig"
            macd_extra = f" s{sig['macd_streak']} str{sig['macd_strength']:.1f}x{macd_event}"
            vol_dir_lbl = "🟢" if sig["last_candle_bull"] else "🔴"
            vol_trend_lbl = "↑" if sig["vol_trend_ratio"] > 1.15 else ("↓" if sig["vol_trend_ratio"] < 0.85 else "→")
            vol_extra = f" [{sig['vol_tier']} {vol_dir_lbl} trend{vol_trend_lbl}]"

            cvd_arrow = {"up": "↑", "down": "↓", "flat": "→"}[sig["cvd_trend"]]
            obv_arrow = "↑" if sig["obv_change_pct"] > 0 else "↓"
            flow_flags = []
            if sig["bearish_div"]: flow_flags.append("BEAR-DIV")
            if sig["bullish_div"]: flow_flags.append("BULL-DIV")
            if sig["bull_climax"]: flow_flags.append("BULL-CLIMAX")
            if sig["bear_climax"]: flow_flags.append("BEAR-CLIMAX")
            if sig["absorption"]: flow_flags.append("ABSORB")
            flag_str = "  ⚠️ " + " | ".join(flow_flags) if flow_flags else ""

            print(f"[{ts_str}]  ${price:,.2f}  {emoji} {market.upper()} {duration_str}  gap ${gap:+.2f} {gap_trend}")
            print(f"    MAs     MA9 ${ma_s:,.2f}  MA30 ${ma_l:,.2f}")
            print(f"    Mom     Vol {vol_ratio:.2f}x{vol_tag}{vol_extra}   6h {momentum_6h:+.2f}%{mom_tag}   RSI {rsi:.0f}   MACD {macd_hist:+.2f}{macd_arrow}{macd_extra}")
            print(f"    Flow    Δ {sig['delta_pct']:+.0f}%  CVD{cvd_arrow}  OBV{obv_arrow} {sig['obv_change_pct']:+.1f}%  MFI {sig['mfi']:.0f}{flag_str}")
            print(f"    Other   {bb_str}   {ema_str}   L/S {ls_ratio:.2f}   Fund {funding_pct:+.3f}%")
            print(f"    Range   PDH ${pd_levels['pdh']:,.2f}  PDL ${pd_levels['pdl']:,.2f}   pos {range_pct:.0f}%{zone_label}")
            print(f"    Bot     {holding}   {my_col}   P/L ${profit:+.2f}")
            top_reasons = reasons[:6]
            more = f"  (+{len(reasons)-6} more)" if len(reasons) > 6 else ""
            print(f"    ➡️  {rec}  (score {score:+d})")
            print(f"        {' • '.join(top_reasons)}{more}")

            # ORB ("Traffic Light") strategy — runs in parallel with the MA9/MA30 system
            orb_status = process_orb(state, price, sig, ts_str, datetime.now(IST))
            print(f"    {orb_status}")
            save_state(state)

            if my_pos.get("entry"):
                me = my_pos["entry"]
                me_side = my_pos.get("side", "long")
                me_size = my_pos.get("size") or 0

                if abs(score) >= 3:
                    tp_mult, sl_mult = 2.0, 1.0
                elif abs(score) >= 2:
                    tp_mult, sl_mult = 1.5, 1.0
                elif abs(score) >= 1:
                    tp_mult, sl_mult = 1.0, 1.0
                else:
                    tp_mult, sl_mult = 0.75, 0.75

                my_tp = my_pos.get("my_tp")
                my_sl = my_pos.get("my_sl")

                if me_side == "long":
                    if range_pct >= 80: tp_mult *= 0.6
                    elif range_pct <= 20: tp_mult *= 1.3

                    tp_atr = me + tp_mult * atr
                    sl_atr = me - sl_mult * atr

                    if pd_levels["pdh"] > me:
                        tp = min(tp_atr, pd_levels["pdh"]) if tp_atr > pd_levels["pdh"] * 1.002 else tp_atr
                    else:
                        tp = tp_atr

                    sl = max(sl_atr, pd_levels["pdl"] * 0.998) if pd_levels["pdl"] < me else sl_atr

                    if my_tp: tp = my_tp
                    if my_sl: sl = my_sl

                    u_pnl_pct = (price - me) / me * 100
                    u_pnl_dollar = me_size * (price - me) if me_size else 0
                    tp_pct = (tp - me) / me * 100
                    sl_pct = (sl - me) / me * 100
                    remaining_to_tp = (tp - price) / price * 100

                    if score <= -2:
                        best_move = "🚨 EXIT NOW — indicators flipped bearish"
                    elif score <= 0:
                        best_move = "⚠️ CLOSE or tighten stop — trend weakening"
                    elif price >= tp:
                        best_move = "💰 HIT TP — close now"
                    elif price <= sl:
                        best_move = "🛑 HIT SL — cut loss now"
                    elif range_pct >= 85:
                        best_move = "💰 TAKE PROFIT — near resistance"
                    elif u_pnl_pct >= 0.5 and gap_trend == "↓ narrowing":
                        best_move = "💰 SCALP TP — you're up, momentum fading"
                    elif u_pnl_pct >= 0.3 and score >= 2:
                        best_move = "🎯 MOVE STOP TO BREAKEVEN — lock in risk"
                    elif score >= 3:
                        best_move = "✊ HOLD STRONG — all signals align"
                    else:
                        best_move = "✅ HOLD — conditions supportive"
                else:
                    if range_pct <= 20: tp_mult *= 0.6
                    elif range_pct >= 80: tp_mult *= 1.3

                    tp_atr = me - tp_mult * atr
                    sl_atr = me + sl_mult * atr

                    if pd_levels["pdl"] < me:
                        tp = max(tp_atr, pd_levels["pdl"]) if tp_atr < pd_levels["pdl"] * 0.998 else tp_atr
                    else:
                        tp = tp_atr

                    sl = min(sl_atr, pd_levels["pdh"] * 1.002) if pd_levels["pdh"] > me else sl_atr

                    if my_tp: tp = my_tp
                    if my_sl: sl = my_sl

                    u_pnl_pct = (me - price) / me * 100
                    u_pnl_dollar = me_size * (me - price) if me_size else 0
                    tp_pct = (me - tp) / me * 100
                    sl_pct = (sl - me) / me * 100
                    remaining_to_tp = (price - tp) / price * 100

                    if score >= 2:
                        best_move = "🚨 EXIT NOW — indicators flipped bullish"
                    elif score >= 0:
                        best_move = "⚠️ CLOSE or tighten stop — trend weakening"
                    elif price <= tp:
                        best_move = "💰 HIT TP — close now"
                    elif price >= sl:
                        best_move = "🛑 HIT SL — cut loss now"
                    elif range_pct <= 15:
                        best_move = "💰 TAKE PROFIT — near support"
                    elif u_pnl_pct >= 0.5 and gap_trend == "↓ narrowing":
                        best_move = "💰 SCALP TP — you're up, momentum fading"
                    elif u_pnl_pct >= 0.3 and score <= -2:
                        best_move = "🎯 MOVE STOP TO BREAKEVEN — lock in risk"
                    elif score <= -3:
                        best_move = "✊ HOLD STRONG — all signals align"
                    else:
                        best_move = "✅ HOLD — conditions supportive"

                size_usd_label = f" (${my_pos.get('size_usd', 0):.2f})" if my_pos.get('size_usd') else ""
                tp_src = "👤" if my_tp else "🤖"
                sl_src = "👤" if my_sl else "🤖"
                print(f"           👤 YOUR {me_side.upper()} @ ${me:,.2f}{size_usd_label}  "
                      f"{tp_src}TP ${tp:,.2f} ({tp_pct:+.2f}%)  "
                      f"{sl_src}SL ${sl:,.2f} ({sl_pct:+.2f}%)  "
                      f"uPnL price {u_pnl_pct:+.2f}% / margin {u_pnl_pct*MY_TRADE_LEVERAGE:+.2f}% (${u_pnl_dollar:+.2f})  "
                      f"lifetime: ${my_trades['realized_pnl']:+.2f}")
                print(f"           🎯 BEST MOVE NOW: {best_move}")
                print(f"           📏 ATR=${atr:.2f}  R:R=1:{abs(tp_pct/sl_pct):.2f}  "
                      f"({remaining_to_tp:+.2f}% to TP)")

                # One-shot +1.5% profit alert on LEVERAGED (margin) PnL — re-arms when trade closes
                levered_pnl_pct = u_pnl_pct * MY_TRADE_LEVERAGE
                if (levered_pnl_pct >= MY_TRADE_PROFIT_ALERT_PCT
                        and state.get("my_pos_profit_alerted_at_entry") != me):
                    send_phone(
                        f"💰 +{levered_pnl_pct:.2f}% margin — {SYMBOL}",
                        f"YOUR {me_side.upper()} @ ${me:,.2f} ({MY_TRADE_LEVERAGE}x)\n"
                        f"Now ${price:,.2f}  (price {u_pnl_pct:+.2f}% → margin {levered_pnl_pct:+.2f}%)\n"
                        f"PnL ${u_pnl_dollar:+.2f}\n"
                        f"Hit your {MY_TRADE_PROFIT_ALERT_PCT}% margin mark — "
                        f"consider scalping TP or moving SL to BE",
                        priority="high", tags="moneybag",
                    )
                    play_sound("buy")
                    print(f"\n  💰 +{MY_TRADE_PROFIT_ALERT_PCT}% MARGIN ALERT FIRED  "
                          f"price {u_pnl_pct:+.2f}% × {MY_TRADE_LEVERAGE}x = {levered_pnl_pct:+.2f}%\n")
                    state["my_pos_profit_alerted_at_entry"] = me

                lvls = compute_levels(price, sig, stats, pd_levels)
                resistances = sorted(set([(round(l[0], 2), l[1]) for l in lvls if l[0] > price]),
                                     key=lambda x: x[0])[:5]
                supports = sorted(set([(round(l[0], 2), l[1]) for l in lvls if l[0] < price]),
                                  key=lambda x: -x[0])[:5]
                if resistances:
                    print(f"           📈 RESISTANCE above (closest first):")
                    for lv, name in resistances:
                        diff_pct = (lv - price) / price * 100
                        print(f"              ${lv:,.2f}  (+{diff_pct:.2f}%)  — {name}")
                if supports:
                    print(f"           📉 SUPPORT below (closest first):")
                    for lv, name in supports:
                        diff_pct = (lv - price) / price * 100
                        print(f"              ${lv:,.2f}  ({diff_pct:.2f}%)  — {name}")

            if state["position_side"] and state["position_entry"]:
                entry = state["position_entry"]
                side = state["position_side"]

                if side == "long":
                    tp_level = pd_levels["pdh"]
                    tp_pct_total = (tp_level - entry) / entry * 100
                    current_pct = (price - entry) / entry * 100
                    remaining_pct = (tp_level - price) / price * 100

                    if score <= 0:
                        tp_advice = "⚠️ exit NOW — trend weakening"
                    elif range_pct >= 85:
                        tp_advice = "💰 scalp TP soon — near resistance / overbought"
                    elif score >= 3:
                        tp_advice = f"🚀 hold for full PDH target"
                    else:
                        tp_advice = "hold, watching"

                    print(f"           💰 LONG TP: PDH ${tp_level:,.2f} "
                          f"(+{tp_pct_total:.2f}% total from entry, "
                          f"you're at +{current_pct:.2f}%, "
                          f"+{remaining_pct:.2f}% left)  —  {tp_advice}")

                else:
                    tp_level = pd_levels["pdl"]
                    tp_pct_total = (entry - tp_level) / entry * 100
                    current_pct = (entry - price) / entry * 100
                    remaining_pct = (price - tp_level) / price * 100

                    if score >= 0:
                        tp_advice = "⚠️ exit NOW — trend weakening"
                    elif range_pct <= 15:
                        tp_advice = "💰 scalp TP soon — near support / oversold"
                    elif score <= -3:
                        tp_advice = f"🚀 hold for full PDL target"
                    else:
                        tp_advice = "hold, watching"

                    print(f"           💰 SHORT TP: PDL ${tp_level:,.2f} "
                          f"(+{tp_pct_total:.2f}% total from entry, "
                          f"you're at +{current_pct:.2f}%, "
                          f"+{remaining_pct:.2f}% left)  —  {tp_advice}")

            now_secs = time.time()
            if now_secs - state.get("last_summary_at", 0) >= SUMMARY_INTERVAL_SECONDS:
                ema_part = f"  EMA200: {ema200_dist:+.1f}%" if ema200_dist is not None else ""
                flow_part = ""
                if flow_flags:
                    flow_part = f"\n⚠️ {' | '.join(flow_flags)}"
                summary = (
                    f"Price: ${price:,.2f} ({emoji} 1h={market})\n"
                    f"Range: {range_pct:.0f}% (PDH ${pd_levels['pdh']:,.0f} / PDL ${pd_levels['pdl']:,.0f})\n"
                    f"Vol: {vol_ratio:.2f}x ({sig['vol_tier']})  6h: {momentum_6h:+.2f}%  RSI: {rsi:.0f}\n"
                    f"Flow: Δ{sig['delta_pct']:+.0f}%  CVD{cvd_arrow}  OBV{obv_arrow}{sig['obv_change_pct']:+.0f}%  MFI {sig['mfi']:.0f}\n"
                    f"MACD: {macd_hist:+.2f}{'↑' if macd_growing else '↓'}  BB: {bb_pos}{' SQZ' if bb_squeeze else ''}\n"
                    f"L/S: {ls_ratio:.2f}  Fund: {funding_pct:+.3f}%{ema_part}{flow_part}\n"
                    f"Position: {holding}\n"
                    f"P/L: ${profit:+.2f}\n"
                    f"\n{rec} (score {score:+d})"
                )
                send_phone(f"📊 {SYMBOL} status", summary, tags="bar_chart")
                state["last_summary_at"] = now_secs

            time.sleep(CHECK_EVERY_SECONDS)

    except KeyboardInterrupt:
        upnl = unrealized_pnl(state, price)
        portfolio = state["equity"] + upnl
        profit = portfolio - STARTING_CASH
        print("\n\n" + "=" * 80)
        print("  PAPER TRADING STOPPED")
        print("=" * 80)
        print(f"  Total trades    : {len(state['trades'])}")
        print(f"  Final portfolio : ${portfolio:,.2f}")
        print(f"  Profit/Loss     : ${profit:+,.2f}  ({profit/STARTING_CASH*100:+.2f}%)")


if __name__ == "__main__":
    run()

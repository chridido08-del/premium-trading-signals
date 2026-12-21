
"""
===============================================================
PREMIUM TRADING SIGNALS V5
MULTI-FACTOR MARKET INTELLIGENCE & SETUP LIFECYCLE ENGINE
===============================================================

Markets:
    XAUUSD - GOLD
    USTEC  - US TECH 100

Execution:
    Manual ActivTrades / MT5
    NO AUTOMATIC ORDERS

Data:
    Biquote OHLC + quote
    Optional RSS news feeds

Analysis:
    D1 / H1 / M15 / M5
    Candlestick patterns
    BOS / CHoCH
    Liquidity sweeps
    False breakouts
    Fibonacci
    Estimated Volume Profile
    VWAP
    EMA / RSI / MACD / ADX / ATR
    Momentum and divergence
    Dynamic stop and targets

Lifecycle:
    NEW
    ACTIVE
    CONFIRMED
    STRENGTHENED
    WEAKENED
    INVALIDATED

Important:
    Scores are technical quality scores, NOT probabilities.
===============================================================
"""

import os
import json
import time
import math
import logging
import hashlib
import requests
import pandas as pd
import numpy as np
import xml.etree.ElementTree as ET

from pathlib import Path
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse


# ===============================================================
# CONFIGURATION
# ===============================================================

DATA_URL = "https://biquote.io/api"
TELEGRAM_URL = "https://api.telegram.org"

STATE_FILE = Path("state.json")

REQUEST_TIMEOUT = 20

# Quality threshold, not a probability of profit.
# MODIFIED: lower threshold to detect more valid opportunities.
MIN_SCORE = 62
HIGH_QUALITY_SCORE = 82

# GitHub starts a new execution every five minutes.
# The bot performs one complete scan per workflow execution.
SCAN_INTERVAL_SECONDS = 300

# Reconfirm an unchanged active setup approximately every 9 minutes.
RECONFIRM_MINUTES = 9

# A materially changed setup can be reported sooner.
MIN_UPDATE_INTERVAL_MINUTES = 5

# Reject stale market data.
MAX_TICK_AGE_SECONDS = 120
MAX_M5_AGE_MINUTES = 12
MAX_M15_AGE_MINUTES = 35
MAX_H1_AGE_MINUTES = 120
MAX_D1_AGE_HOURS = 72

MAX_RELATIVE_SPREAD = 0.0015

# Risk model.
ATR_STOP_MULTIPLIER = 1.45
SWING_BUFFER_ATR = 0.18
MAX_STOP_ATR = 3.0

TP_R_MULTIPLIERS = [1.5, 2.2, 3.0]

# Lifecycle controls.
INVALIDATION_BUFFER_ATR = 0.12

# MODIFIED: allow a slightly wider entry drift.
ENTRY_DRIFT_MAX_ATR = 1.00

SCORE_CHANGE_NOTIFICATION = 7

# Relative importance of the analysis groups.
WEIGHTS = {
    "trend": 18,
    "structure": 18,
    "candles": 13,
    "momentum": 13,
    "levels": 12,
    "volume": 10,
    "volatility": 6,
    "multi_timeframe": 10,
}

ASSETS = {
    "XAUUSD": "🥇 GOLD / ORO",
    "USTEC": "🇺🇸 US TECH 100 / NASDAQ",
}

# Optional RSS URLs separated by commas in GitHub variable:
# NEWS_RSS_URLS
DEFAULT_NEWS_RSS = []

NEWS_KEYWORDS = [
    "federal reserve", "fed", "interest rate", "inflation",
    "cpi", "ppi", "nonfarm", "payroll", "employment",
    "powell", "treasury", "bond yields", "dollar",
    "gold", "nasdaq", "technology stocks", "tariff",
    "geopolitical", "war", "oil", "central bank",
]

SESSION = requests.Session()
SESSION.headers.update({
    "User-Agent": "PremiumTradingSignals/5.0",
    "Accept": "application/json, application/rss+xml, application/xml",
})

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
)
log = logging.getLogger("PremiumSignalsV5")


# ===============================================================
# BASIC UTILITIES
# ===============================================================

def utc_now():
    return datetime.now(timezone.utc)


def safe_float(value, default=np.nan):
    try:
        result = float(value)
        return result if math.isfinite(result) else default
    except (TypeError, ValueError):
        return default


def finite(value):
    return math.isfinite(safe_float(value))


def get_secret(name, required=True):
    value = os.getenv(name, "").strip()
    if required and not value:
        raise RuntimeError(f"Missing environment variable: {name}")
    return value


def request_json(url, params=None):
    response = SESSION.get(
        url,
        params=params,
        timeout=REQUEST_TIMEOUT,
    )
    response.raise_for_status()

    payload = response.json()
    if not isinstance(payload, dict):
        raise RuntimeError("Unexpected API response")

    return payload


def send_telegram(message):
    token = get_secret("TELEGRAM_BOT_TOKEN")
    chat_id = get_secret("TELEGRAM_CHAT_ID")

    response = SESSION.post(
        f"{TELEGRAM_URL}/bot{token}/sendMessage",
        data={
            "chat_id": chat_id,
            "text": message,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        },
        timeout=REQUEST_TIMEOUT,
    )
    response.raise_for_status()

    result = response.json()
    if not result.get("ok"):
        raise RuntimeError(f"Telegram error: {result}")

    return result


def safe_send(message):
    try:
        send_telegram(message)
        return True
    except Exception:
        log.exception("Telegram delivery failed")
        return False


# ===============================================================
# MARKET DATA
# ===============================================================

def get_tick(symbol):
    tick = request_json(
        f"{DATA_URL}/{symbol}",
        params={"allowStale": "false"},
    )

    required = ["bid", "ask", "mid", "spread", "timestamp"]
    for field in required:
        if field not in tick:
            raise RuntimeError(f"{symbol}: missing tick field {field}")

    timestamp = pd.to_datetime(
        tick["timestamp"], utc=True, errors="coerce"
    )
    if pd.isna(timestamp):
        raise RuntimeError(f"{symbol}: invalid tick timestamp")

    age = (utc_now() - timestamp.to_pydatetime()).total_seconds()

    if age < -30 or age > MAX_TICK_AGE_SECONDS:
        raise RuntimeError(f"{symbol}: stale tick ({age:.0f}s)")

    bid = safe_float(tick["bid"])
    ask = safe_float(tick["ask"])
    mid = safe_float(tick["mid"])
    spread = safe_float(tick["spread"])

    if not all(finite(x) for x in [bid, ask, mid, spread]):
        raise RuntimeError(f"{symbol}: invalid quote values")

    if bid <= 0 or ask < bid or mid <= 0 or spread < 0:
        raise RuntimeError(f"{symbol}: invalid bid/ask")

    relative_spread = spread / mid
    if relative_spread > MAX_RELATIVE_SPREAD:
        raise RuntimeError(f"{symbol}: spread too high")

    tick["_mid"] = mid
    tick["_spread"] = spread
    tick["_age"] = age

    return tick


def get_bars(symbol, interval, limit=300):
    payload = request_json(
        f"{DATA_URL}/{symbol}/ohlc",
        params={"interval": interval, "limit": limit},
    )

    rows = payload.get("bars", [])
    if not isinstance(rows, list) or not rows:
        raise RuntimeError(f"{symbol}: no {interval} candles")

    df = pd.DataFrame(rows)

    required = [
        "openTime", "open", "high", "low",
        "close", "isOpen",
    ]
    for field in required:
        if field not in df.columns:
            raise RuntimeError(
                f"{symbol}: missing candle field {field}"
            )

    # Exclude incomplete candles to avoid repainting.
    df = df[df["isOpen"].astype(str).str.lower().isin(
        ["false", "0", "no"]
    )].copy()

    if df.empty:
        raise RuntimeError(f"{symbol}: no closed candles")

    df["timestamp"] = pd.to_datetime(
        df["openTime"], utc=True, errors="coerce"
    )

    for col in ["open", "high", "low", "close"]:
        df[col] = pd.to_numeric(df[col], errors="coerce")

    volume_col = (
        "tickVolume" if "tickVolume" in df.columns
        else "volume" if "volume" in df.columns
        else None
    )

    df["volume"] = (
        pd.to_numeric(df[volume_col], errors="coerce")
        if volume_col else 0.0
    )

    df = (
        df.dropna(subset=[
            "timestamp", "open", "high", "low", "close"
        ])
        .sort_values("timestamp")
        .drop_duplicates("timestamp", keep="last")
        .reset_index(drop=True)
    )

    df = df[
        (df["high"] >= df["low"]) &
        (df["high"] >= df["open"]) &
        (df["high"] >= df["close"]) &
        (df["low"] <= df["open"]) &
        (df["low"] <= df["close"])
    ].copy()

    if len(df) < 210:
        raise RuntimeError(
            f"{symbol}: insufficient {interval} history ({len(df)})"
        )

    return df.reset_index(drop=True)


def validate_freshness(df, label, max_age):
    if df.empty:
        raise RuntimeError(f"No {label} candles")

    timestamp = df.iloc[-1]["timestamp"].to_pydatetime()
    age = utc_now() - timestamp

    if age < timedelta(seconds=-30) or age > max_age:
        raise RuntimeError(f"Stale {label} candles: {age}")


# ===============================================================
# TECHNICAL INDICATORS
# ===============================================================

def add_indicators(df):
    df = df.copy()

    close = df["close"]
    high = df["high"]
    low = df["low"]
    open_ = df["open"]

    for period in [9, 20, 50, 100, 200]:
        df[f"ema{period}"] = close.ewm(
            span=period, adjust=False
        ).mean()

    # RSI Wilder-style smoothing.
    delta = close.diff()
    gain = delta.clip(lower=0)
    loss = -delta.clip(upper=0)

    avg_gain = gain.ewm(
        alpha=1/14, adjust=False, min_periods=14
    ).mean()
    avg_loss = loss.ewm(
        alpha=1/14, adjust=False, min_periods=14
    ).mean()

    rs = avg_gain / avg_loss.replace(0, np.nan)
    df["rsi"] = 100 - (100 / (1 + rs))

    # True Range and ATR.
    previous_close = close.shift(1)
    tr = pd.concat([
        high - low,
        (high - previous_close).abs(),
        (low - previous_close).abs(),
    ], axis=1).max(axis=1)

    df["tr"] = tr
    df["atr"] = tr.ewm(
        alpha=1/14, adjust=False, min_periods=14
    ).mean()

    # MACD.
    ema12 = close.ewm(span=12, adjust=False).mean()
    ema26 = close.ewm(span=26, adjust=False).mean()

    df["macd"] = ema12 - ema26
    df["macd_signal"] = df["macd"].ewm(
        span=9, adjust=False
    ).mean()
    df["macd_hist"] = df["macd"] - df["macd_signal"]

    # Directional movement / ADX.
    up_move = high.diff()
    down_move = -low.diff()

    plus_dm = up_move.where(
        (up_move > down_move) & (up_move > 0), 0.0
    )
    minus_dm = down_move.where(
        (down_move > up_move) & (down_move > 0), 0.0
    )

    plus_di = 100 * plus_dm.ewm(
        alpha=1/14, adjust=False
    ).mean() / df["atr"].replace(0, np.nan)

    minus_di = 100 * minus_dm.ewm(
        alpha=1/14, adjust=False
    ).mean() / df["atr"].replace(0, np.nan)

    dx = 100 * (plus_di - minus_di).abs() / (
        plus_di + minus_di
    ).replace(0, np.nan)

    df["plus_di"] = plus_di
    df["minus_di"] = minus_di
    df["adx"] = dx.ewm(
        alpha=1/14, adjust=False
    ).mean()

    # Bollinger Bands.
    df["bb_mid"] = close.rolling(20).mean()
    bb_std = close.rolling(20).std()
    df["bb_upper"] = df["bb_mid"] + 2 * bb_std
    df["bb_lower"] = df["bb_mid"] - 2 * bb_std

    # Relative volume.
    df["volume_avg"] = df["volume"].rolling(20).mean()
    df["volume_ratio"] = (
        df["volume"] /
        df["volume_avg"].replace(0, np.nan)
    )

    # Previous-bar support and resistance.
    df["resistance"] = high.shift(1).rolling(20).max()
    df["support"] = low.shift(1).rolling(20).min()

    # Swing structure.
    df["swing_high"] = high.shift(1).rolling(10).max()
    df["swing_low"] = low.shift(1).rolling(10).min()

    # EMA slope.
    df["ema20_slope"] = df["ema20"] - df["ema20"].shift(4)

    # Candle anatomy.
    df["candle_range"] = (high - low).replace(0, np.nan)
    df["body"] = (close - open_).abs()
    df["body_ratio"] = df["body"] / df["candle_range"]
    df["upper_wick"] = high - pd.concat(
        [open_, close], axis=1
    ).max(axis=1)
    df["lower_wick"] = pd.concat(
        [open_, close], axis=1
    ).min(axis=1) - low

    return df


# ===============================================================
# CANDLESTICK PATTERN RECOGNITION
# ===============================================================

def detect_candles(df):
    a = df.iloc[-1]
    b = df.iloc[-2]

    o, h, l, c = [safe_float(a[x]) for x in
                  ["open", "high", "low", "close"]]

    bo, bh, bl, bc = [safe_float(b[x]) for x in
                      ["open", "high", "low", "close"]]

    rng = max(h - l, 1e-12)
    body = abs(c - o)
    upper = h - max(o, c)
    lower = min(o, c) - l

    result = {"bull": [], "bear": [], "strength": 0}

    # Bullish engulfing.
    if (
        bc < bo and c > o and
        o <= bc and c >= bo
    ):
        result["bull"].append("Bullish engulfing")

    # Bearish engulfing.
    if (
        bc > bo and c < o and
        o >= bc and c <= bo
    ):
        result["bear"].append("Bearish engulfing")

    # Hammer / shooting star.
    if lower >= body * 2.2 and upper <= body * 0.8:
        result["bull"].append("Hammer / rejection low")

    if upper >= body * 2.2 and lower <= body * 0.8:
        result["bear"].append("Shooting star / rejection high")

    # Strong directional candle.
    if body / rng >= 0.70:
        if c > o:
            result["bull"].append("Strong bullish candle")
        elif c < o:
            result["bear"].append("Strong bearish candle")

    # Inside bar.
    if h < bh and l > bl:
        result["bull"].append("Inside bar - compression")
        result["bear"].append("Inside bar - compression")

    # Morning/evening reversal approximation.
    prev_body = abs(bc - bo)
    if prev_body > 0:
        if bc < bo and c > o and c > (bo + bc) / 2:
            result["bull"].append("Bullish recovery candle")
        if bc > bo and c < o and c < (bo + bc) / 2:
            result["bear"].append("Bearish recovery candle")

    result["strength"] = max(
        len(result["bull"]), len(result["bear"])
    )

    return result


# ===============================================================
# MARKET STRUCTURE: BOS / CHOCH / LIQUIDITY
# ===============================================================

def detect_structure(df, lookback=30):
    recent = df.iloc[-lookback-1:-1]
    last = df.iloc[-1]

    previous_high = safe_float(recent["high"].max())
    previous_low = safe_float(recent["low"].min())

    close = safe_float(last["close"])
    high = safe_float(last["high"])
    low = safe_float(last["low"])

    bullish_bos = close > previous_high
    bearish_bos = close < previous_low

    bullish_sweep = (
        low < previous_low and close > previous_low
    )
    bearish_sweep = (
        high > previous_high and close < previous_high
    )

    prior = df.iloc[-6:-1]
    prior_high = safe_float(prior["high"].max())
    prior_low = safe_float(prior["low"].min())

    bullish_choch = (
        close > prior_high and
        safe_float(last["ema20_slope"]) > 0
    )
    bearish_choch = (
        close < prior_low and
        safe_float(last["ema20_slope"]) < 0
    )

    return {
        "bull_bos": bullish_bos,
        "bear_bos": bearish_bos,
        "bull_sweep": bullish_sweep,
        "bear_sweep": bearish_sweep,
        "bull_choch": bullish_choch,
        "bear_choch": bearish_choch,
        "previous_high": previous_high,
        "previous_low": previous_low,
    }


# ===============================================================
# FIBONACCI RETRACEMENT
# ===============================================================

def fibonacci_levels(df, lookback=80):
    recent = df.iloc[-lookback:]

    high = safe_float(recent["high"].max())
    low = safe_float(recent["low"].min())
    distance = high - low

    if distance <= 0:
        return {}

    return {
        "high": high,
        "low": low,
        "23.6": high - distance * 0.236,
        "38.2": high - distance * 0.382,
        "50.0": high - distance * 0.500,
        "61.8": high - distance * 0.618,
        "78.6": high - distance * 0.786,
    }


def near_level(price, level, atr, tolerance=0.25):
    return (
        finite(price) and finite(level) and finite(atr)
        and atr > 0
        and abs(price - level) <= atr * tolerance
    )


# ===============================================================
# ESTIMATED VOLUME PROFILE
# ===============================================================

def volume_profile(df, bins=32, lookback=120):
    """
    Approximation based on candle volume distributed
    across each candle's price range.

    It is NOT exchange-level bid/ask volume.
    """

    recent = df.iloc[-lookback:].copy()

    low = safe_float(recent["low"].min())
    high = safe_float(recent["high"].max())

    if not finite(low) or not finite(high) or high <= low:
        return {}

    edges = np.linspace(low, high, bins + 1)
    profile = np.zeros(bins, dtype=float)

    for _, row in recent.iterrows():
        candle_low = safe_float(row["low"])
        candle_high = safe_float(row["high"])
        volume = max(0.0, safe_float(row["volume"], 0.0))

        if candle_high <= candle_low:
            index = np.searchsorted(
                edges, candle_low, side="right"
            ) - 1
            if 0 <= index < bins:
                profile[index] += volume
            continue

        width = candle_high - candle_low

        for i in range(bins):
            overlap = max(
                0.0,
                min(candle_high, edges[i+1]) -
                max(candle_low, edges[i])
            )
            if overlap > 0:
                profile[i] += volume * overlap / width

    if profile.sum() <= 0:
        return {}

    poc_index = int(np.argmax(profile))
    poc = (edges[poc_index] + edges[poc_index+1]) / 2

    total = profile.sum()
    target = total * 0.70

    selected = {poc_index}
    accumulated = profile[poc_index]
    left = poc_index - 1
    right = poc_index + 1

    while accumulated < target and (
        left >= 0 or right < bins
    ):
        left_volume = profile[left] if left >= 0 else -1
        right_volume = profile[right] if right < bins else -1

        if right_volume > left_volume:
            selected.add(right)
            accumulated += profile[right]
            right += 1
        elif left >= 0:
            selected.add(left)
            accumulated += profile[left]
            left -= 1
        else:
            break

    vah = edges[max(selected) + 1]
    val = edges[min(selected)]

    return {
        "poc": float(poc),
        "vah": float(vah),
        "val": float(val),
        "total_volume": float(total),
    }


# ===============================================================
# VWAP
# ===============================================================

def calculate_vwap(df, lookback=48):
    recent = df.iloc[-lookback:]

    typical = (
        recent["high"] +
        recent["low"] +
        recent["close"]
    ) / 3

    volume = recent["volume"].clip(lower=0)

    if volume.sum() <= 0:
        return np.nan

    return float((typical * volume).sum() / volume.sum())


# ===============================================================
# DIVERGENCE DETECTION
# ===============================================================

def detect_divergence(df, lookback=35):
    recent = df.iloc[-lookback:]

    price = recent["close"].to_numpy()
    rsi = recent["rsi"].to_numpy()

    half = len(price) // 2

    p1 = np.nanmin(price[:half])
    p2 = np.nanmin(price[half:])
    r1 = np.nanmin(rsi[:half])
    r2 = np.nanmin(rsi[half:])

    q1 = np.nanmax(price[:half])
    q2 = np.nanmax(price[half:])
    s1 = np.nanmax(rsi[:half])
    s2 = np.nanmax(rsi[half:])

    return {
        "bullish": p2 < p1 and r2 > r1,
        "bearish": q2 > q1 and s2 < s1,
    }


# ===============================================================
# NEWS READER
# ===============================================================

def fetch_news():
    urls = get_secret("NEWS_RSS_URLS", required=False)

    feeds = (
        [x.strip() for x in urls.split(",") if x.strip()]
        if urls else DEFAULT_NEWS_RSS
    )

    items = []

    for url in feeds[:8]:
        try:
            parsed = urlparse(url)
            if parsed.scheme not in ("https", "http"):
                continue

            response = SESSION.get(
                url, timeout=10,
                headers={"Accept": "application/rss+xml, application/xml"}
            )
            response.raise_for_status()

            root = ET.fromstring(response.content)

            for item in root.findall(".//item")[:30]:
                title = item.findtext("title") or ""
                description = item.findtext("description") or ""
                pub_date = item.findtext("pubDate") or ""

                text = f"{title} {description}".lower()

                if any(k in text for k in NEWS_KEYWORDS):
                    items.append({
                        "title": title.strip(),
                        "description": description.strip()[:350],
                        "published": pub_date,
                        "source": parsed.netloc,
                    })

        except Exception as exc:
            log.warning("News feed error %s: %s", url, exc)

    # Remove duplicates.
    unique = {}
    for item in items:
        key = item["title"].lower()
        if key:
            unique[key] = item

    return list(unique.values())[:12]


def news_context(news, symbol):
    if not news:
        return {
            "status": "News non disponibili",
            "items": [],
            "risk": "UNKNOWN",
        }

    relevant = []

    for item in news:
        text = (
            item["title"] + " " + item["description"]
        ).lower()

        if symbol == "XAUUSD":
            terms = [
                "gold", "dollar", "fed", "inflation",
                "treasury", "yield", "powell",
                "geopolitical", "war", "central bank",
            ]
        else:
            terms = [
                "nasdaq", "technology", "tech stocks",
                "fed", "inflation", "powell",
                "treasury", "yield", "semiconductor",
            ]

        if any(term in text for term in terms):
            relevant.append(item)

    risk_words = [
        "rate decision", "interest rate", "cpi",
        "nonfarm", "payroll", "emergency",
        "war", "attack", "crisis",
    ]

    risk = "NORMAL"

    if any(
        any(word in (
            item["title"] + " " + item["description"]
        ).lower() for word in risk_words)
        for item in relevant
    ):
        risk = "EVENT_RISK"

    return {
        "status": "RSS headlines retrieved",
        "items": relevant[:5],
        "risk": risk,
    }


# ===============================================================
# MULTI-TIMEFRAME CONTEXT
# ===============================================================

def timeframe_direction(bar):
    close = safe_float(bar["close"])
    e20 = safe_float(bar["ema20"])
    e50 = safe_float(bar["ema50"])
    slope = safe_float(bar["ema20_slope"])

    if close > e20 > e50 and slope > 0:
        return "BULLISH"

    if close < e20 < e50 and slope < 0:
        return "BEARISH"

    return "NEUTRAL"


def multi_timeframe_context(data):
    return {
        "D1": timeframe_direction(data["D1"].iloc[-1]),
        "H1": timeframe_direction(data["H1"].iloc[-1]),
        "M15": timeframe_direction(data["M15"].iloc[-1]),
        "M5": timeframe_direction(data["M5"].iloc[-1]),
    }


# ===============================================================
# CANDIDATE SCORING
# ===============================================================

def score_candidate(side, data, candles, structure,
                    fib, profile, vwap, divergence, news):
    m5 = data["M5"].iloc[-1]
    m15 = data["M15"].iloc[-1]
    h1 = data["H1"].iloc[-1]

    score = 0
    reasons = []
    evidence = {}

    price = safe_float(m5["close"])
    atr = safe_float(m5["atr"])
    rsi = safe_float(m5["rsi"])
    adx = safe_float(m5["adx"])
    macd_hist = safe_float(m5["macd_hist"])
    volume_ratio = safe_float(m5["volume_ratio"])

    if not all(finite(x) for x in [price, atr, rsi, adx]):
        return None

    if atr <= 0:
        return None

    # 1. Trend.
    h1_dir = timeframe_direction(h1)
    m15_dir = timeframe_direction(m15)

    if side == "LONG":
        if h1_dir == "BULLISH":
            score += 11
            reasons.append("Trend H1 rialzista")
        elif h1_dir == "NEUTRAL":
            score += 5

        if m15_dir == "BULLISH":
            score += 7
            reasons.append("Conferma M15 rialzista")

        if macd_hist > 0:
            score += 4
            reasons.append("Momentum MACD positivo")

    else:
        if h1_dir == "BEARISH":
            score += 11
            reasons.append("Trend H1 ribassista")
        elif h1_dir == "NEUTRAL":
            score += 5

        if m15_dir == "BEARISH":
            score += 7
            reasons.append("Conferma M15 ribassista")

        if macd_hist < 0:
            score += 4
            reasons.append("Momentum MACD negativo")

    # 2. Market structure.
    if side == "LONG":
        if structure["bull_bos"]:
            score += 12
            reasons.append("Bullish BOS")
        if structure["bull_choch"]:
            score += 8
            reasons.append("Bullish CHoCH")
        if structure["bull_sweep"]:
            score += 9
            reasons.append("Liquidity sweep sotto i minimi")
    else:
        if structure["bear_bos"]:
            score += 12
            reasons.append("Bearish BOS")
        if structure["bear_choch"]:
            score += 8
            reasons.append("Bearish CHoCH")
        if structure["bear_sweep"]:
            score += 9
            reasons.append("Liquidity sweep sopra i massimi")

    # 3. Candlestick evidence.
    patterns = candles["bull"] if side == "LONG" else candles["bear"]

    if patterns:
        score += min(13, 5 + 3 * len(patterns))
        reasons.extend(patterns[:3])

    # 4. Momentum.
    if side == "LONG":
        if 48 <= rsi <= 68:
            score += 6
            reasons.append("RSI favorevole")
        elif 40 <= rsi < 48:
            score += 3
        if divergence["bullish"]:
            score += 7
            reasons.append("Possibile divergenza rialzista")
    else:
        if 32 <= rsi <= 52:
            score += 6
            reasons.append("RSI favorevole")
        elif 52 < rsi <= 60:
            score += 3
        if divergence["bearish"]:
            score += 7
            reasons.append("Possibile divergenza ribassista")

    if adx >= 25:
        score += 5
        reasons.append("ADX: trend con forza")
    elif adx >= 18:
        score += 2

    # 5. Fibonacci confluence.
    fib_hits = [
        key for key in ["38.2", "50.0", "61.8", "78.6"]
        if key in fib and near_level(
            price, fib[key], atr, 0.25
        )
    ]

    if fib_hits:
        score += 6
        reasons.append(
            "Confluenza Fibonacci " + "/".join(fib_hits)
        )

    # 6. Volume Profile.
    if profile:
        if near_level(price, profile.get("poc"), atr, 0.20):
            score += 3
            reasons.append("Prezzo vicino al POC")

        if side == "LONG" and price > profile.get("vah", price):
            score += 3
            reasons.append("Prezzo sopra VAH")

        if side == "SHORT" and price < profile.get("val", price):
            score += 3
            reasons.append("Prezzo sotto VAL")

    # 7. VWAP.
    if finite(vwap):
        if side == "LONG" and price > vwap:
            score += 3
            reasons.append("Prezzo sopra VWAP")
        elif side == "SHORT" and price < vwap:
            score += 3
            reasons.append("Prezzo sotto VWAP")

    # 8. Relative volume.
    if finite(volume_ratio):
        if volume_ratio >= 1.5:
            score += 5
            reasons.append("Volume relativo molto elevato")
        elif volume_ratio >= 1.15:
            score += 3
            reasons.append("Volume relativo in aumento")

    # 9. Avoid chasing an extended move.
    distance_ema = abs(
        price - safe_float(m5["ema20"])
    ) / atr

    if distance_ema <= 0.45:
        score += 4
        reasons.append("Prezzo vicino alla EMA20")
    elif distance_ema > 1.8:
        score -= 7
        reasons.append("Prezzo eccessivamente esteso")

    # 10. Volatility quality.
    atr_percent = atr / price

    if atr_percent > 0.00005:
        score += 3

    # 11. News risk is a caution, not a directional signal.
    if news["risk"] == "EVENT_RISK":
        score -= 5
        reasons.append("Attenzione: news/evento potenzialmente rilevante")

    score = max(0, min(100, int(score)))

    evidence["h1"] = h1_dir
    evidence["m15"] = m15_dir
    evidence["m5"] = timeframe_direction(m5)
    evidence["rsi"] = rsi
    evidence["adx"] = adx
    evidence["volume_ratio"] = (
        volume_ratio if finite(volume_ratio) else 0
    )
    evidence["ema_distance_atr"] = distance_ema

    # MODIFIED: accept a directional structure event,
    # a matching candle pattern, or aligned H1/M15 trend
    # supported by momentum and a non-extreme RSI.
    if side == "LONG":
        directional_structure = (
            structure["bull_bos"] or
            structure["bull_choch"] or
            structure["bull_sweep"]
        )
        matching_momentum = (
            macd_hist > 0 and 42 <= rsi <= 70
        )
    else:
        directional_structure = (
            structure["bear_bos"] or
            structure["bear_choch"] or
            structure["bear_sweep"]
        )
        matching_momentum = (
            macd_hist < 0 and 30 <= rsi <= 58
        )

    aligned_timeframes = (
        h1_dir == ("BULLISH" if side == "LONG" else "BEARISH")
        and m15_dir == ("BULLISH" if side == "LONG" else "BEARISH")
    )

    structural_trigger = (
        directional_structure
        or bool(patterns)
        or (aligned_timeframes and matching_momentum)
    )

    return {
        "side": side,
        "score": score,
        "reasons": reasons,
        "evidence": evidence,
        "structural_trigger": structural_trigger,
        "patterns": patterns,
    }


# ===============================================================
# DYNAMIC RISK MODEL
# ===============================================================

def calculate_risk(side, df):
    bar = df.iloc[-1]

    entry = safe_float(bar["close"])
    atr = safe_float(bar["atr"])
    swing_low = safe_float(bar["swing_low"])
    swing_high = safe_float(bar["swing_high"])

    if not all(finite(x) for x in [entry, atr]) or atr <= 0:
        return None

    if side == "LONG":
        atr_stop = entry - ATR_STOP_MULTIPLIER * atr

        swing_stop = (
            swing_low - SWING_BUFFER_ATR * atr
            if finite(swing_low) else atr_stop
        )

        stop = min(atr_stop, swing_stop)
        distance = entry - stop

    else:
        atr_stop = entry + ATR_STOP_MULTIPLIER * atr

        swing_stop = (
            swing_high + SWING_BUFFER_ATR * atr
            if finite(swing_high) else atr_stop
        )

        stop = max(atr_stop, swing_stop)
        distance = stop - entry

    if distance <= 0 or distance > MAX_STOP_ATR * atr:
        return None

    targets = []

    for multiple in TP_R_MULTIPLIERS:
        targets.append(
            entry + distance * multiple
            if side == "LONG"
            else entry - distance * multiple
        )

    return {
        "entry": entry,
        "stop": stop,
        "distance": distance,
        "risk_atr": distance / atr,
        "targets": targets,
        "atr": atr,
    }


# ===============================================================
# COMPLETE MARKET ANALYSIS
# ===============================================================

def analyze_market(symbol, all_news):
    raw = {
        "M5": get_bars(symbol, "5m", 300),
        "M15": get_bars(symbol, "15m", 300),
        "H1": get_bars(symbol, "1h", 300),
        "D1": get_bars(symbol, "1d", 300),
    }

    limits = {
        "M5": timedelta(minutes=MAX_M5_AGE_MINUTES),
        "M15": timedelta(minutes=MAX_M15_AGE_MINUTES),
        "H1": timedelta(minutes=MAX_H1_AGE_MINUTES),
        "D1": timedelta(hours=MAX_D1_AGE_HOURS),
    }

    for name, df in raw.items():
        validate_freshness(df, name, limits[name])

    data = {
        name: add_indicators(df)
        for name, df in raw.items()
    }

    m5 = data["M5"]

    candles = detect_candles(m5)
    structure = detect_structure(m5)
    fib = fibonacci_levels(data["M15"])
    profile = volume_profile(data["M15"])
    vwap = calculate_vwap(data["M15"])
    divergence = detect_divergence(m5)

    news = news_context(all_news, symbol)

    candidates = []

    for side in ["LONG", "SHORT"]:
        evaluation = score_candidate(
            side=side,
            data=data,
            candles=candles,
            structure=structure,
            fib=fib,
            profile=profile,
            vwap=vwap,
            divergence=divergence,
            news=news,
        )

        if not evaluation:
            continue

        if not evaluation["structural_trigger"]:
            continue

        if evaluation["score"] < MIN_SCORE:
            continue

        risk = calculate_risk(side, m5)

        if not risk:
            continue

        # Do not send an entry already too far from live price.
        live_tick = get_tick(symbol)
        live_price = live_tick["_mid"]

        if abs(live_price - risk["entry"]) > (
            ENTRY_DRIFT_MAX_ATR * risk["atr"]
        ):
            continue

        candidates.append({
            "symbol": symbol,
            "side": side,
            "score": evaluation["score"],
            "entry": risk["entry"],
            "stop": risk["stop"],
            "targets": risk["targets"],
            "risk_atr": risk["risk_atr"],
            "atr": risk["atr"],
            "reasons": evaluation["reasons"],
            "evidence": evaluation["evidence"],
            "structure": structure,
            "candles": evaluation["patterns"],
            "fib": fib,
            "profile": profile,
            "vwap": vwap,
            "news": news,
            "time": m5.iloc[-1]["timestamp"].isoformat(),
            "live_price": live_price,
            "spread": live_tick["_spread"],
            "timeframes": multi_timeframe_context(data),
        })

    if not candidates:
        return None, {
            "status": "No qualifying setup",
            "news": news,
        }

    # Select the strongest direction only.
    candidates.sort(key=lambda x: x["score"], reverse=True)
    best = candidates[0]

    # MODIFIED: slightly less restrictive conflict filter.
    if len(candidates) > 1:
        if candidates[0]["side"] != candidates[1]["side"]:
            if candidates[0]["score"] - candidates[1]["score"] < 7:
                return None, {
                    "status": "Conflicting directional evidence",
                    "news": news,
                }

    return best, {"status": "Candidate found", "news": news}


# ===============================================================
# SETUP IDENTITY AND STATE
# ===============================================================

def load_state():
    try:
        state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        return state if isinstance(state, dict) else {}
    except (FileNotFoundError, json.JSONDecodeError):
        return {"setups": {}}


def save_state(state):
    temporary = STATE_FILE.with_suffix(".tmp")
    temporary.write_text(
        json.dumps(state, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    temporary.replace(STATE_FILE)


def setup_fingerprint(signal):
    # Same symbol + direction + broad entry zone = same setup.
    zone = round(signal["entry"] / max(signal["atr"], 1e-9))
    raw = f'{signal["symbol"]}|{signal["side"]}|{zone}'
    return hashlib.sha256(raw.encode()).hexdigest()[:18]


def get_active_setup(state, symbol):
    setups = state.setdefault("setups", {})
    for key, setup in setups.items():
        if (
            setup.get("symbol") == symbol
            and setup.get("status") in ["ACTIVE", "WEAKENED"]
        ):
            return key, setup
    return None, None


def parse_time(value):
    try:
        dt = datetime.fromisoformat(value)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except Exception:
        return utc_now() - timedelta(days=1)


# ===============================================================
# SETUP INVALIDATION
# ===============================================================

def check_invalidation(active, current):
    if active["side"] != current["side"]:
        return True, "Cambio della direzione principale"

    entry = safe_float(active["entry"])
    stop = safe_float(active["stop"])
    live = safe_float(current["live_price"])
    atr = safe_float(current["atr"])

    if not all(finite(x) for x in [entry, stop, live, atr]):
        return False, "Dati insufficienti per invalidare"

    if active["side"] == "LONG":
        if live <= stop:
            return True, "Prezzo sotto lo stop tecnico"
    else:
        if live >= stop:
            return True, "Prezzo sopra lo stop tecnico"

    # A major adverse movement through the original entry zone.
    if active["side"] == "LONG":
        if live < entry - 1.2 * atr:
            return True, "Struttura LONG compromessa"
    else:
        if live > entry + 1.2 * atr:
            return True, "Struttura SHORT compromessa"

    return False, "Setup ancora monitorabile"


# ===============================================================
# LIFECYCLE DECISION ENGINE
# ===============================================================

def lifecycle_decision(signal, state):
    key, active = get_active_setup(state, signal["symbol"])

    if not active:
        return "NEW", None, setup_fingerprint(signal)

    invalid, invalid_reason = check_invalidation(active, signal)

    if invalid:
        return "INVALIDATED", invalid_reason, key

    if active["side"] != signal["side"]:
        return "NEW", "Nuova direzione indipendente", setup_fingerprint(signal)

    old_score = int(active.get("score", 0))
    new_score = int(signal["score"])
    delta = new_score - old_score

    if delta >= SCORE_CHANGE_NOTIFICATION:
        return "STRENGTHENED", "Nuove conferme tecniche", key

    if delta <= -SCORE_CHANGE_NOTIFICATION:
        return "WEAKENED", "Conferme tecniche diminuite", key

    last_update = parse_time(active.get("last_message_at", ""))
    elapsed = (utc_now() - last_update).total_seconds() / 60

    if elapsed >= RECONFIRM_MINUTES:
        return "CONFIRMED", "Setup rivalutato e ancora valido", key

    return "NO_UPDATE", None, key


def update_state(signal, state, key, status):
    setups = state.setdefault("setups", {})

    if status == "INVALIDATED":
        if key in setups:
            setups[key]["status"] = "INVALIDATED"
            setups[key]["invalidated_at"] = utc_now().isoformat()
        return

    existing = setups.get(key, {})

    setups[key] = {
        "symbol": signal["symbol"],
        "side": signal["side"],
        "status": "WEAKENED" if status == "WEAKENED" else "ACTIVE",
        "score": signal["score"],
        "entry": signal["entry"],
        "stop": signal["stop"],
        "targets": signal["targets"],
        "atr": signal["atr"],
        "bar_time": signal["time"],
        "created_at": existing.get(
            "created_at", utc_now().isoformat()
        ),
        "last_message_at": utc_now().isoformat(),
        "last_status": status,
    }


# ===============================================================
# TELEGRAM MESSAGE
# ===============================================================

def price(value):
    return f"{value:,.2f}"


def build_message(signal, status, explanation=None):
    icon = "🟢" if signal["side"] == "LONG" else "🔴"
    t1, t2, t3 = signal["targets"]

    status_titles = {
        "NEW": "NUOVO SETUP",
        "CONFIRMED": "SETUP RICONFERMATO",
        "STRENGTHENED": "SETUP RAFFORZATO",
        "WEAKENED": "SETUP INDEBOLITO",
        "INVALIDATED": "SETUP INVALIDATO",
    }

    reasons = "\n".join(
        f"• {x}" for x in signal["reasons"][:12]
    ) or "• Nessuna conferma aggiuntiva"

    tf = signal["timeframes"]

    news_lines = []
    for item in signal["news"]["items"][:3]:
        news_lines.append("• " + item["title"][:180])

    news_text = (
        "\n".join(news_lines)
        if news_lines else "Nessuna notizia rilevante disponibile"
    )

    profile = signal["profile"]
    profile_text = (
        f"POC {price(profile['poc'])} | "
        f"VAH {price(profile['vah'])} | "
        f"VAL {price(profile['val'])}"
        if profile else "Volume Profile non disponibile"
    )

    fib = signal["fib"]
    fib_text = (
        " | ".join(
            f"{k}% {price(fib[k])}"
            for k in ["38.2", "50.0", "61.8"]
            if k in fib
        )
        if fib else "Fibonacci non disponibile"
    )

    explanation_text = (
        f"\n\n<b>Nota:</b> {explanation}"
        if explanation else ""
    )

    return (
        f"<b>📡 PREMIUM TRADING ENGINE V5</b>\n"
        f"<b>{status_titles.get(status, status)}</b>\n"
        f"<b>Qualità tecnica: {signal['score']}/100</b>\n\n"

        f"{ASSETS[signal['symbol']]}\n"
        f"{icon} <b>{signal['side']}</b>\n\n"

        f"📍 Entry tecnica: <code>{price(signal['entry'])}</code>\n"
        f"🛑 Stop Loss: <code>{price(signal['stop'])}</code>\n"
        f"📐 Stop: {signal['risk_atr']:.2f} ATR\n\n"

        f"🎯 TP1: <code>{price(t1)}</code>\n"
        f"🎯 TP2: <code>{price(t2)}</code>\n"
        f"🎯 TP3: <code>{price(t3)}</code>\n\n"

        f"<b>TIMEFRAME</b>\n"
        f"D1: {tf['D1']} | H1: {tf['H1']}\n"
        f"M15: {tf['M15']} | M5: {tf['M5']}\n\n"

        f"<b>INDICATORI</b>\n"
        f"RSI: {signal['evidence']['rsi']:.1f}\n"
        f"ADX: {signal['evidence']['adx']:.1f}\n"
        f"Volume relativo: {signal['evidence']['volume_ratio']:.2f}x\n"
        f"VWAP: {price(signal['vwap']) if finite(signal['vwap']) else 'N/D'}\n\n"

        f"<b>VOLUME PROFILE</b>\n{profile_text}\n\n"

        f"<b>FIBONACCI</b>\n{fib_text}\n\n"

        f"<b>CONFERME</b>\n{reasons}\n\n"

        f"<b>NEWS / EVENTI</b>\n"
        f"Rischio: {signal['news']['risk']}\n"
        f"{news_text}\n\n"

        f"Prezzo feed: {price(signal['live_price'])}\n"
        f"Spread feed: {price(signal['spread'])}\n"
        f"Ultima candela: {signal['time']}"
        f"{explanation_text}\n\n"

        f"<i>Analisi tecnica automatizzata, non garanzia di risultato. "
        f"Il punteggio non è una probabilità di profitto. "
        f"Volume Profile stimato da OHLC, non volume centralizzato. "
        f"Le news dipendono dai feed configurati. "
        f"Verifica prezzi, spread, livelli e rischio su ActivTrades MT5. "
        f"Nessun ordine automatico.</i>"
    )


def build_invalidation_message(symbol, reason):
    return (
        f"<b>⚠️ SETUP INVALIDATO</b>\n\n"
        f"{ASSETS[symbol]}\n"
        f"Il setup precedente non è più considerato operativo.\n\n"
        f"<b>Motivo:</b> {reason}\n\n"
        f"Non utilizzare i vecchi livelli come ingresso aggiornato."
    )


# ===============================================================
# PROCESS SYMBOL
# ===============================================================

def process_symbol(symbol, state, news):
    log.info("Starting full analysis: %s", symbol)

    # Always validate live quote before technical analysis.
    tick = get_tick(symbol)

    signal, diagnostics = analyze_market(symbol, news)

    key, active = get_active_setup(state, symbol)

    if signal is None:
        if active:
            live = tick["_mid"]
            old_stop = safe_float(active.get("stop"))

            invalid = (
                active["side"] == "LONG" and live <= old_stop
            ) or (
                active["side"] == "SHORT" and live >= old_stop
            )

            if invalid:
                safe_send(build_invalidation_message(
                    symbol, "Prezzo ha raggiunto/superato il livello di stop"
                ))
                active["status"] = "INVALIDATED"
                active["invalidated_at"] = utc_now().isoformat()
                save_state(state)

        log.info(
            "%s: %s",
            symbol,
            diagnostics.get("status"),
        )
        return

    # Use the freshest quote for the final drift check.
    signal["live_price"] = tick["_mid"]
    signal["spread"] = tick["_spread"]

    decision, explanation, setup_key = lifecycle_decision(
        signal, state
    )

    if decision == "NO_UPDATE":
        log.info(
            "%s: setup unchanged; no duplicate notification",
            symbol,
        )
        return

    if decision == "INVALIDATED":
        safe_send(build_invalidation_message(
            symbol, explanation or "Condizioni tecniche compromesse"
        ))
        update_state(signal, state, setup_key, "INVALIDATED")
        save_state(state)
        return

    message = build_message(signal, decision, explanation)

    if safe_send(message):
        update_state(signal, state, setup_key, decision)
        save_state(state)

    log.info(
        "%s: %s %s score=%s",
        symbol, decision, signal["side"], signal["score"]
    )


# ===============================================================
# MAIN
# ===============================================================

def main():
    get_secret("TELEGRAM_BOT_TOKEN")
    get_secret("TELEGRAM_CHAT_ID")

    state = load_state()
    state.setdefault("setups", {})
    save_state(state)

    log.info("=" * 60)
    log.info("PREMIUM TRADING SIGNALS V5 STARTED")
    log.info("Assets: XAUUSD / USTEC")
    log.info("Minimum score: %s", MIN_SCORE)
    log.info("Reconfirmation target: %s minutes", RECONFIRM_MINUTES)
    log.info("Automatic trading: DISABLED")
    log.info("=" * 60)

    # One shared news retrieval per execution.
    news = fetch_news()

    for symbol in ASSETS:
        try:
            process_symbol(symbol, state, news)

        except requests.RequestException as exc:
            log.error("%s network/provider error: %s", symbol, exc)

        except Exception as exc:
            log.exception("%s analysis error: %s", symbol, exc)

        # Persist state after each instrument.
        save_state(state)

    log.info("V5 analysis completed")
    log.info("Persistent setup memory saved")


if __name__ == "__main__":
    main()

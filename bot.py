
"""
============================================================
PREMIUM TRADING SIGNALS V4
ADAPTIVE MULTI-FACTOR SIGNAL ENGINE
============================================================

ASSETS:
- XAUUSD
- USTEC

DATA:
- Biquote API

EXECUTION:
- Manual execution on ActivTrades MT5
- No automatic orders

ANALYSIS:
- H1 market regime
- M5 entry timing
- EMA 20 / 50 / 200
- RSI 14
- MACD 12 / 26 / 9
- ATR 14
- ADX 14
- Directional momentum
- Candle structure
- Breakout detection
- Pullback detection
- EMA reclaim
- Relative tick volume
- Adaptive stop loss
- Dynamic reward/risk targets
- Persistent signal state
- Duplicate prevention
============================================================
"""

import os
import json
import time
import logging
import requests
import pandas as pd

from pathlib import Path
from datetime import datetime, timedelta, timezone


# ============================================================
# CONFIGURATION
# ============================================================

DATA_URL = "https://biquote.io/api"
TELEGRAM_URL = "https://api.telegram.org"

STATE_FILE = Path("state.json")

TIMEOUT = 20

MIN_SCORE = 72

SCAN_INTERVAL_SECONDS = 60
RUN_WINDOW_SECONDS = 210

MAX_TICK_AGE_SECONDS = 120
MAX_M5_AGE_MINUTES = 12
MAX_H1_AGE_MINUTES = 120
MAX_D1_AGE_HOURS = 72

MAX_RELATIVE_SPREAD = 0.0015

# Risk parameters
ATR_STOP_MULTIPLIER = 1.60
SWING_BUFFER_ATR = 0.20
MAX_STOP_ATR = 2.80

TP_R_MULTIPLIERS = [1.5, 2.2, 3.0]

# Duplicate control
SIGNAL_COOLDOWN_MINUTES = 20
SCORE_IMPROVEMENT_FOR_REENTRY = 8

ASSETS = {
    "XAUUSD": "🥇 GOLD / ORO",
    "USTEC": "🇺🇸 US TECH 100 / NASDAQ",
}


# ============================================================
# LOGGING
# ============================================================

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
)

log = logging.getLogger("PremiumSignalsV4")


# ============================================================
# HTTP SESSION
# ============================================================

SESSION = requests.Session()

SESSION.headers.update({
    "User-Agent": "PremiumTradingSignals/4.0",
    "Accept": "application/json",
})


# ============================================================
# CREDENTIALS
# ============================================================

def get_secret(name):

    value = os.getenv(name, "").strip()

    if not value:
        raise RuntimeError(
            f"Missing credential: {name}"
        )

    return value


# ============================================================
# HTTP REQUEST
# ============================================================

def request_json(url, params=None):

    response = SESSION.get(
        url,
        params=params,
        timeout=TIMEOUT,
    )

    if response.status_code == 429:
        raise RuntimeError(
            "API rate limit reached"
        )

    response.raise_for_status()

    payload = response.json()

    if not isinstance(payload, dict):
        raise RuntimeError(
            "Unexpected API response"
        )

    return payload


# ============================================================
# TELEGRAM
# ============================================================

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
        timeout=TIMEOUT,
    )

    response.raise_for_status()

    result = response.json()

    if not result.get("ok"):
        raise RuntimeError(
            f"Telegram error: {result}"
        )

    return result


# ============================================================
# TICK DATA
# ============================================================

def get_tick(symbol):

    tick = request_json(
        f"{DATA_URL}/{symbol}",
        params={"allowStale": "false"},
    )

    required = [
        "bid",
        "ask",
        "mid",
        "spread",
        "timestamp",
    ]

    for field in required:
        if field not in tick:
            raise RuntimeError(
                f"{symbol}: missing tick field {field}"
            )

    timestamp = pd.to_datetime(
        tick["timestamp"],
        utc=True,
        errors="coerce",
    )

    if pd.isna(timestamp):
        raise RuntimeError(
            f"{symbol}: invalid tick timestamp"
        )

    age = (
        datetime.now(timezone.utc)
        - timestamp.to_pydatetime()
    ).total_seconds()

    if age < -30 or age > MAX_TICK_AGE_SECONDS:
        raise RuntimeError(
            f"{symbol}: stale tick"
        )

    bid = float(tick["bid"])
    ask = float(tick["ask"])
    mid = float(tick["mid"])
    spread = float(tick["spread"])

    if (
        bid <= 0
        or ask <= 0
        or mid <= 0
        or ask < bid
        or spread < 0
    ):
        raise RuntimeError(
            f"{symbol}: invalid quote"
        )

    relative_spread = spread / mid

    if relative_spread > MAX_RELATIVE_SPREAD:
        raise RuntimeError(
            f"{symbol}: spread too high"
        )

    tick["_mid"] = mid
    tick["_spread"] = spread
    tick["_age"] = age

    return tick


# ============================================================
# CANDLE DATA
# ============================================================

def get_bars(symbol, interval, limit):

    payload = request_json(
        f"{DATA_URL}/{symbol}/ohlc",
        params={
            "interval": interval,
            "limit": limit,
        },
    )

    rows = payload.get("bars", [])

    if not isinstance(rows, list) or not rows:
        raise RuntimeError(
            f"{symbol}: no {interval} candles"
        )

    df = pd.DataFrame(rows)

    required = [
        "openTime",
        "open",
        "high",
        "low",
        "close",
        "isOpen",
    ]

    for field in required:
        if field not in df.columns:
            raise RuntimeError(
                f"{symbol}: missing candle field {field}"
            )

    df = df[
        df["isOpen"].astype(bool) == False
    ].copy()

    if df.empty:
        raise RuntimeError(
            f"{symbol}: no closed candles"
        )

    df["timestamp"] = pd.to_datetime(
        df["openTime"],
        utc=True,
        errors="coerce",
    )

    for column in [
        "open",
        "high",
        "low",
        "close",
    ]:
        df[column] = pd.to_numeric(
            df[column],
            errors="coerce",
        )

    if "tickVolume" in df.columns:
        df["volume"] = pd.to_numeric(
            df["tickVolume"],
            errors="coerce",
        )

    elif "volume" in df.columns:
        df["volume"] = pd.to_numeric(
            df["volume"],
            errors="coerce",
        )

    else:
        df["volume"] = 0.0

    df = (
        df.dropna(
            subset=[
                "timestamp",
                "open",
                "high",
                "low",
                "close",
            ]
        )
        .sort_values("timestamp")
        .drop_duplicates(
            subset=["timestamp"],
            keep="last",
        )
        .reset_index(drop=True)
    )

    if len(df) < 60:
        raise RuntimeError(
            f"{symbol}: insufficient history"
        )

    return df


# ============================================================
# TECHNICAL INDICATORS
# ============================================================

def calculate_indicators(df):

    df = df.copy()

    close = df["close"]
    high = df["high"]
    low = df["low"]

    # EMA
    for period in [20, 50, 200]:

        df[f"ema{period}"] = close.ewm(
            span=period,
            adjust=False,
        ).mean()

    # RSI
    delta = close.diff()

    gain = delta.clip(
        lower=0
    ).ewm(
        alpha=1 / 14,
        adjust=False,
    ).mean()

    loss = (
        -delta.clip(lower=0)
    ).ewm(
        alpha=1 / 14,
        adjust=False,
    ).mean()

    rs = gain / loss.replace(
        0,
        float("nan"),
    )

    df["rsi"] = (
        100 - 100 / (1 + rs)
    )

    df["rsi"] = df["rsi"].fillna(50)

    # ATR
    previous_close = close.shift(1)

    true_range = pd.concat(
        [
            high - low,
            (high - previous_close).abs(),
            (low - previous_close).abs(),
        ],
        axis=1,
    ).max(axis=1)

    df["atr"] = true_range.ewm(
        alpha=1 / 14,
        adjust=False,
    ).mean()

    # MACD
    ema12 = close.ewm(
        span=12,
        adjust=False,
    ).mean()

    ema26 = close.ewm(
        span=26,
        adjust=False,
    ).mean()

    df["macd"] = ema12 - ema26

    df["macd_signal"] = df["macd"].ewm(
        span=9,
        adjust=False,
    ).mean()

    df["macd_hist"] = (
        df["macd"] - df["macd_signal"]
    )

    # ADX
    up_move = high.diff()
    down_move = -low.diff()

    plus_dm = up_move.where(
        (up_move > down_move) & (up_move > 0),
        0.0,
    )

    minus_dm = down_move.where(
        (down_move > up_move) & (down_move > 0),
        0.0,
    )

    atr_smooth = true_range.ewm(
        alpha=1 / 14,
        adjust=False,
    ).mean()

    plus_di = (
        100
        * plus_dm.ewm(
            alpha=1 / 14,
            adjust=False,
        ).mean()
        / atr_smooth.replace(0, float("nan"))
    )

    minus_di = (
        100
        * minus_dm.ewm(
            alpha=1 / 14,
            adjust=False,
        ).mean()
        / atr_smooth.replace(0, float("nan"))
    )

    dx = (
        100
        * (plus_di - minus_di).abs()
        / (plus_di + minus_di).replace(
            0,
            float("nan"),
        )
    )

    df["adx"] = dx.ewm(
        alpha=1 / 14,
        adjust=False,
    ).mean()

    df["plus_di"] = plus_di
    df["minus_di"] = minus_di

    # Relative volume
    df["volume_avg"] = df["volume"].rolling(
        20
    ).mean()

    df["volume_ratio"] = (
        df["volume"]
        / df["volume_avg"].replace(
            0,
            float("nan"),
        )
    )

    # Recent market structure
    df["resistance"] = high.shift(
        1
    ).rolling(20).max()

    df["support"] = low.shift(
        1
    ).rolling(20).min()

    # Recent swing range for adaptive stop
    df["swing_low"] = low.shift(
        1
    ).rolling(10).min()

    df["swing_high"] = high.shift(
        1
    ).rolling(10).max()

    # EMA momentum
    df["ema20_slope"] = (
        df["ema20"] - df["ema20"].shift(3)
    )

    return df


# ============================================================
# FRESHNESS VALIDATION
# ============================================================

def get_latest_bar(df, label, max_age):

    if df.empty:
        raise RuntimeError(
            f"No {label} candles"
        )

    bar = df.iloc[-1]

    timestamp = bar["timestamp"].to_pydatetime()

    age = (
        datetime.now(timezone.utc)
        - timestamp
    )

    if (
        age < timedelta(seconds=-30)
        or age > max_age
    ):
        raise RuntimeError(
            f"Stale {label} candle: {age}"
        )

    return bar


# ============================================================
# MARKET REGIME
# ============================================================

def market_regime(h1):

    price = float(h1["close"])
    ema20 = float(h1["ema20"])
    ema50 = float(h1["ema50"])
    ema200 = float(h1["ema200"])

    slope = float(h1["ema20_slope"])

    if (
        price > ema20
        and ema20 > ema50
        and slope > 0
    ):
        return "BULLISH"

    if (
        price < ema20
        and ema20 < ema50
        and slope < 0
    ):
        return "BEARISH"

    if price > ema200:
        return "MILD_BULLISH"

    if price < ema200:
        return "MILD_BEARISH"

    return "NEUTRAL"


# ============================================================
# SIGNAL SCORING
# ============================================================

def score_setup(side, h1, m5):

    score = 0
    reasons = []

    # --------------------------------------------------------
    # 1. H1 TREND CONTEXT — 20 POINTS
    # --------------------------------------------------------

    regime = market_regime(h1)

    if side == "LONG":

        if regime == "BULLISH":
            score += 20
            reasons.append("Trend H1 rialzista")

        elif regime == "MILD_BULLISH":
            score += 13
            reasons.append("Contesto H1 positivo")

        elif regime == "NEUTRAL":
            score += 7
            reasons.append("H1 neutrale")

        else:
            reasons.append("H1 contrario")

    else:

        if regime == "BEARISH":
            score += 20
            reasons.append("Trend H1 ribassista")

        elif regime == "MILD_BEARISH":
            score += 13
            reasons.append("Contesto H1 negativo")

        elif regime == "NEUTRAL":
            score += 7
            reasons.append("H1 neutrale")

        else:
            reasons.append("H1 contrario")

    # --------------------------------------------------------
    # 2. M5 EMA STRUCTURE — 15 POINTS
    # --------------------------------------------------------

    if side == "LONG":

        if (
            m5["close"] > m5["ema20"]
            and m5["ema20"] > m5["ema50"]
        ):
            score += 15
            reasons.append("EMA M5 rialziste")

        elif m5["close"] > m5["ema20"]:
            score += 9
            reasons.append("Prezzo sopra EMA20")

    else:

        if (
            m5["close"] < m5["ema20"]
            and m5["ema20"] < m5["ema50"]
        ):
            score += 15
            reasons.append("EMA M5 ribassiste")

        elif m5["close"] < m5["ema20"]:
            score += 9
            reasons.append("Prezzo sotto EMA20")

    # --------------------------------------------------------
    # 3. MACD — 15 POINTS
    # --------------------------------------------------------

    if side == "LONG":

        if (
            m5["macd"] > m5["macd_signal"]
            and m5["macd_hist"] > 0
        ):
            score += 15
            reasons.append("MACD positivo")

        elif m5["macd_hist"] > 0:
            score += 8
            reasons.append("Momentum MACD in recupero")

    else:

        if (
            m5["macd"] < m5["macd_signal"]
            and m5["macd_hist"] < 0
        ):
            score += 15
            reasons.append("MACD negativo")

        elif m5["macd_hist"] < 0:
            score += 8
            reasons.append("Momentum MACD negativo")

    # --------------------------------------------------------
    # 4. RSI — 10 POINTS
    # --------------------------------------------------------

    rsi = float(m5["rsi"])

    if side == "LONG":

        if 50 <= rsi <= 68:
            score += 10
            reasons.append("RSI favorevole")

        elif 45 <= rsi < 50:
            score += 6

        elif 68 < rsi <= 73:
            score += 5

    else:

        if 32 <= rsi <= 50:
            score += 10
            reasons.append("RSI favorevole")

        elif 50 < rsi <= 55:
            score += 6

        elif 27 <= rsi < 32:
            score += 5

    # --------------------------------------------------------
    # 5. PRICE ACTION — 20 POINTS
    # --------------------------------------------------------

    bullish = m5["close"] > m5["open"]
    bearish = m5["close"] < m5["open"]

    if side == "LONG":

        breakout = (
            pd.notna(m5["resistance"])
            and m5["close"] > m5["resistance"]
        )

        pullback = (
            abs(m5["close"] - m5["ema20"])
            <= 0.55 * m5["atr"]
            and m5["close"] > m5["ema20"]
        )

        reclaim = (
            m5["open"] < m5["ema20"]
            and m5["close"] > m5["ema20"]
        )

    else:

        breakout = (
            pd.notna(m5["support"])
            and m5["close"] < m5["support"]
        )

        pullback = (
            abs(m5["close"] - m5["ema20"])
            <= 0.55 * m5["atr"]
            and m5["close"] < m5["ema20"]
        )

        reclaim = (
            m5["open"] > m5["ema20"]
            and m5["close"] < m5["ema20"]
        )

    structure = None

    if breakout:
        score += 20
        structure = "Breakout 20 barre"
        reasons.append("Breakout confermato")

    elif reclaim:
        score += 17
        structure = "EMA20 reclaim"
        reasons.append("Recupero EMA20")

    elif pullback:
        score += 16
        structure = "Pullback EMA20"
        reasons.append("Pullback tecnico")

    # --------------------------------------------------------
    # 6. CANDLE CONFIRMATION — 10 POINTS
    # --------------------------------------------------------

    candle_ok = (
        bullish
        if side == "LONG"
        else bearish
    )

    candle_range = float(
        m5["high"] - m5["low"]
    )

    if candle_range > 0:

        body_ratio = abs(
            float(m5["close"] - m5["open"])
        ) / candle_range

    else:
        body_ratio = 0

    if candle_ok and body_ratio >= 0.55:
        score += 10
        reasons.append("Candela direzionale forte")

    elif candle_ok:
        score += 6
        reasons.append("Candela direzionale")

    # --------------------------------------------------------
    # 7. ADX — 5 POINTS
    # --------------------------------------------------------

    adx = float(m5["adx"])

    if adx >= 25:
        score += 5
        reasons.append("Forza del movimento elevata")

    elif adx >= 18:
        score += 3

    # --------------------------------------------------------
    # 8. VOLUME — 5 POINTS
    # --------------------------------------------------------

    volume_ratio = m5["volume_ratio"]

    if pd.notna(volume_ratio):

        if volume_ratio >= 1.20:
            score += 5
            reasons.append("Volume relativo elevato")

        elif volume_ratio >= 0.90:
            score += 3

    return {
        "score": min(int(score), 100),
        "regime": regime,
        "structure": structure,
        "reasons": reasons,
        "breakout": breakout,
        "pullback": pullback,
        "reclaim": reclaim,
        "candle_ok": candle_ok,
    }


# ============================================================
# ADAPTIVE STOP LOSS
# ============================================================

def calculate_risk(side, m5):

    entry = float(m5["close"])
    atr = float(m5["atr"])

    if (
        not pd.notna(atr)
        or atr <= 0
        or entry <= 0
    ):
        return None

    if side == "LONG":

        atr_stop = (
            entry - ATR_STOP_MULTIPLIER * atr
        )

        swing_stop = (
            float(m5["swing_low"])
            - SWING_BUFFER_ATR * atr
        )

        stop = min(
            atr_stop,
            swing_stop,
        )

        distance = entry - stop

    else:

        atr_stop = (
            entry + ATR_STOP_MULTIPLIER * atr
        )

        swing_stop = (
            float(m5["swing_high"])
            + SWING_BUFFER_ATR * atr
        )

        stop = max(
            atr_stop,
            swing_stop,
        )

        distance = stop - entry

    if distance <= 0:
        return None

    # Evita stop eccessivamente ampi
    if distance > MAX_STOP_ATR * atr:
        return None

    targets = []

    for multiple in TP_R_MULTIPLIERS:

        if side == "LONG":
            targets.append(
                entry + distance * multiple
            )

        else:
            targets.append(
                entry - distance * multiple
            )

    return {
        "entry": entry,
        "stop": stop,
        "risk_distance": distance,
        "risk_atr": distance / atr,
        "targets": targets,
        "atr": atr,
    }


# ============================================================
# ANALYSIS ENGINE
# ============================================================

def analyze(symbol):

    m5 = calculate_indicators(
        get_bars(symbol, "5m", 288)
    )

    h1 = calculate_indicators(
        get_bars(symbol, "1h", 250)
    )

    d1 = calculate_indicators(
        get_bars(symbol, "1d", 250)
    )

    b5 = get_latest_bar(
        m5,
        "M5",
        timedelta(minutes=MAX_M5_AGE_MINUTES),
    )

    b1h = get_latest_bar(
        h1,
        "H1",
        timedelta(minutes=MAX_H1_AGE_MINUTES),
    )

    b1d = get_latest_bar(
        d1,
        "D1",
        timedelta(hours=MAX_D1_AGE_HOURS),
    )

    # Direction from M5 structure and momentum
    bullish_bias = (
        b5["close"] > b5["ema20"]
        and b5["ema20_slope"] > 0
    )

    bearish_bias = (
        b5["close"] < b5["ema20"]
        and b5["ema20_slope"] < 0
    )

    if bullish_bias:
        side = "LONG"

    elif bearish_bias:
        side = "SHORT"

    else:
        return {
            "signal": None,
            "score": 0,
            "status": "M5 direction not confirmed",
        }

    # Calculate multi-factor score
    evaluation = score_setup(
        side,
        b1h,
        b5,
    )

    score = evaluation["score"]

    # Minimum structural requirements
    if evaluation["structure"] is None:

        return {
            "signal": None,
            "score": score,
            "status": "No valid price structure",
        }

    if not evaluation["candle_ok"]:

        return {
            "signal": None,
            "score": score,
            "status": "Candle confirmation missing",
        }

    # Avoid very weak momentum
    if (
        side == "LONG"
        and b5["macd_hist"] < 0
    ):
        return {
            "signal": None,
            "score": score,
            "status": "Negative MACD momentum",
        }

    if (
        side == "SHORT"
        and b5["macd_hist"] > 0
    ):
        return {
            "signal": None,
            "score": score,
            "status": "Positive MACD momentum",
        }

    if score < MIN_SCORE:

        return {
            "signal": None,
            "score": score,
            "status": f"Below threshold {MIN_SCORE}",
        }

    risk = calculate_risk(
        side,
        b5,
    )

    if risk is None:

        return {
            "signal": None,
            "score": score,
            "status": "Risk distance not acceptable",
        }

    # D1 context
    daily_context = "Neutral"

    if (
        b1d["close"] > b1d["ema20"]
        and b1d["ema20"] > b1d["ema50"]
    ):
        daily_context = "Bullish"

    elif (
        b1d["close"] < b1d["ema20"]
        and b1d["ema20"] < b1d["ema50"]
    ):
        daily_context = "Bearish"

    signal = {

        "symbol": symbol,
        "side": side,
        "score": score,

        "entry": risk["entry"],
        "stop": risk["stop"],
        "targets": risk["targets"],

        "risk_distance": risk["risk_distance"],
        "risk_atr": risk["risk_atr"],
        "atr": risk["atr"],

        "rsi": float(b5["rsi"]),
        "adx": float(b5["adx"]),

        "volume": (
            float(b5["volume_ratio"])
            if pd.notna(b5["volume_ratio"])
            else 0.0
        ),

        "structure": evaluation["structure"],
        "regime": evaluation["regime"],
        "daily_context": daily_context,

        "reasons": evaluation["reasons"],

        "time": b5["timestamp"].isoformat(),

    }

    return {
        "signal": signal,
        "score": score,
        "status": "Valid setup",
    }


# ============================================================
# STATE MANAGEMENT
# ============================================================

def load_state():

    try:

        data = json.loads(
            STATE_FILE.read_text(
                encoding="utf-8"
            )
        )

        if isinstance(data, dict):
            return data

    except FileNotFoundError:
        pass

    except json.JSONDecodeError:
        log.warning("Invalid state file")

    return {}


def save_state(state):

    temporary = STATE_FILE.with_suffix(".tmp")

    temporary.write_text(
        json.dumps(
            state,
            indent=2,
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    temporary.replace(STATE_FILE)


def is_new_setup(signal, state):

    old = state.get(
        signal["symbol"],
        {},
    )

    if not old.get("active", False):
        return True

    if old.get("side") != signal["side"]:
        return True

    now = datetime.now(timezone.utc)

    try:

        last_sent = datetime.fromisoformat(
            old["sent_at"]
        )

        if last_sent.tzinfo is None:
            last_sent = last_sent.replace(
                tzinfo=timezone.utc
            )

    except Exception:
        return True

    elapsed = (
        now - last_sent
    ).total_seconds() / 60

    score_improved = (
        signal["score"]
        >= old.get("score", 0)
        + SCORE_IMPROVEMENT_FOR_REENTRY
    )

    new_bar = (
        signal["time"] != old.get("bar_time")
    )

    if elapsed >= SIGNAL_COOLDOWN_MINUTES and new_bar:
        return True

    if score_improved and new_bar:
        return True

    return False


def mark_active(signal, state):

    state[signal["symbol"]] = {

        "active": True,

        "side": signal["side"],

        "structure": signal["structure"],

        "score": signal["score"],

        "bar_time": signal["time"],

        "sent_at": datetime.now(
            timezone.utc
        ).isoformat(),

    }


def mark_inactive(symbol, state):

    old = state.get(symbol, {})

    if old.get("active", False):

        state[symbol] = {

            "active": False,

            "last_side": old.get("side"),

            "last_score": old.get("score"),

            "invalidated_at": datetime.now(
                timezone.utc
            ).isoformat(),

        }

        return True

    return False


# ============================================================
# MESSAGE FORMAT
# ============================================================

def format_price(value):

    return f"{value:,.2f}"


def build_message(signal, tick):

    icon = (
        "🟢"
        if signal["side"] == "LONG"
        else "🔴"
    )

    t1, t2, t3 = signal["targets"]

    reasons = "\n".join(
        f"• {reason}"
        for reason in signal["reasons"]
    )

    return (

        f"<b>🚨 PREMIUM SETUP V4</b>\n"
        f"<b>Score: {signal['score']}/100</b>\n\n"

        f"{ASSETS[signal['symbol']]}\n"

        f"{icon} <b>{signal['side']}</b>\n\n"

        f"📍 Entry tecnica: "
        f"<code>{format_price(signal['entry'])}</code>\n"

        f"🛑 Stop Loss: "
        f"<code>{format_price(signal['stop'])}</code>\n"

        f"📏 Distanza stop: "
        f"{signal['risk_atr']:.2f} ATR\n\n"

        f"🎯 TP1: "
        f"<code>{format_price(t1)}</code>\n"

        f"🎯 TP2: "
        f"<code>{format_price(t2)}</code>\n"

        f"🎯 TP3: "
        f"<code>{format_price(t3)}</code>\n\n"

        f"📊 RSI: {signal['rsi']:.1f}\n"

        f"📈 ADX: {signal['adx']:.1f}\n"

        f"📦 Volume relativo: "
        f"{signal['volume']:.2f}x\n"

        f"🧩 Struttura: "
        f"{signal['structure']}\n"

        f"📉 Regime H1: "
        f"{signal['regime']}\n"

        f"📅 Contesto D1: "
        f"{signal['daily_context']}\n\n"

        f"<b>Conferme rilevate:</b>\n"
        f"{reasons}\n\n"

        f"💱 Prezzo medio feed: "
        f"{format_price(tick['_mid'])}\n"

        f"↔️ Spread feed: "
        f"{format_price(tick['_spread'])}\n"

        f"🕒 Candela: {signal['time']}\n\n"

        f"<i>Segnale tecnico indicativo. "
        f"Prezzi Biquote non garantiti uguali ad ActivTrades. "
        f"Verifica ingresso, spread e livelli su MT5. "
        f"Stop loss non garantito al prezzo indicato. "
        f"Score non rappresenta una probabilità di profitto. "
        f"Nessun ordine automatico.</i>"

    )


# ============================================================
# PROCESS ONE SYMBOL
# ============================================================

def process_symbol(symbol, state):

    log.info(
        "Analyzing %s",
        symbol,
    )

    tick = get_tick(symbol)

    result = analyze(symbol)

    signal = result.get("signal")

    if signal is None:

        if mark_inactive(symbol, state):
            save_state(state)

        log.info(
            "%s | No setup | Score %s | %s",
            symbol,
            result.get("score"),
            result.get("status"),
        )

        return False

    log.info(
        "%s | Candidate %s | Score %s",
        symbol,
        signal["side"],
        signal["score"],
    )

    if not is_new_setup(signal, state):

        log.info(
            "%s | Duplicate/cooldown",
            symbol,
        )

        return False

    message = build_message(
        signal,
        tick,
    )

    send_telegram(message)

    mark_active(
        signal,
        state,
    )

    save_state(state)

    log.info(
        "%s | SIGNAL SENT | %s | %s/100",
        symbol,
        signal["side"],
        signal["score"],
    )

    return True


# ============================================================
# MAIN LOOP
# ============================================================

def main():

    get_secret("TELEGRAM_BOT_TOKEN")
    get_secret("TELEGRAM_CHAT_ID")

    state = load_state()

    # Ensure persistent state file exists
    save_state(state)

    started = time.monotonic()

    total_sent = 0
    total_errors = 0

    log.info(
        "=================================================="
    )

    log.info(
        "PREMIUM TRADING SIGNALS V4 STARTED"
    )

    log.info(
        "Minimum score: %s/100",
        MIN_SCORE,
    )

    log.info(
        "Scan interval: %s seconds",
        SCAN_INTERVAL_SECONDS,
    )

    log.info(
        "Session duration: %s seconds",
        RUN_WINDOW_SECONDS,
    )

    log.info(
        "Assets: XAUUSD / USTEC"
    )

    log.info(
        "Automatic trading: DISABLED"
    )

    log.info(
        "=================================================="
    )

    next_scan = started

    while (
        time.monotonic() - started
        < RUN_WINDOW_SECONDS
    ):

        cycle_sent = 0
        cycle_errors = 0

        log.info("NEW ANALYSIS CYCLE")

        for symbol in ASSETS:

            try:

                if process_symbol(
                    symbol,
                    state,
                ):
                    cycle_sent += 1

            except requests.RequestException as exc:

                cycle_errors += 1

                log.error(
                    "%s | Provider/network error: %s",
                    symbol,
                    exc,
                )

            except Exception as exc:

                cycle_errors += 1

                log.exception(
                    "%s | Analysis error: %s",
                    symbol,
                    exc,
                )

        total_sent += cycle_sent
        total_errors += cycle_errors

        log.info(
            "Cycle finished | Signals: %s | Errors: %s",
            cycle_sent,
            cycle_errors,
        )

        next_scan += SCAN_INTERVAL_SECONDS

        remaining = (
            RUN_WINDOW_SECONDS
            - (time.monotonic() - started)
        )

        sleep_time = min(
            max(
                0,
                next_scan - time.monotonic(),
            ),
            remaining,
        )

        if sleep_time > 0:

            log.info(
                "Next scan in %.0f seconds",
                sleep_time,
            )

            time.sleep(sleep_time)

    log.info(
        "=================================================="
    )

    log.info(
        "SESSION COMPLETED"
    )

    log.info(
        "Signals sent: %s",
        total_sent,
    )

    log.info(
        "Errors: %s",
        total_errors,
    )

    log.info(
        "=================================================="
    )


# ============================================================
# START
# ============================================================

if __name__ == "__main__":

    main()

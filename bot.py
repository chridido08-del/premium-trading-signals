"""
PREMIUM TRADING SIGNALS V7 - XAUUSD + USTEC
Segnali Telegram per esecuzione MANUALE (nessun ordine automatico).

Trigger: candele M15 chiuse | Contesto: H1, H4, D1 | Gestione posizione: M5
Setup: PULLBACK, BREAKOUT, SWEEP, MOMENTUM, RANGE
Dati: biquote.io

Uso:
  python bot.py
  python bot.py backtest XAUUSD_M15.csv XAUUSD

Variabili:
TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID, MIN_SCORE, STATUS_HOURS
"""

import html
import json
import logging
import os
import sys
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import requests


# =================================================================
# CONFIGURAZIONE
# =================================================================

ASSETS = {
    "XAUUSD": {
        "name": "🥇 ORO (XAUUSD)",
        "news": "gold",
        "bt_spread": 0.30
    },
    "USTEC": {
        "name": "🇺🇸 US TECH 100 (USTEC)",
        "news": "nasdaq",
        "bt_spread": 1.5
    },
}

MIN_SCORE = int(os.getenv("MIN_SCORE") or 54)

A_SCORE = 78
B_SCORE = 66

SESSION_UTC = (6, 21)
NEWS_BLOCK_MIN = 30

MIN_STOP_ATR, MAX_STOP_ATR = 1.2, 2.8
TP_R = (1.0, 2.0, 3.0)

MIN_ROOM_R = 0.6
MAX_DRIFT_ATR = 1.0

CATCHUP_BARS = 6
CATCHUP_MIN = 95

MAX_SIGNALS_DAY = 6
COOLDOWN_MIN = 45
MAX_TRADE_HOURS = 12

STATUS_HOURS = float(os.getenv("STATUS_HOURS") or 4)

DATA_URL = "https://biquote.io/api"
STATE_FILE = Path("state.json")
ROME = ZoneInfo("Europe/Rome")

DELTA = {
    "5m": pd.Timedelta(minutes=5),
    "15m": pd.Timedelta(minutes=15),
    "1h": pd.Timedelta(hours=1),
    "4h": pd.Timedelta(hours=4),
    "1d": pd.Timedelta(days=1)
}

MIN_BARS = {
    "5m": 100,
    "15m": 120,
    "1h": 100,
    "4h": 60,
    "1d": 60
}

KEYS = {
    "15m": "m15",
    "1h": "h1",
    "4h": "h4",
    "1d": "d1"
}

SESSION = requests.Session()
SESSION.headers["User-Agent"] = "PremiumTradingSignals/7.0"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)

log = logging.getLogger("v7")


# =================================================================
# RETE: DATI E TELEGRAM
# =================================================================

def api(path, **params):
    r = SESSION.get(
        f"{DATA_URL}/{path}",
        params=params,
        timeout=20
    )
    r.raise_for_status()
    return r.json()


def send(text):
    try:
        r = SESSION.post(
            f"https://api.telegram.org/bot{os.environ['TELEGRAM_BOT_TOKEN']}/sendMessage",
            data={
                "chat_id": os.environ["TELEGRAM_CHAT_ID"],
                "text": text,
                "parse_mode": "HTML",
                "disable_web_page_preview": True
            },
            timeout=20
        )

        if not r.ok:
            log.error(
                "Telegram %s: %s",
                r.status_code,
                r.text[:200]
            )

        return r.ok

    except requests.RequestException as exc:
        log.error(
            "Telegram non raggiungibile: %s",
            type(exc).__name__
        )
        return False


def get_bars(symbol, tf):
    rows = api(
        f"{symbol}/ohlc",
        interval=tf,
        limit=500
    ).get("bars") or []

    df = pd.DataFrame(rows)

    if df.empty:
        raise RuntimeError(f"nessuna candela {tf}")

    df = df[
        df["isOpen"].astype(str).str.lower() != "true"
    ].copy()

    df["time"] = pd.to_datetime(
        df["openTime"],
        utc=True,
        format="ISO8601"
    )

    df["volume"] = (
        df["tickVolume"]
        if "tickVolume" in df
        else 0
    )

    df = df[
        ["time", "open", "high", "low", "close", "volume"]
    ].dropna()

    df = (
        df.drop_duplicates("time")
        .sort_values("time")
    )

    if tf == "1d":
        df = df[
            df["time"].dt.dayofweek != 6
        ]

    if len(df) < MIN_BARS[tf]:
        raise RuntimeError(
            f"storico {tf} insufficiente "
            f"({len(df)}/{MIN_BARS[tf]})"
        )

    return df.reset_index(drop=True)


def get_quote(symbol):
    q = api(symbol, allowStale="false")

    bid = float(q["bid"])
    ask = float(q["ask"])

    ts = pd.Timestamp(q["timestamp"])

    ts = (
        ts.tz_localize("UTC")
        if ts.tzinfo is None
        else ts
    )

    if (
        (pd.Timestamp.now(tz="UTC") - ts).total_seconds() > 300
        or not 0 < bid <= ask
    ):
        raise RuntimeError(
            "quotazione vecchia o non valida"
        )

    return {
        "bid": bid,
        "ask": ask,
        "mid": (bid + ask) / 2,
        "spread": ask - bid
    }


def get_events(now):
    """News USA ad alto impatto."""

    fmt = "%Y-%m-%dT%H:%M:%SZ"

    try:
        rows = api(
            "calendar",
            countries="US",
            importance="high",
            limit=100,
            **{
                "from": (
                    now - pd.Timedelta(hours=1)
                ).strftime(fmt),
                "to": (
                    now + pd.Timedelta(hours=36)
                ).strftime(fmt)
            }
        )

        return [
            (pd.Timestamp(e["time"]), e["name"])
            for e in rows
            if e.get("type") != "holiday"
            and e.get("timeMode", "exact") == "exact"
        ]

    except Exception as exc:
        log.warning(
            "Calendario non disponibile: %s",
            exc
        )
        return None


def headlines(symbol):
    try:
        rows = api(
            "news/market",
            symbol=ASSETS[symbol]["news"],
            maxResults=2
        )

        return [
            r["title"][:120]
            for r in rows
        ]

    except Exception:
        return []


# =================================================================
# INDICATORI E STRUTTURA
# =================================================================

def add_indicators(df):
    d = df.copy()

    c = d.close
    h = d.high
    l = d.low

    def wilder(s):
        return s.ewm(
            alpha=1 / 14,
            adjust=False
        ).mean()

    for n in (9, 20, 50, 200):
        d[f"ema{n}"] = c.ewm(
            span=n,
            adjust=False
        ).mean()

    delta = c.diff()

    up = wilder(delta.clip(lower=0))
    down = wilder(-delta.clip(upper=0))

    d["rsi"] = (
        100 * up / (up + down).replace(0, np.nan)
    ).fillna(50)

    pc = c.shift()

    tr = pd.concat(
        [
            h - l,
            (h - pc).abs(),
            (l - pc).abs()
        ],
        axis=1
    ).max(axis=1)

    d["atr"] = wilder(tr).replace(0, np.nan)

    um = h.diff()
    dm = -l.diff()

    pdi = (
        wilder(
            um.where((um > dm) & (um > 0), 0.0)
        ) / d.atr
    )

    mdi = (
        wilder(
            dm.where((dm > um) & (dm > 0), 0.0)
        ) / d.atr
    )

    d["adx"] = wilder(
        100 * (pdi - mdi).abs()
        / (pdi + mdi).replace(0, np.nan)
    ).fillna(0)

    macd = (
        c.ewm(span=12, adjust=False).mean()
        - c.ewm(span=26, adjust=False).mean()
    )

    d["macd_hist"] = (
        macd
        - macd.ewm(span=9, adjust=False).mean()
    )

    d["vol_ratio"] = (
        d.volume
        / d.volume.shift().rolling(20).mean().replace(0, np.nan)
    )

    return d


def mirror(d):
    """Specchia i prezzi per valutare gli SHORT."""

    m = d.copy()

    for col in (
        "open", "close", "ema9", "ema20",
        "ema50", "ema200", "macd_hist"
    ):
        m[col] = -d[col]

    m["high"] = -d.low
    m["low"] = -d.high
    m["rsi"] = 100 - d.rsi

    return m


def trend(d):
    x = d.iloc[-1]

    if x.ema20 > x.ema50 and x.close > x.ema50:
        return 1

    if x.ema20 < x.ema50 and x.close < x.ema50:
        return -1

    return 0


def swings(d, k=3):
    """Massimi e minimi confermati."""

    h = d.high.to_numpy()
    l = d.low.to_numpy()

    highs = [
        i for i in range(k, len(d) - k)
        if h[i] == h[i-k:i+k+1].max()
    ]

    lows = [
        i for i in range(k, len(d) - k)
        if l[i] == l[i-k:i+k+1].min()
    ]

    return highs, lows


def structure(d):
    hi, lo = swings(d.tail(100))
    d = d.tail(100)

    if len(hi) < 2 or len(lo) < 2:
        return "non definita"

    hh = (
        d.high.iloc[hi[-1]]
        > d.high.iloc[hi[-2]]
    )

    hl = (
        d.low.iloc[lo[-1]]
        > d.low.iloc[lo[-2]]
    )

    prior = (
        1 if hh and hl
        else -1 if not hh and not hl
        else 0
    )

    close = d.close.iloc[-1]

    if close > d.high.iloc[hi[-1]]:
        return (
            "CHoCH rialzista"
            if prior == -1
            else "BOS rialzista"
        )

    if close < d.low.iloc[lo[-1]]:
        return (
            "CHoCH ribassista"
            if prior == 1
            else "BOS ribassista"
        )

    return {
        1: "massimi e minimi crescenti",
        -1: "massimi e minimi decrescenti",
        0: "laterale"
    }[prior]


def divergence(d):
    """Divergenze RSI."""

    w = d.tail(60)

    hi, lo = swings(w, 2)

    recent = len(w) - 12

    good = (
        len(lo) >= 2
        and lo[-1] >= recent
        and w.low.iloc[lo[-1]] < w.low.iloc[lo[-2]]
        and w.rsi.iloc[lo[-1]] > w.rsi.iloc[lo[-2]]
    )

    bad = (
        len(hi) >= 2
        and hi[-1] >= recent
        and w.high.iloc[hi[-1]] > w.high.iloc[hi[-2]]
        and w.rsi.iloc[hi[-1]] < w.rsi.iloc[hi[-2]]
    )

    return good, bad


def patterns(d):
    a = d.iloc[-1]
    b = d.iloc[-2]

    rng = max(a.high - a.low, 1e-9)

    found = []

    if (
        b.close < b.open
        and a.close > a.open
        and a.close >= b.open
        and a.open <= b.close
    ):
        found.append("engulfing")

    if min(a.open, a.close) - a.low >= 0.5 * rng:
        found.append("pin bar di rifiuto")

    if a.close - a.open >= 0.65 * rng:
        found.append("candela direzionale forte")

    return found


def vwap(d):
    day = d[
        d.time.dt.date == d.time.iloc[-1].date()
    ]

    w = day if len(day) >= 8 else d.tail(32)

    if w.volume.sum() <= 0:
        return np.nan

    return (
        (
            (w.high + w.low + w.close) / 3
            * w.volume
        ).sum()
        / w.volume.sum()
    )


def volume_profile(d, bins=24):
    """Stima da tick volume: POC, VAH, VAL."""

    d = d.tail(96)

    edges = np.linspace(
        d.low.min(),
        d.high.max(),
        bins + 1
    )

    h = d.high.to_numpy()[:, None]
    l = d.low.to_numpy()[:, None]

    overlap = np.clip(
        np.minimum(h, edges[1:])
        - np.maximum(l, edges[:-1]),
        0,
        None
    )

    prof = (
        overlap
        / np.maximum(h - l, 1e-9)
        * d.volume.to_numpy()[:, None]
    ).sum(axis=0)

    if prof.sum() <= 0:
        return None

    poc = int(prof.argmax())

    left = right = poc

    while prof[left:right+1].sum() < 0.7 * prof.sum():

        lv = prof[left-1] if left > 0 else -1
        rv = prof[right+1] if right < bins-1 else -1

        if lv >= rv:
            left -= 1
        else:
            right += 1

    return (
        (edges[poc] + edges[poc+1]) / 2,
        edges[right+1],
        edges[left]
    )


def fib_levels(d):
    """Ritracciamenti dell'ultimo impulso."""

    w = d.tail(96)

    i_lo = int(w.low.to_numpy().argmin())
    i_hi = int(w.high.to_numpy().argmax())

    if i_lo >= i_hi:
        return {}

    lo = w.low.iloc[i_lo]
    hi = w.high.iloc[i_hi]

    return {
        r: hi - (hi - lo) * r / 100
        for r in (38.2, 50.0, 61.8)
    }


# =================================================================
# STRATEGIA
# =================================================================

def daily_bias(d1):
    day = d1.iloc[-1]

    if day.close > day.ema50 and day.ema20 > day.ema50:
        return 1

    if day.close < day.ema50 and day.ema20 < day.ema50:
        return -1

    return 0


def evaluate(f, entry, spread):

    m15 = f["m15"]
    h1 = f["h1"]
    h4 = f["h4"]
    d1 = f["d1"]

    x = m15.iloc[-1]
    prev = m15.iloc[-2]

    atr = x.atr

    t_h1 = trend(h1)
    t_h4 = trend(h4)
    t_d1 = daily_bias(d1)

    adx_h1 = h1.adx.iloc[-1]
    day = d1.iloc[-1]

    prior = m15.iloc[-21:-1]

    rng = max(x.high - x.low, 1e-9)

    green = x.close > x.open

    with_trend = (
        t_h1 == 1
        or (t_h1 == 0 and t_h4 == 1)
    )

    low4 = m15.low.iloc[-4:].min()
    rsi_low = m15.rsi.iloc[-4:].min()

    swept = any(
        x.low < level < x.close
        for level in (
            prior.low.min(),
            day.low
        )
    )

    # -------------------------------------------------------------
    # 1. RICONOSCIMENTO SETUP
    # -------------------------------------------------------------

    if (
        swept
        and green
        and x.close - x.low >= 0.5 * rng
        and (t_h1 != -1 or adx_h1 < 20)
    ):
        setup = "SWEEP"
        stop_ref = x.low - 0.2 * atr

    elif (
        with_trend
        and green
        and x.close > prior.high.max()
        and x.close - x.open >= 0.5 * rng
        and rng >= 0.6 * atr
        and not x.vol_ratio < 0.75
    ):
        setup = "BREAKOUT"
        stop_ref = low4 - 0.25 * atr

    elif (
        with_trend
        and green
        and x.close > x.ema9
        and x.close > prev.close
        and prev.low <= prev.ema9 + 0.2 * atr
        and (
            m15.low.iloc[-5:]
            <= m15.ema20.iloc[-5:] + 0.3 * atr
        ).any()
        and x.close > x.ema50 - 0.5 * atr
    ):
        setup = "PULLBACK"
        stop_ref = (
            m15.low.iloc[-6:].min()
            - 0.25 * atr
        )

    elif (
        with_trend
        and green
        and x.close > x.ema9
        and x.ema9 > x.ema20
        and m15.ema9.iloc[-4] <= m15.ema20.iloc[-4]
        and x.macd_hist > max(prev.macd_hist, 0)
    ):
        setup = "MOMENTUM"
        stop_ref = (
            m15.low.iloc[-8:].min()
            - 0.25 * atr
        )

    elif (
        t_h1 == 0
        and adx_h1 < 22
        and green
        and x.close > prev.close
        and x.close - x.low >= 0.5 * rng
        and low4 <= prior.low.min() + 0.6 * atr
        and rsi_low < 42
    ):
        setup = "RANGE"
        stop_ref = low4 - 0.25 * atr

    else:
        return None, "nessun setup"

    # -------------------------------------------------------------
    # 2. FILTRI DI SICUREZZA
    # -------------------------------------------------------------

    if x.close - x.ema20 > 3.0 * atr:
        return None, "prezzo troppo esteso"

    if x.rsi > 80:
        return None, "RSI in eccesso"

    if rng > 3 * atr:
        return None, "candela anomala (spike)"

    if abs(entry - x.close) > MAX_DRIFT_ATR * atr:
        return None, "prezzo già scappato"

    risk = entry - stop_ref

    if risk > MAX_STOP_ATR * atr:
        return None, "stop troppo largo"

    risk = max(
        risk,
        MIN_STOP_ATR * atr
    )

    if spread > 0.2 * risk:
        return None, "spread troppo alto"

    pivot = (
        day.high + day.low + day.close
    ) / 3

    h4_hi, _ = swings(h4.tail(80))

    barriers = (
        [day.high, 2 * pivot - day.low]
        + [
            h4.tail(80).high.iloc[i]
            for i in h4_hi
        ]
    )

    above = [
        b for b in barriers
        if b > entry + 0.15 * atr
    ]

    barrier = min(above) if above else None

    if (
        barrier is not None
        and (barrier - entry) / risk < MIN_ROOM_R
    ):
        return None, "ostacolo importante troppo vicino"

    # -------------------------------------------------------------
    # 3. PUNTEGGIO
    # -------------------------------------------------------------

    score = (
        {1: 25, 0: 10, -1: 0}[t_h1]
        + {1: 15, 0: 6, -1: 0}[t_h4]
    )

    score += {
        1: 10,
        0: 5,
        -1: 0
    }[t_d1]

    score += {
        "PULLBACK": 15,
        "SWEEP": 14,
        "BREAKOUT": 12,
        "MOMENTUM": 12,
        "RANGE": 18
    }[setup]

    reasons = [
        f"setup {setup.lower()} su M15"
    ]

    def add(condition, points, text):
        nonlocal score

        if condition:
            score += points
            reasons.append(text)

    found = patterns(m15)

    good_div, bad_div = divergence(m15)

    fib = fib_levels(m15)

    profile = volume_profile(m15)

    levels = (
        list(fib.values())
        + ([profile[0]] if profile else [])
        + [pivot]
    )

    low_zone = m15.low.iloc[-4:].min()

    add(
        x.macd_hist > 0,
        5,
        "momentum MACD a favore"
    )

    add(
        x.macd_hist > prev.macd_hist,
        5,
        "MACD in accelerazione"
    )

    add(
        45 <= x.rsi <= 65,
        5,
        "RSI in zona sana"
    )

    add(
        t_h1 == 1 and h1.adx.iloc[-1] >= 20,
        5,
        "trend H1 con forza (ADX)"
    )

    add(
        x.close > vwap(m15),
        5,
        "lato giusto del VWAP"
    )

    add(
        x.vol_ratio >= 1.2,
        4,
        "tick volume in aumento"
    )

    add(
        bool(found),
        5,
        ", ".join(found)
    )

    add(
        "rialzista" in structure(m15)
        or "crescenti" in structure(h1),
        4,
        "struttura a favore"
    )

    add(
        any(
            abs(low_zone - lv) <= 0.3 * atr
            for lv in levels
        ),
        4,
        "rimbalzo su livello (Fibonacci/POC/pivot)"
    )

    add(
        good_div,
        8,
        "divergenza RSI a favore"
    )

    add(
        setup == "RANGE" and rsi_low < 32,
        8,
        "RSI all'estremo del range"
    )

    if bad_div:
        score -= 10

    score = int(
        max(0, min(100, score))
    )

    if score < MIN_SCORE:
        return None, (
            f"punteggio {score} su {MIN_SCORE} richiesti"
        )

    return {
        "setup": setup,
        "score": score,
        "entry": entry,
        "risk": risk,
        "stop": entry - risk,
        "tps": [
            entry + risk * r
            for r in TP_R
        ],
        "atr": atr,
        "barrier": barrier,
        "reasons": reasons,
        "trends": (
            t_h1,
            t_h4,
            t_d1
        )
    }, None


# =================================================================
# TEMPORALITÀ
# =================================================================

def frames_at(data, t):
    """Solo candele già chiuse."""

    out = {}

    for tf, key in KEYS.items():

        n = data[key].time.searchsorted(
            t - DELTA[tf],
            side="right"
        )

        out[key] = data[key].iloc[
            max(0, n - 200):n
        ]

        if len(out[key]) < (
            30 if key == "d1" else 40
        ):
            return None

    return out


def find_signal(data, mirrored, t, bid, ask):

    best = None
    reasons = {}

    for side, source in (
        (1, data),
        (-1, mirrored)
    ):

        frames = frames_at(source, t)

        if frames is None:
            reasons[side] = "storico insufficiente"
            continue

        entry = (
            ask if side == 1
            else -bid
        )

        sig, why = evaluate(
            frames,
            entry,
            ask - bid
        )

        if why:
            reasons[side] = why

        if (
            sig
            and (
                best is None
                or sig["score"] > best["score"]
            )
        ):

            for k in (
                "entry",
                "stop",
                "atr",
                "risk",
                "barrier"
            ):

                if sig[k] is not None:
                    sig[k] = (
                        float(sig[k]) * side
                        if k in (
                            "entry",
                            "stop",
                            "barrier"
                        )
                        else float(sig[k])
                    )

            sig["tps"] = [
                float(v) * side
                for v in sig["tps"]
            ]

            sig["trends"] = tuple(
                v * side
                for v in sig["trends"]
            )

            sig["side"] = side

            best = sig

    return best, reasons


def time_block(t):

    if t.weekday() >= 5:
        return "weekend"

    if not SESSION_UTC[0] <= t.hour < SESSION_UTC[1]:
        return "fuori orario"

    if t.weekday() == 4 and t.hour >= 18:
        return "venerdì sera"

    return None


# =================================================================
# GESTIONE POSIZIONI
# =================================================================

def new_trade(symbol, sig, t):

    return {
        "symbol": symbol,
        "side": sig["side"],
        "setup": sig["setup"],
        "score": sig["score"],
        "entry": sig["entry"],
        "stop": sig["stop"],
        "risk": sig["risk"],
        "tps": sig["tps"],
        "hit": 0,
        "closed": False,
        "opened": t.isoformat(),
        "checked": None
    }


def close_trade(tr, exit_r, t):

    done = tr["hit"]

    tr["r"] = round(
        sum(TP_R[:done]) / 3
        + (3 - done) / 3 * exit_r,
        2
    )

    tr["closed"] = True
    tr["closed_at"] = t.isoformat()


def update_trade(tr, bars):

    events = []
    side = tr["side"]

    start = pd.Timestamp(tr["opened"])

    done = (
        pd.Timestamp(tr["checked"])
        if tr["checked"]
        else None
    )

    def result_r(price):
        return (
            (price - tr["entry"])
            * side
            / tr["risk"]
        )

    for b in bars[bars.time >= start].itertuples():

        if (
            tr["closed"]
            or (done is not None and b.time <= done)
        ):
            continue

        worst, best = (
            (b.low, b.high)
            if side == 1
            else (b.high, b.low)
        )

        if (worst - tr["stop"]) * side <= 0:

            fill = (
                b.open
                if (b.open - tr["stop"]) * side < 0
                else tr["stop"]
            )

            close_trade(
                tr,
                result_r(fill),
                b.time
            )

            events.append("stop")
            break

        moved = False

        while (
            tr["hit"] < 3
            and (
                best - tr["tps"][tr["hit"]]
            ) * side >= 0
        ):

            tr["hit"] += 1

            events.append(
                f"tp{tr['hit']}"
            )

            tr["stop"] = (
                tr["entry"]
                if tr["hit"] == 1
                else tr["tps"][0]
            )

            moved = True

        if tr["hit"] == 3:

            close_trade(
                tr,
                0.0,
                b.time
            )

        elif (
            moved
            and (b.close - tr["stop"]) * side <= 0
        ):

            close_trade(
                tr,
                result_r(b.close),
                b.time
            )

            events.append("stop")

        tr["checked"] = b.time.isoformat()

    return events


def expired(tr, now):

    age = now - pd.Timestamp(tr["opened"])

    return (
        age > pd.Timedelta(hours=MAX_TRADE_HOURS)
        or (
            now.weekday() == 4
            and now.hour >= 20
        )
    )


def cannot_open(trades, symbol, side, now):

    mine = [
        t for t in trades
        if t["symbol"] == symbol
    ]

    if any(
        not t["closed"] and t["hit"] == 0
        for t in mine
    ):
        return "posizione già aperta"

    if sum(
        t["opened"][:10] == now.date().isoformat()
        for t in mine
    ) >= MAX_SIGNALS_DAY:
        return "limite giornaliero"

    for t in mine:

        if (
            t["closed"]
            and t["r"] < 0
            and t["side"] == side
            and now - pd.Timestamp(t["closed_at"])
            < pd.Timedelta(minutes=COOLDOWN_MIN)
        ):
            return "pausa dopo uno stop"

    return None


# =================================================================
# MESSAGGI TELEGRAM
# =================================================================

def fmt(v):
    return f"{v:,.2f}"


def signal_message(symbol, sig, data, events, now):

    side = sig["side"]

    arrow = {
        1: "↑",
        0: "↔",
        -1: "↓"
    }

    m15 = data["m15"]
    x = data["m15"].iloc[-1]

    dist = [
        abs(v - sig["entry"])
        for v in [sig["stop"]] + sig["tps"]
    ]

    profile = volume_profile(m15)
    vw = vwap(m15)

    t1, t4, td = sig["trends"]

    grade = (
        "A" if sig["score"] >= A_SCORE
        else "B" if sig["score"] >= B_SCORE
        else "C"
    )

    warning = (
        "⚠️ Voto C, speculativo: rischia la metà del solito\n"
        if grade == "C"
        else ""
    )

    if events is None:

        news = (
            "⚠️ Calendario non disponibile: "
            "controlla le news a mano"
        )

    else:

        nxt = sorted(
            e for e in events
            if e[0] > now
        )

        news = (
            f"Prossima news USA: "
            f"{html.escape(nxt[0][1])} "
            f"{nxt[0][0].astimezone(ROME):%d/%m %H:%M}"
            if nxt
            else (
                "Nessuna news USA importante "
                "nelle prossime 36 ore"
            )
        )

    titles = "".join(
        f"\n• {html.escape(t)}"
        for t in headlines(symbol)
    )

    levels = (
        f"VWAP {fmt(vw)}"
        if np.isfinite(vw)
        else "VWAP n/d"
    )

    if profile:

        levels += (
            f" | POC {fmt(profile[0])}"
            f" | VAH {fmt(profile[1])}"
            f" | VAL {fmt(profile[2])}"
        )

    obstacle = (
        f"\nOstacolo: {fmt(sig['barrier'])}"
        if sig["barrier"] is not None
        else ""
    )

    return (
        f"<b>📡 {ASSETS[symbol]['name']}</b>\n"
        f"{'🟢 <b>BUY</b>' if side == 1 else '🔴 <b>SELL</b>'}"
        f" | {sig['setup']} | "
        f"Qualità {grade} ({sig['score']}/100)\n"
        f"{warning}\n"
        f"📍 Entry a mercato: "
        f"<code>{fmt(sig['entry'])}</code>\n"
        f"🛑 SL: <code>{fmt(sig['stop'])}</code>\n"
        f"🎯 TP1: <code>{fmt(sig['tps'][0])}</code>"
        f" → chiudi 1/3, SL a pareggio\n"
        f"🎯 TP2: <code>{fmt(sig['tps'][1])}</code>"
        f" → chiudi 1/3, SL su TP1\n"
        f"🎯 TP3: <code>{fmt(sig['tps'][2])}</code>"
        f" → chiudi il resto\n\n"
        f"<b>Su MT5 usa le distanze</b> "
        f"(il prezzo ActivTrades può differire):\n"
        f"SL {fmt(dist[0])} | TP1 {fmt(dist[1])} "
        f"| TP2 {fmt(dist[2])} | TP3 {fmt(dist[3])}\n\n"
        f"Trend H1 {arrow[t1]} | H4 {arrow[t4]} "
        f"| D1 {arrow[td]}\n"
        f"Struttura M15: {structure(m15)}\n"
        f"RSI {x.rsi:.0f} | ADX {x.adx:.0f} "
        f"| ATR {fmt(x.atr)}\n"
        f"{levels}{obstacle}\n\n"
        f"<b>Conferme</b>\n"
        + "\n".join(
            f"• {r}"
            for r in sig["reasons"]
        )
        + "\n\n"
        f"{news}{titles}\n\n"
        f"⏱ {now.astimezone(ROME):%d/%m %H:%M} "
        f"- non entrare se il prezzo si è già mosso "
        f"più di {fmt(0.4 * sig['atr'])}\n"
        f"<i>Rischia al massimo 0,5-1% del conto. "
        f"Non è una garanzia né un consiglio finanziario.</i>"
    )


def trade_message(tr, event):

    head = (
        f"{ASSETS[tr['symbol']]['name']} "
        f"{'BUY' if tr['side'] == 1 else 'SELL'}"
    )

    text = {
        "tp1": (
            "✅ TP1 raggiunto: chiudi 1/3 "
            "e porta lo SL a pareggio"
        ),
        "tp2": (
            "✅ TP2 raggiunto: chiudi 1/3 "
            "e porta lo SL su TP1"
        ),
        "tp3": (
            "🏆 TP3 raggiunto: chiudi tutto"
        ),
        "stop": (
            "🛑 SL colpito (o stop spostato): "
            "operazione chiusa"
        ),
        "expired": (
            "⌛ Segnale scaduto: chiudi a mercato"
        )
    }[event]

    result = (
        f"\nRisultato: {tr['r']:+.2f}R"
        if tr["closed"]
        and event in ("stop", "tp3", "expired")
        else ""
    )

    return (
        f"<b>{head}</b>\n{text}{result}"
    )


# =================================================================
# SCANSIONE LIVE
# =================================================================

def load_state():

    try:
        state = json.loads(
            STATE_FILE.read_text(encoding="utf-8")
        )

    except (
        FileNotFoundError,
        json.JSONDecodeError
    ):
        state = {}

    for key, default in (
        ("trades", []),
        ("last_bar", {}),
        ("rejects", {}),
        ("alerts", {}),
        ("runs", [])
    ):
        state.setdefault(key, default)

    return state


def save_state(state):

    state["trades"] = state["trades"][-500:]

    tmp = STATE_FILE.with_suffix(".tmp")

    tmp.write_text(
        json.dumps(
            state,
            indent=1,
            ensure_ascii=False
        ),
        encoding="utf-8"
    )

    tmp.replace(STATE_FILE)


def diagnosis(symbol, data, mirrored, q):

    m15 = data["m15"]
    h1 = data["h1"]

    x = m15.iloc[-1]
    prior = m15.iloc[-21:-1]

    _, reasons = find_signal(
        data,
        mirrored,
        m15.time.iloc[-1] + DELTA["15m"],
        q["bid"],
        q["ask"]
    )

    arrow = {
        1: "↑",
        0: "↔",
        -1: "↓"
    }

    return (
        f"<b>{ASSETS[symbol]['name']}</b>\n"
        f"Prezzo {fmt(q['mid'])} "
        f"| spread {fmt(q['spread'])}\n"
        f"Trend H1 {arrow[trend(h1)]} "
        f"H4 {arrow[trend(data['h4'])]} "
        f"D1 {arrow[daily_bias(data['d1'])]}"
        f" | RSI {x.rsi:.0f} "
        f"| ADX H1 {h1.adx.iloc[-1]:.0f}\n"
        f"BUY: {reasons.get(1, 'setup presente')}\n"
        f"SELL: {reasons.get(-1, 'setup presente')}\n"
        f"Da osservare: sopra {fmt(prior.high.max())} "
        f"| sotto {fmt(prior.low.min())} "
        f"| EMA20 {fmt(x.ema20)}"
    )


def process(symbol, state, events, now, report):

    data = {
        key: add_indicators(get_bars(symbol, tf))
        for tf, key in KEYS.items()
    }

    m5 = get_bars(symbol, "5m")
    m15 = data["m15"]

    open_trades = [
        t for t in state["trades"]
        if t["symbol"] == symbol
        and not t["closed"]
    ]

    # Aggiornamento posizioni aperte

    for tr in open_trades:

        for event in update_trade(tr, m5):
            send(
                trade_message(tr, event)
            )

    age = (
        now
        - (
            m15.time.iloc[-1]
            + DELTA["15m"]
        )
    )

    if age > pd.Timedelta(minutes=40):

        report.append(
            f"<b>{ASSETS[symbol]['name']}</b>: "
            f"mercato chiuso o dati fermi "
            f"da {age.total_seconds() / 60:.0f} minuti"
        )

        return

    q = get_quote(symbol)

    mirrored = {
        k: mirror(v)
        for k, v in data.items()
    }

    report.append(
        diagnosis(
            symbol,
            data,
            mirrored,
            q
        )
    )

    near_news = [
        e for e in (events or [])
        if abs(
            (e[0] - now).total_seconds()
        ) <= NEWS_BLOCK_MIN * 60
    ]

    for tr in open_trades:

        if tr["closed"]:
            continue

        if expired(tr, now):

            close_trade(
                tr,
                (
                    (q["mid"] - tr["entry"])
                    * tr["side"]
                    / tr["risk"]
                ),
                now
            )

            send(
                trade_message(tr, "expired")
            )

        elif (
            near_news
            and not tr.get("news_warned")
        ):

            tr["news_warned"] = send(
                f"⚠️ {symbol}: news USA "
                f"({html.escape(near_news[0][1])}). "
                f"Proteggi o riduci la posizione aperta."
            )

    # Ricerca nuovi segnali

    last = state["last_bar"].get(symbol)

    new = (
        m15[m15.time > pd.Timestamp(last)]
        if last
        else m15.tail(CATCHUP_BARS)
    )

    if new.empty:
        return

    newest = m15.time.iloc[-1].isoformat()

    block = (
        time_block(now)
        or (
            "news importante"
            if near_news
            else None
        )
    )

    if block:

        log.info(
            "%s: nessun nuovo segnale (%s)",
            symbol,
            block
        )

        report[-1] += (
            f"\nNuovi segnali in pausa: {block}"
        )

        state["last_bar"][symbol] = newest

        return

    for bar_time in reversed(
        new.time.tail(CATCHUP_BARS).tolist()
    ):

        close_time = (
            bar_time + DELTA["15m"]
        )

        if (
            time_block(close_time)
            or now - close_time
            > pd.Timedelta(minutes=CATCHUP_MIN)
        ):
            continue

        sig, reasons = find_signal(
            data,
            mirrored,
            close_time,
            q["bid"],
            q["ask"]
        )

        for why in reasons.values():

            if why != "nessun setup":

                key = (
                    "punteggio sotto soglia"
                    if why.startswith("punteggio")
                    else why
                )

                state["rejects"][key] = (
                    state["rejects"].get(key, 0) + 1
                )

                log.info(
                    "%s scartato: %s",
                    symbol,
                    why
                )

        if not sig:
            continue

        # Evita segnali già raggiunti dal prezzo

        after = m5[
            m5.time >= close_time
        ]

        if len(after):

            hit_stop = (
                after.low.min() <= sig["stop"]
                if sig["side"] == 1
                else after.high.max() >= sig["stop"]
            )

            hit_tp = (
                after.high.max() >= sig["tps"][0]
                if sig["side"] == 1
                else after.low.min() <= sig["tps"][0]
            )

            if hit_stop or hit_tp:
                continue

        why = cannot_open(
            state["trades"],
            symbol,
            sig["side"],
            now
        )

        if why:

            for tr in open_trades:

                if (
                    not tr["closed"]
                    and tr["side"] != sig["side"]
                    and not tr.get("opposite")
                ):

                    tr["opposite"] = send(
                        f"⚠️ {symbol}: nuovo setup "
                        f"nella direzione OPPOSTA "
                        f"({sig['score']}/100). "
                        f"Valuta di chiudere o ridurre."
                    )

            log.info(
                "%s: segnale non inviato (%s)",
                symbol,
                why
            )

            report[-1] += (
                f"\nSegnale trattenuto: {why}"
            )

            break

        view = frames_at(
            data,
            close_time
        )

        if not send(
            signal_message(
                symbol,
                sig,
                view,
                events,
                now
            )
        ):
            return

        state["trades"].append(
            new_trade(symbol, sig, now)
        )

        log.info(
            "%s: inviato %s %s %s",
            symbol,
            sig["setup"],
            sig["side"],
            sig["score"]
        )

        break

    else:

        log.info(
            "%s: nessun segnale",
            symbol
        )

    state["last_bar"][symbol] = newest


# =================================================================
# CONTROLLO E RIEPILOGHI
# =================================================================

def run_health(state, now):

    recent = [
        t for t in map(
            pd.Timestamp,
            state["runs"]
        )
        if now - t <= pd.Timedelta(hours=3)
    ]

    if len(recent) < 2:

        return (
            f"Esecuzioni nelle ultime 3 ore: {len(recent)}"
        )

    gap = max(
        b - a
        for a, b in zip(
            recent,
            recent[1:]
        )
    ).total_seconds() / 60

    text = (
        f"Esecuzioni nelle ultime 3 ore: "
        f"{len(recent)} | pausa più lunga {gap:.0f} min"
    )

    if gap > 30:

        text += (
            "\n⚠️ Pause lunghe tra le esecuzioni: "
            "alcune occasioni possono andare perse"
        )

    return text


def stats(trades):

    r = [
        t["r"]
        for t in trades
        if t["closed"]
    ]

    if not r:
        return "nessuna operazione chiusa"

    curve = np.cumsum(r)

    drawdown = (
        np.maximum.accumulate(
            np.maximum(curve, 0)
        ) - curve
    ).max()

    return (
        f"{len(r)} chiuse | "
        f"in profitto "
        f"{100 * sum(v > 0 for v in r) / len(r):.0f}% | "
        f"media {np.mean(r):+.2f}R | "
        f"totale {sum(r):+.2f}R | "
        f"max drawdown {drawdown:.2f}R"
    )


def daily_report(state, now):

    today = now.date().isoformat()

    if (
        now.weekday() >= 5
        or now.hour < SESSION_UTC[1]
        or state.get("report") == today
    ):
        return

    sent = sum(
        t["opened"][:10] == today
        for t in state["trades"]
    )

    top = sorted(
        state["rejects"].items(),
        key=lambda kv: -kv[1]
    )[:4]

    text = (
        f"<b>📊 Riepilogo {now:%d/%m}</b>\n"
        f"Segnali oggi: {sent}\n"
        f"Storico: {stats(state['trades'])}\n"
        f"Scarti: "
        f"{', '.join(f'{k} ({v})' for k, v in top) or 'nessuno'}"
    )

    if send(text):

        state["report"] = today
        state["rejects"] = {}


# =================================================================
# AVVIO BOT
# =================================================================

def run_live():

    for name in (
        "TELEGRAM_BOT_TOKEN",
        "TELEGRAM_CHAT_ID"
    ):

        if not os.getenv(name):
            raise SystemExit(
                f"Manca la variabile {name}"
            )

    now = pd.Timestamp.now(tz="UTC")

    state = load_state()

    if (
        not state.get("started_v7")
        and send(
            "✅ <b>Bot V7 attivo</b> "
            "(XAUUSD + USTEC).\n"
            "Questo messaggio deve arrivare UNA sola volta: "
            "se si ripete, il workflow non sta salvando state.json."
        )
    ):
        state["started_v7"] = now.isoformat()

    state["runs"] = (
        state["runs"] + [now.isoformat()]
    )[-100:]

    events = get_events(now)

    report = []

    for symbol in ASSETS:

        try:

            process(
                symbol,
                state,
                events,
                now,
                report
            )

        except Exception as exc:

            log.exception(
                "%s: errore",
                symbol
            )

            report.append(
                f"<b>{symbol}</b>: ⚠️ errore: "
                f"{html.escape(str(exc)[:200])}"
            )

            today = now.date().isoformat()

            if (
                not time_block(now)
                and state["alerts"].get(symbol) != today
            ):

                if send(
                    f"⚠️ Non riesco ad analizzare "
                    f"{symbol}: "
                    f"{html.escape(str(exc)[:200])}"
                ):
                    state["alerts"][symbol] = today

        save_state(state)

    manual = (
        os.getenv("GITHUB_EVENT_NAME")
        == "workflow_dispatch"
    )

    last = state.get("status_at")

    due = (
        STATUS_HOURS > 0
        and not time_block(now)
        and (
            not last
            or now - pd.Timestamp(last)
            >= pd.Timedelta(hours=STATUS_HOURS)
        )
    )

    if (manual or due) and report:

        session = (
            "in pausa (" + time_block(now) + ")"
            if time_block(now)
            else "attivi"
        )

        head = (
            f"<b>🔎 Stato del bot V7</b> - "
            f"{now.astimezone(ROME):%d/%m %H:%M}\n"
            f"Nuovi segnali: {session}\n"
            f"{run_health(state, now)}"
        )

        if send(
            "\n\n".join([head] + report)
        ):
            state["status_at"] = now.isoformat()

    daily_report(
        state,
        now
    )

    save_state(state)


# =================================================================
# BACKTEST
# =================================================================

def load_csv(path):

    raw = pd.read_csv(
        path,
        sep=None,
        engine="python"
    )

    raw.columns = [
        c.strip("<> ").lower()
        for c in raw.columns
    ]

    offset = float(
        os.getenv("CSV_UTC_OFFSET") or 2
    )

    t = (
        pd.to_datetime(
            raw["date"].astype(str)
            + " "
            + raw["time"].astype(str),
            format="mixed"
        )
        - pd.Timedelta(hours=offset)
    )

    out = raw[
        ["open", "high", "low", "close"]
    ].copy()

    out["volume"] = (
        raw["tickvol"]
        if "tickvol" in raw
        else 0
    )

    out.insert(
        0,
        "time",
        t.dt.tz_localize("UTC")
    )

    return (
        out.sort_values("time")
        .reset_index(drop=True)
    )


def backtest(path, symbol):

    m15 = load_csv(path)

    data = {
        "m15": add_indicators(m15)
    }

    for key, rule in (
        ("h1", "1h"),
        ("h4", "4h"),
        ("d1", "1D")
    ):

        g = (
            m15.set_index("time")
            .resample(rule)
            .agg({
                "open": "first",
                "high": "max",
                "low": "min",
                "close": "last",
                "volume": "sum"
            })
            .dropna()
            .reset_index()
        )

        if key == "d1":

            g = g[
                g.time.dt.dayofweek != 6
            ]

        data[key] = add_indicators(
            g.reset_index(drop=True)
        )

    mirrored = {
        k: mirror(v)
        for k, v in data.items()
    }

    spread = float(
        os.getenv("BT_SPREAD")
        or ASSETS[symbol]["bt_spread"]
    )

    trades = []
    active = []
    first = None

    for i in range(200, len(m15)):

        bar = m15.iloc[i:i+1]

        t = (
            m15.time.iloc[i]
            + DELTA["15m"]
        )

        price = float(
            m15.close.iloc[i]
        )

        for tr in active:

            update_trade(
                tr,
                bar
            )

            if (
                not tr["closed"]
                and expired(tr, t)
            ):

                close_trade(
                    tr,
                    (
                        (price - tr["entry"])
                        * tr["side"]
                        / tr["risk"]
                    ),
                    t
                )

        active = [
            tr for tr in active
            if not tr["closed"]
        ]

        if (
            time_block(t)
            or frames_at(data, t) is None
        ):
            continue

        first = (
            i
            if first is None
            else first
        )

        sig, _ = find_signal(
            data,
            mirrored,
            t,
            price - spread / 2,
            price + spread / 2
        )

        if (
            sig
            and not cannot_open(
                trades,
                symbol,
                sig["side"],
                t
            )
        ):

            tr = new_trade(
                symbol,
                sig,
                t
            )

            trades.append(tr)
            active.append(tr)

    # Costo spread

    for tr in trades:

        if tr["closed"]:
            tr["r"] -= spread / tr["risk"]

    if first is None:

        print(
            "Storico troppo corto: "
            "esporta almeno 4-6 mesi di candele M15."
        )

        return

    days = (
        m15.time.iloc[first:]
        .dt.date
        .nunique()
    )

    print(
        f"\n{symbol}: {days} giorni testati, "
        f"{len(trades)} segnali "
        f"({len(trades) / max(days, 1):.2f} al giorno)"
    )

    print(
        "Totale  :",
        stats(trades)
    )

    for setup in (
        "PULLBACK",
        "BREAKOUT",
        "SWEEP",
        "MOMENTUM",
        "RANGE"
    ):

        print(
            f"{setup:8}:",
            stats([
                t for t in trades
                if t["setup"] == setup
            ])
        )

    for grade, low, high in (
        ("A", A_SCORE, 101),
        ("B", B_SCORE, A_SCORE),
        ("C", 0, B_SCORE)
    ):

        print(
            f"Voto {grade}  :",
            stats([
                t for t in trades
                if low <= t["score"] < high
            ])
        )


# =================================================================
# MAIN
# =================================================================

if __name__ == "__main__":

    if (
        len(sys.argv) == 4
        and sys.argv[1] == "backtest"
    ):

        backtest(
            sys.argv[2],
            sys.argv[3].upper()
        )

    else:

        run_live()

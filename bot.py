"""
PREMIUM TRADING SIGNALS V7 - XAUUSD + USTEC
Segnali Telegram per esecuzione MANUALE (nessun ordine automatico).

Trigger: candele M15 chiuse | Contesto: H1, H4, D1 | Monitoraggio: M5
Setup: PULLBACK, BREAKOUT, SWEEP, MOMENTUM, RANGE
Stati: IN FORMAZIONE -> CONFERMATO -> PRONTO -> INVALIDATO / SCADUTO
Dati: biquote.io

Uso:
  python bot.py                (una scansione, per GitHub Actions)
  python bot.py loop           (continuo ogni 5 minuti, per PC o VPS)
  python bot.py backtest XAUUSD_M15.csv XAUUSD

Variabili:
TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID (obbligatorie)
MIN_SCORE, UPDATE_MIN, SUMMARY_MIN, STATUS_HOURS (0 = niente riepiloghi)
"""

import html
import json
import logging
import os
import sys
import time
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

CATCHUP_BARS = 2
CATCHUP_MIN = 30

MAX_SIGNALS_DAY = 8
COOLDOWN_MIN = 45
MAX_TRADE_HOURS = 12

# Sensibilità dei setup (nel commento il valore V7 precedente)
BREAKOUT_BARS = 16            # 20
BREAKOUT_BODY = 0.40          # 0.50
BREAKOUT_RANGE_ATR = 0.50     # 0.60
BREAKOUT_MIN_VOL = 0.65       # 0.75
PULLBACK_TOUCH_ATR = 0.35     # 0.20
PULLBACK_EMA20_ATR = 0.50     # 0.30
PULLBACK_LOOKBACK = 6         # 5
SWEEP_WICK = 0.45             # 0.50
SWEEP_ADX = 23                # 20
MOMENTUM_CROSS_BARS = 6       # 3
RANGE_ADX = 25                # 22
RANGE_EDGE_ATR = 0.90         # 0.60
RANGE_RSI = 45                # 42

# Ciclo di vita dei setup
SETUP_TTL_MIN = 15
MAX_RENEWALS = 2
RENEW_SCORE = 55
FORMING_SCORE = 50
ZONE_BACK_ATR, ZONE_AHEAD_ATR = 0.5, 0.4
DEDUP_MIN = 120
DEDUP_ATR = 0.75

# Notifiche (minuti). La tolleranza assorbe i ritardi di GitHub Actions
UPDATE_MIN = float(os.getenv("UPDATE_MIN") or 10)
SUMMARY_MIN = float(os.getenv("SUMMARY_MIN") or 15)
SUMMARIES_ON = float(os.getenv("STATUS_HOURS") or 1) > 0
SLACK_MIN = 2.5

DATA_URL = "https://biquote.io/api"
STATE_FILE = Path("state.json")
ROME = ZoneInfo("Europe/Rome")

ARROW = {1: "↑", 0: "↔", -1: "↓"}
SIDE = {1: "BUY", -1: "SELL"}
DOT = {1: "🟢", -1: "🔴"}
BIAS = {1: "📈 rialzista", 0: "↔ laterale/incerta", -1: "📉 ribassista"}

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


def split_message(text, limit=3900):
    """Telegram accetta al massimo 4096 caratteri: divide per righe."""

    parts, current = [], ""

    for line in text.split("\n"):

        if current and len(current) + len(line) + 1 > limit:
            parts.append(current)
            current = line
        else:
            current = f"{current}\n{line}" if current else line

    parts.append(current)
    return parts


def post_telegram(text, silent=False):

    for attempt in (1, 2):

        try:
            r = SESSION.post(
                f"https://api.telegram.org/bot{os.environ['TELEGRAM_BOT_TOKEN']}/sendMessage",
                data={
                    "chat_id": os.environ["TELEGRAM_CHAT_ID"],
                    "text": text,
                    "parse_mode": "HTML",
                    "disable_notification": silent,
                    "disable_web_page_preview": True
                },
                timeout=20
            )

        except requests.RequestException as exc:
            log.error(
                "Telegram non raggiungibile: %s",
                type(exc).__name__
            )
            return False

        if r.ok:
            return True

        if r.status_code == 429 and attempt == 1:

            try:
                wait = r.json()["parameters"]["retry_after"]
            except (ValueError, KeyError, TypeError):
                wait = 5

            time.sleep(min(wait, 30))
            continue

        log.error(
            "Telegram %s: %s",
            r.status_code,
            r.text[:200]
        )
        return False

    return False


def send(text, silent=False):
    """silent=True: messaggio informativo, arriva senza suono."""

    return all(
        post_telegram(part, silent)
        for part in split_message(text)
    )


def notify(state, text, now):
    """Messaggi importanti: se l'invio fallisce si riprova al giro dopo."""

    if not send(text):
        state["outbox"].append(
            {"at": now.isoformat(), "text": text}
        )


def flush_outbox(state, now):

    keep = []

    for item in state["outbox"]:

        if now - pd.Timestamp(item["at"]) > pd.Timedelta(minutes=60):
            continue

        if not send(
            f"🕓 <i>In ritardo, evento delle {hhmm(item['at'])}</i>\n"
            f"{item['text']}"
        ):
            keep.append(item)

    state["outbox"] = keep[-20:]


def to_utc(value):
    ts = pd.Timestamp(value)

    return (
        ts.tz_localize("UTC")
        if ts.tzinfo is None
        else ts.tz_convert("UTC")
    )


def get_bars(symbol, tf):
    rows = api(
        f"{symbol}/ohlc",
        interval=tf,
        limit=500
    ).get("bars") or []

    df = pd.DataFrame(rows)

    if df.empty:
        raise RuntimeError(f"nessuna candela {tf}")

    df["time"] = pd.to_datetime(
        df["openTime"],
        utc=True,
        format="ISO8601"
    )

    # Solo candele chiuse
    if "isOpen" in df:
        df = df[
            df["isOpen"].astype(str).str.lower() != "true"
        ].copy()
    else:
        df = df[
            df["time"] + DELTA[tf] <= pd.Timestamp.now(tz="UTC")
        ].copy()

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

    ts = to_utc(q["timestamp"])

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

    fmt_date = "%Y-%m-%dT%H:%M:%SZ"

    try:
        rows = api(
            "calendar",
            countries="US",
            importance="high",
            limit=100,
            **{
                "from": (
                    now - pd.Timedelta(hours=1)
                ).strftime(fmt_date),
                "to": (
                    now + pd.Timedelta(hours=36)
                ).strftime(fmt_date)
            }
        )

        return [
            (to_utc(e["time"]), e["name"])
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
    older = m15.iloc[-22:-2]
    brk_high = m15.high.iloc[-(BREAKOUT_BARS + 1):-1].max()

    rng = max(x.high - x.low, 1e-9)

    green = x.close > x.open

    # Trend nascente: H1 ancora neutro ma M15 già allineato
    early_trend = (
        t_h1 == 0
        and t_h4 != -1
        and x.close > x.ema9 > x.ema20 > x.ema50
    )

    with_trend = (
        t_h1 == 1
        or (t_h1 == 0 and t_h4 == 1)
        or early_trend
    )

    low4 = m15.low.iloc[-4:].min()
    rsi_low = m15.rsi.iloc[-4:].min()

    swept = any(
        x.low < level < x.close
        for level in (
            prior.low.min(),
            prior.low.tail(12).min(),
            day.low
        )
    )

    # Sweep in due candele: la prima buca, la seconda recupera
    swept_two = any(
        prev.low < level
        and prev.close <= level < x.close
        for level in (
            older.low.min(),
            older.low.tail(12).min(),
            day.low
        )
    )

    recent_cross = (
        m15.ema9.iloc[-(MOMENTUM_CROSS_BARS + 1):-1]
        <= m15.ema20.iloc[-(MOMENTUM_CROSS_BARS + 1):-1]
    ).any()

    macd_turn = (
        x.macd_hist > 0
        and (m15.macd_hist.iloc[-4:-1] <= 0).any()
    )

    level = None

    # -------------------------------------------------------------
    # 1. RICONOSCIMENTO SETUP
    # -------------------------------------------------------------

    if (
        (swept or swept_two)
        and green
        and x.close - x.low >= SWEEP_WICK * rng
        and (t_h1 != -1 or adx_h1 < SWEEP_ADX)
    ):
        setup = "SWEEP"
        stop_ref = (
            x.low if swept else min(x.low, prev.low)
        ) - 0.2 * atr

    elif (
        with_trend
        and green
        and x.close > brk_high
        and x.close - x.open >= BREAKOUT_BODY * rng
        and rng >= BREAKOUT_RANGE_ATR * atr
        and not x.vol_ratio < BREAKOUT_MIN_VOL
    ):
        setup = "BREAKOUT"
        stop_ref = low4 - 0.25 * atr
        level = brk_high

    elif (
        with_trend
        and green
        and x.close > x.ema9
        and x.close > prev.close
        and min(
            prev.low - prev.ema9,
            x.low - x.ema9
        ) <= PULLBACK_TOUCH_ATR * atr
        and (
            m15.low.iloc[-PULLBACK_LOOKBACK:]
            <= m15.ema20.iloc[-PULLBACK_LOOKBACK:]
            + PULLBACK_EMA20_ATR * atr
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
        and (recent_cross or macd_turn)
        and x.macd_hist > max(prev.macd_hist, 0)
    ):
        setup = "MOMENTUM"
        stop_ref = (
            m15.low.iloc[-8:].min()
            - 0.25 * atr
        )

    elif (
        ((t_h1 == 0 and adx_h1 < RANGE_ADX) or adx_h1 < 16)
        and green
        and x.close > prev.close
        and x.close - x.low >= 0.5 * rng
        and low4 <= prior.low.min() + RANGE_EDGE_ATR * atr
        and x.close <= (prior.low.min() + prior.high.max()) / 2
        and rsi_low < RANGE_RSI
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
            f"punteggio {score} su {MIN_SCORE} richiesti "
            f"({setup})"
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
        "ref": x.close,
        "stop_ref": stop_ref,
        "level": level,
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


def side_signal(source, side, t, bid, ask):
    """Valuta un lato e riporta i prezzi in scala reale."""

    frames = frames_at(source, t)

    if frames is None:
        return None, "storico insufficiente"

    sig, why = evaluate(
        frames,
        ask if side == 1 else -bid,
        ask - bid
    )

    if not sig:
        return None, why

    for k in (
        "entry", "stop", "barrier",
        "ref", "stop_ref", "level"
    ):
        if sig[k] is not None:
            sig[k] = float(sig[k]) * side

    sig["atr"] = float(sig["atr"])
    sig["risk"] = float(sig["risk"])
    sig["tps"] = [float(v) * side for v in sig["tps"]]
    sig["trends"] = tuple(v * side for v in sig["trends"])
    sig["side"] = side

    return sig, None


def find_signal(data, mirrored, t, bid, ask):

    best = None
    reasons = {}

    for side, source in (
        (1, data),
        (-1, mirrored)
    ):

        sig, why = side_signal(source, side, t, bid, ask)

        if why:
            reasons[side] = why

        if (
            sig
            and (
                best is None
                or sig["score"] > best["score"]
            )
        ):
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
# GESTIONE POSIZIONI SIMULATE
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
    """Blocchi di rischio: limite giornaliero e pausa dopo uno stop."""

    mine = [
        t for t in trades
        if t["symbol"] == symbol
    ]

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


def same_trade(trades, symbol, side, now, entry, atr):
    """Segnale quasi identico: si riconferma, non si duplica."""

    for t in trades:

        if t["symbol"] != symbol or t["side"] != side:
            continue

        age = now - pd.Timestamp(t["opened"])

        if age < pd.Timedelta(minutes=SETUP_TTL_MIN):
            return t

        if (
            not t["closed"]
            and t["hit"] == 0
            and age < pd.Timedelta(minutes=DEDUP_MIN)
            and abs(entry - t["entry"]) < DEDUP_ATR * atr
        ):
            return t

    return None


# =================================================================
# ANALISI DI MERCATO (anche senza setup)
# =================================================================
# Le funzioni lavorano in "prospettiva BUY": per il SELL ricevono
# i dati specchiati.

def tech_score(f):
    """Punteggio di mercato 0-100, solo da candele chiuse."""

    m15 = f["m15"]
    x = m15.iloc[-1]
    prev = m15.iloc[-2]
    shape = structure(m15)

    score = (
        {1: 20, 0: 8, -1: 0}[trend(f["h1"])]
        + {1: 15, 0: 6, -1: 0}[trend(f["h4"])]
        + {1: 10, 0: 5, -1: 0}[daily_bias(f["d1"])]
    )

    for condition, points in (
        (x.ema9 > x.ema20, 8),
        (x.close > x.ema50, 7),
        (x.close > x.ema200, 5),
        (x.macd_hist > 0, 8),
        (x.macd_hist > prev.macd_hist, 5),
        (x.close > vwap(m15), 8),
        ("rialzista" in shape or "crescenti" in shape, 7),
    ):
        if condition:
            score += points

    if 50 <= x.rsi <= 70:
        score += 7
    elif 45 <= x.rsi < 50:
        score += 3

    return int(score)


def market_notes(f):
    """Segnali di forza e debolezza per un lato."""

    m15 = f["m15"]
    h1 = f["h1"]
    x = m15.iloc[-1]
    hist = m15.macd_hist

    strong, weak = [], []

    if hist.iloc[-1] > hist.iloc[-2] > hist.iloc[-3]:
        strong.append("MACD in accelerazione")
    elif hist.iloc[-1] < hist.iloc[-2] < hist.iloc[-3]:
        weak.append("MACD in calo")

    if (
        trend(h1) == 1
        and h1.adx.iloc[-1] >= 20
        and h1.adx.iloc[-1] > h1.adx.iloc[-4]
    ):
        strong.append("ADX H1 in crescita")
    elif h1.adx.iloc[-1] < 18:
        weak.append("ADX H1 debole")

    if x.vol_ratio >= 1.2:
        strong.append(f"tick volume {x.vol_ratio:.1f}x")
    elif x.vol_ratio < 0.7:
        weak.append("tick volume basso")

    good, bad = divergence(m15)

    if good:
        strong.append("divergenza RSI favorevole")

    if bad:
        weak.append("divergenza RSI contraria")

    if x.rsi > 70:
        weak.append("RSI in eccesso")

    strong.extend(patterns(m15))

    return strong, weak


def watch_text(f, side):
    """Cosa deve succedere per avere un'opportunità."""

    m15 = f["m15"]
    x = m15.iloc[-1]
    high = m15.high.iloc[-BREAKOUT_BARS:].max()
    low = m15.low.iloc[-20:].min()

    return (
        f"chiusura M15 {'sopra' if side == 1 else 'sotto'} "
        f"{fmt(high * side)} (breakout), "
        f"ritorno verso EMA20 {fmt(x.ema20 * side)} con candela "
        f"{'verde' if side == 1 else 'rossa'} (pullback), "
        f"falsa rottura di {fmt(low * side)} (sweep)"
    )


def explain(f, why):

    if why != "nessun setup":
        return why

    x = f["m15"].iloc[-1]
    t_h1 = trend(f["h1"])

    if t_h1 == -1:
        return "trend H1 contrario"

    if x.close <= x.open:
        return "manca la candela M15 di conferma"

    if t_h1 == 0 and trend(f["h4"]) != 1:
        return "H1 senza direzione e nessun rimbalzo da un estremo"

    return "nessun breakout, pullback o rimbalzo sull'ultima M15"


def forming(f, price, m5):
    """Setup vicino a scattare: (nome, livello) oppure None."""

    m15 = f["m15"]
    x = m15.iloc[-1]
    prev = m15.iloc[-2]
    atr = x.atr

    t_h1 = trend(f["h1"])
    adx_h1 = f["h1"].adx.iloc[-1]
    with_trend = t_h1 == 1 or (t_h1 == 0 and trend(f["h4"]) == 1)

    high = m15.high.iloc[-BREAKOUT_BARS:].max()
    low = m15.low.iloc[-20:].min()

    if (
        m5.low.iloc[-3:].min() < low < price <= low + atr
        and (t_h1 != -1 or adx_h1 < SWEEP_ADX)
    ):
        return "SWEEP", low

    if with_trend and high - 0.35 * atr <= price <= high + 0.5 * atr:
        return "BREAKOUT", high

    if (
        with_trend
        and x.ema9 > x.ema20
        and x.ema50 - 0.5 * atr
        <= price
        <= x.ema9 + PULLBACK_TOUCH_ATR * atr
    ):
        return "PULLBACK", x.ema9

    if (
        with_trend
        and x.ema9 <= x.ema20 <= x.ema9 + 0.15 * atr
        and x.macd_hist > prev.macd_hist
    ):
        return "MOMENTUM", x.ema20

    if (
        t_h1 == 0
        and adx_h1 < RANGE_ADX
        and price <= low + RANGE_EDGE_ATR * atr
        and x.rsi < RANGE_RSI
    ):
        return "RANGE", low

    return None


def forming_hint(name, level, side):

    over = "sopra" if side == 1 else "sotto"
    colour = "verde" if side == 1 else "rossa"

    return {
        "BREAKOUT": f"serve una chiusura M15 {over} {fmt(level)}",
        "SWEEP": f"falsa rottura di {fmt(level)} in corso, serve la chiusura M15 {over} il livello",
        "PULLBACK": f"prezzo in zona EMA, serve una M15 {colour} che chiuda {over} {fmt(level)}",
        "MOMENTUM": f"EMA9 vicina alla EMA20 ({fmt(level)}), serve una M15 {colour} di conferma",
        "RANGE": f"vicino all'estremo del range {fmt(level)}, serve il rimbalzo in chiusura M15",
    }[name]


def analyze(data, mirrored, m5s, q):

    t_close = data["m15"].time.iloc[-1] + DELTA["15m"]

    view = {
        "price": q["mid"],
        "spread": q["spread"],
        "sides": {}
    }

    for side, source in ((1, data), (-1, mirrored)):

        f = frames_at(source, t_close)

        if f is None:
            raise RuntimeError("storico insufficiente")

        sig, why = side_signal(
            source, side, t_close, q["bid"], q["ask"]
        )

        score = tech_score(f)
        form = None

        if why and why.startswith("punteggio"):

            value = int(why.split()[1])
            name = why.split("(")[-1].rstrip(")")

            if value >= MIN_SCORE - 8:
                form = (
                    name,
                    f"punteggio {value}, ne servono {MIN_SCORE}"
                )

        elif why == "nessun setup":

            found = forming(
                f,
                q["ask"] if side == 1 else -q["bid"],
                m5s[side]
            )

            if found and (
                found[0] in ("SWEEP", "RANGE")
                or score >= FORMING_SCORE
            ):
                form = (
                    found[0],
                    forming_hint(found[0], float(found[1]) * side, side)
                )

        view["sides"][side] = {
            "frames": f,
            "score": score,
            "why": explain(f, why) if why else None,
            "forming": form,
            "watch": watch_text(f, side),
            "notes": market_notes(f),
        }

    gap = view["sides"][1]["score"] - view["sides"][-1]["score"]

    view["bias"] = 1 if gap >= 15 else -1 if gap <= -15 else 0

    return view


# =================================================================
# CICLO DI VITA DEI SETUP
# =================================================================

def plan(s, entry):
    """Stessa regola V7: stop strutturale (min 1.2 ATR), TP 1R-2R-3R."""

    side = s["side"]

    risk = max(
        (entry - s["stop_ref"]) * side,
        MIN_STOP_ATR * s["atr"]
    )

    return {
        "entry": entry,
        "risk": risk,
        "stop": entry - side * risk,
        "tps": [entry + side * risk * r for r in TP_R]
    }


def in_zone(s, price):
    return s["zone"][0] <= price <= s["zone"][1]


def rr_problem(s, entry, spread):

    side = s["side"]
    raw = (entry - s["stop_ref"]) * side

    if raw > MAX_STOP_ATR * s["atr"]:
        return "stop troppo largo, rischio/rendimento non più valido"

    risk = max(raw, MIN_STOP_ATR * s["atr"])

    if spread > 0.2 * risk:
        return "spread troppo alto"

    if s["barrier"] is not None:

        gap = (s["barrier"] - entry) * side

        if 0 < gap < MIN_ROOM_R * risk:
            return "ostacolo importante troppo vicino, R/R non più valido"

    return None


def m5_state(m5):
    x = m5.iloc[-1]
    above = x.close > x.ema20
    rising = x.macd_hist > m5.macd_hist.iloc[-2]

    if above and rising:
        return 1

    if not above and not rising:
        return -1

    return 0


def make_setup(symbol, sig, bar_time, now):

    side = sig["side"]
    atr = sig["atr"]
    ref = sig["ref"]

    back = ref - side * ZONE_BACK_ATR * atr
    floor = sig["stop_ref"] + side * 0.5 * atr
    back = side * max(back * side, floor * side)

    s = {
        "symbol": symbol,
        "side": side,
        "setup": sig["setup"],
        "score": sig["score"],
        "status": "confirmed",
        "created": now.isoformat(),
        "touched": now.isoformat(),
        "bar": bar_time.isoformat(),
        "valid_until": (
            now + pd.Timedelta(minutes=SETUP_TTL_MIN)
        ).isoformat(),
        "ref": ref,
        "level": sig["level"],
        "stop_ref": sig["stop_ref"],
        "atr": atr,
        "barrier": sig["barrier"],
        "zone": sorted([back, ref + side * ZONE_AHEAD_ATR * atr]),
        "reasons": sig["reasons"],
        "trends": list(sig["trends"]),
        "renewals": 0,
        "traded": False,
        "health": "stabile",
        "health_why": [],
        "notified_health": "stabile",
        "notified_at": now.isoformat(),
        "tech": 0
    }

    s["plan"] = plan(s, ref)

    return s


def active_setups(state, symbol):
    return [
        s for s in list(state["setups"].values())
        if s["symbol"] == symbol
    ]


def setup_title(s):
    return (
        f"{ASSETS[s['symbol']]['name']} "
        f"{DOT[s['side']]} {SIDE[s['side']]} · {s['setup']}"
    )


def close_setup(state, s, status, reason, now):
    """status: 'invalid' oppure 'expired'."""

    state["setups"].pop(f"{s['symbol']}:{s['side']}", None)

    s.update(
        status=status,
        closed_at=now.isoformat(),
        reason=reason
    )

    state["setup_history"] = (state["setup_history"] + [s])[-300:]

    head = (
        "❌ SETUP INVALIDATO"
        if status == "invalid"
        else "⌛ SETUP SCADUTO"
    )

    if s["traded"]:
        tail = (
            "Se sei entrato a mano su ActivTrades, valuta di chiudere o ridurre."
            if status == "invalid"
            else "Non entrare adesso. Se sei già entrato, gestisci con SL e TP."
        ) + " La simulazione resta monitorata."
    else:
        tail = "Nessun ingresso registrato: non aprire su questo segnale."

    notify(
        state,
        f"<b>{head}</b>\n{setup_title(s)}\n"
        f"Motivo: {reason}\n{tail}",
        now
    )


def expire_setups(state, symbol, now, reason, grace=0):

    for s in active_setups(state, symbol):

        if now >= (
            pd.Timestamp(s["valid_until"])
            + pd.Timedelta(minutes=grace)
        ):
            close_setup(state, s, "expired", reason, now)


def invalidation(s, f, m5, exit_price, entry_price):
    """Motivo di invalidazione (prezzi in prospettiva BUY) o None."""

    side = s["side"]
    atr = s["atr"]
    stop = s["plan"]["stop"] * side

    since = m5[m5.time >= pd.Timestamp(s["created"])]

    if exit_price <= stop or (len(since) and since.low.min() <= stop):
        return f"rotto il livello di invalidazione {fmt(s['plan']['stop'])}"

    if s["status"] == "confirmed":

        tp1 = s["plan"]["tps"][0] * side

        if entry_price >= tp1 or (len(since) and since.high.max() >= tp1):
            return "TP1 raggiunto senza ingresso, rischio/rendimento non più valido"

    x = f["m15"].iloc[-1]

    # I controlli seguenti richiedono una nuova candela M15 chiusa
    if x.time <= pd.Timestamp(s["bar"]):
        return None

    if trend(f["h1"]) == -1 and s["trends"][0] * side != -1:
        return "inversione del trend H1"

    if "ribassista" in structure(f["m15"]) and x.close < x.ema20:
        return "struttura M15 girata contro il setup"

    if (
        s["setup"] == "BREAKOUT"
        and s["level"] is not None
        and x.close < s["level"] * side - 0.3 * atr
    ):
        return "falso breakout: la M15 è rientrata oltre il livello rotto"

    if (
        s["setup"] in ("PULLBACK", "BREAKOUT", "MOMENTUM")
        and x.close < x.ema50 - 0.25 * atr
    ):
        return "chiusura M15 oltre la EMA50 contro il setup"

    return None


def setup_health(s, f, m5, score):
    """Rafforzato / stabile / indebolito, solo da dati reali."""

    x = f["m15"].iloc[-1]
    x5 = m5.iloc[-1]
    hist = f["m15"].macd_hist

    weak, strong = [], []

    if x5.close < x5.ema20 and x5.macd_hist < 0:
        weak.append("M5 ha perso slancio")

    if hist.iloc[-1] < hist.iloc[-2] < hist.iloc[-3]:
        weak.append("MACD M15 in calo")

    if divergence(f["m15"])[1]:
        weak.append("divergenza RSI contraria")

    if x.close < x.ema20:
        weak.append("M15 oltre EMA20 contro il setup")

    if x5.close > x5.ema20 and x5.macd_hist > 0:
        strong.append("M5 a favore")

    if x5.close - s["ref"] * s["side"] >= 0.5 * s["atr"]:
        strong.append("prezzo avanzato di oltre 0,5 ATR")

    if hist.iloc[-1] > hist.iloc[-2] > hist.iloc[-3]:
        strong.append("MACD M15 in accelerazione")

    if score <= s["tech"] - 12:
        weak.append(f"punteggio sceso da {s['tech']} a {score}")
        return "indebolito", weak

    if len(weak) >= 2:
        return "indebolito", weak

    if score >= s["tech"] + 8:
        strong.append(f"punteggio salito da {s['tech']} a {score}")
        return "rafforzato", strong

    if len(strong) >= 2 and not weak:
        return "rafforzato", strong

    return "stabile", []


def try_ready(state, symbol, s, ctx, now):
    """CONFERMATO -> PRONTO se prezzo, M5 e R/R sono d'accordo."""

    side = s["side"]
    q = ctx["q"]
    price = q["ask"] if side == 1 else q["bid"]

    if (
        ctx["block"]
        or not in_zone(s, price)
        or m5_state(ctx["m5"][side]) == -1
        or rr_problem(s, price, q["spread"])
        or cannot_open(state["trades"], symbol, side, now)
    ):
        return False

    ready = dict(
        s,
        status="ready",
        plan=plan(s, price),
        ready_at=now.isoformat(),
        valid_until=(
            now + pd.Timedelta(minutes=SETUP_TTL_MIN)
        ).isoformat(),
        notified_at=now.isoformat()
    )

    existing = same_trade(
        state["trades"], symbol, side, now, price, s["atr"]
    )

    notes = list(ctx["notes"])

    if existing:
        notes.append(
            f"🔁 Stesso movimento di un segnale già registrato a "
            f"{fmt(existing['entry'])}: non raddoppiare l'esposizione"
        )
    elif any(
        t["symbol"] == symbol and t["side"] == side and not t["closed"]
        for t in state["trades"]
    ):
        notes.append(
            "⚠️ C'è già una simulazione aperta nello stesso verso: non sommare il rischio"
        )

    if not send(
        signal_message(
            symbol, ready, ctx["view"]["sides"][1]["frames"],
            ctx["events"], now, price, notes
        )
    ):
        return False

    s.update(ready)

    if not existing:
        state["trades"].append(
            new_trade(
                symbol,
                dict(
                    s["plan"],
                    side=side,
                    setup=s["setup"],
                    score=s["score"]
                ),
                now
            )
        )

    s["traded"] = True

    log.info("%s: PRONTO %s %s", symbol, s["setup"], SIDE[side])

    return True


def reconfirm(state, s, sig, bar_time, ctx, now):
    """Una nuova candela M15 conferma un setup già attivo."""

    old_score, old_setup = s["score"], s["setup"]

    fresh = make_setup(s["symbol"], sig, bar_time, now)

    # Un setup già PRONTO conserva i livelli comunicati
    if s["status"] == "ready":
        for k in (
            "created", "status", "plan", "zone", "ref",
            "stop_ref", "atr", "barrier", "traded", "ready_at"
        ):
            fresh[k] = s[k]

    fresh["tech"] = ctx["view"]["sides"][s["side"]]["score"]

    q = ctx["q"]
    price = q["ask"] if s["side"] == 1 else q["bid"]
    where = (
        "in zona"
        if in_zone(fresh, price)
        else "FUORI zona, non inseguire"
    )

    change = f"Punteggio setup {old_score} → {sig['score']}"

    if old_setup != sig["setup"]:
        change += f" | strategia {old_setup} → {sig['setup']}"

    if not send(
        f"<b>🔁 SETUP RICONFERMATO</b>\n{setup_title(fresh)}\n"
        f"Nuova M15 di conferma. {change}\n"
        f"Stato: {'PRONTO' if fresh['status'] == 'ready' else 'CONFERMATO'}\n"
        f"Prezzo {fmt(price)} ({where})\n"
        f"Zona {fmt(fresh['zone'][0])} - {fmt(fresh['zone'][1])} "
        f"| SL {fmt(fresh['plan']['stop'])}\n"
        f"Valido fino alle {hhmm(fresh['valid_until'])}"
    ):
        return False

    s.clear()
    s.update(fresh)

    if s["status"] == "confirmed":
        try_ready(state, s["symbol"], s, ctx, now)

    return True


def warn_opposite(state, symbol, sig):

    for tr in state["trades"]:

        if (
            tr["symbol"] == symbol
            and not tr["closed"]
            and tr["side"] != sig["side"]
            and not tr.get("opposite")
        ):

            tr["opposite"] = send(
                f"⚠️ {symbol}: nuovo setup nella direzione OPPOSTA "
                f"({SIDE[sig['side']]} {sig['score']}/100). "
                f"Se hai la posizione su ActivTrades, valuta di chiudere o ridurre."
            )


def register_setup(state, symbol, sig, bar_time, ctx, now):
    """Ritorna (gestito, nota). gestito=False: riprovare."""

    side = sig["side"]
    key = f"{symbol}:{side}"
    mark = f"{key}:{bar_time.isoformat()}"

    # La stessa candela non genera due volte la stessa opportunità
    if mark in state["used_bars"]:
        return True, None

    active = state["setups"].get(key)

    if active:

        if not reconfirm(state, active, sig, bar_time, ctx, now):
            return False, None

    else:

        why = cannot_open(state["trades"], symbol, side, now)

        if why:
            warn_opposite(state, symbol, sig)
            log.info("%s: segnale non inviato (%s)", symbol, why)
            return True, f"Segnale {SIDE[side]} trattenuto: {why}"

        opposite = state["setups"].get(f"{symbol}:{-side}")

        ctx["notes"] = []

        if opposite:
            ctx["notes"].append(
                f"🔄 Inversione: sostituisce il setup {SIDE[-side]} precedente"
            )
            close_setup(
                state,
                opposite,
                "invalid",
                f"inversione: confermato un setup {SIDE[side]} ({sig['score']}/100)",
                now
            )

        warn_opposite(state, symbol, sig)

        s = make_setup(symbol, sig, bar_time, now)
        s["tech"] = ctx["view"]["sides"][side]["score"]

        if not try_ready(state, symbol, s, ctx, now):

            q = ctx["q"]

            if not send(
                signal_message(
                    symbol, s, ctx["view"]["sides"][1]["frames"],
                    ctx["events"], now,
                    q["ask"] if side == 1 else q["bid"],
                    ctx["notes"]
                )
            ):
                return False, None

        state["setups"][key] = s

        log.info(
            "%s: nuovo setup %s %s %s",
            symbol, s["setup"], SIDE[side], s["score"]
        )

    state["used_bars"] = (state["used_bars"] + [mark])[-200:]

    return True, None


def review_setup(state, symbol, s, ctx, now, updates):
    """Scadenza, promozione a PRONTO e aggiornamenti di forza."""

    side = s["side"]
    view = ctx["view"]["sides"][side]
    q = ctx["q"]
    price = q["ask"] if side == 1 else q["bid"]

    health, why = setup_health(
        s, view["frames"], ctx["m5"][side], view["score"]
    )

    s["health"], s["health_why"] = health, why

    valid_until = pd.Timestamp(s["valid_until"])

    if now >= valid_until:

        if ctx["block"]:
            reason = f"validità terminata ({ctx['block']})"
        elif now - valid_until > pd.Timedelta(minutes=30):
            reason = "validità terminata durante una pausa delle esecuzioni"
        elif s["renewals"] >= MAX_RENEWALS:
            reason = "durata massima raggiunta senza una nuova candela di conferma"
        elif view["score"] < RENEW_SCORE:
            reason = f"condizioni non più sufficienti (punteggio {view['score']}/100)"
        elif health == "indebolito":
            reason = "movimento indebolito: " + ", ".join(why)
        elif not in_zone(s, price):
            reason = (
                "il movimento è già partito, prezzo oltre la zona d'ingresso"
                if (price - s["ref"]) * side > 0
                else "prezzo andato contro il setup, fuori dalla zona d'ingresso"
            )
        else:
            reason = rr_problem(s, price, q["spread"])

        if reason:
            close_setup(state, s, "expired", reason, now)
            return

        s["renewals"] += 1
        s["valid_until"] = (
            now + pd.Timedelta(minutes=SETUP_TTL_MIN)
        ).isoformat()
        s["notified_health"] = health
        s["notified_at"] = now.isoformat()

        notify(
            state,
            f"<b>🔁 ANCORA VALIDO</b>\n{setup_title(s)}\n"
            f"Rivalutato alla scadenza: punteggio mercato {view['score']}/100, "
            f"prezzo {fmt(price)} in zona.\n"
            f"Rinnovo {s['renewals']}/{MAX_RENEWALS}, "
            f"valido fino alle {hhmm(s['valid_until'])}",
            now
        )

        if s["status"] == "confirmed":
            try_ready(state, symbol, s, ctx, now)

        return

    if s["status"] == "confirmed" and try_ready(state, symbol, s, ctx, now):
        return

    changed = (
        health != s["notified_health"]
        and (health != "stabile" or s["notified_health"] == "indebolito")
    )

    if changed and elapsed(s["notified_at"], UPDATE_MIN, now):

        label = {
            "rafforzato": "💪 SETUP RAFFORZATO",
            "indebolito": "⚠️ SETUP INDEBOLITO",
            "stabile": "↩️ SETUP TORNATO STABILE"
        }[health]

        def mark(s=s, health=health):
            s["notified_health"] = health
            s["notified_at"] = now.isoformat()

        updates.append((
            f"<b>{label}</b>\n{setup_title(s)}\n"
            f"{', '.join(why) or 'debolezza rientrata'}\n"
            f"Prezzo {fmt(price)} | valido fino alle {hhmm(s['valid_until'])}",
            mark
        ))


def market_updates(state, symbol, view, now, updates):
    """Formazioni, cambi di direzione e di punteggio (ogni 10 minuti)."""

    memory = state["market"].setdefault(symbol, {})
    memory.pop("stale_told", None)

    baseline = {
        "bias": view["bias"],
        "score1": view["sides"][1]["score"],
        "score-1": view["sides"][-1]["score"]
    }

    if "bias" not in memory:
        memory.update(baseline)

    if not elapsed(memory.get("update_at"), UPDATE_MIN, now):
        return

    lines, marks = [], {}

    buy_old, sell_old = memory["score1"], memory["score-1"]
    buy, sell = baseline["score1"], baseline["score-1"]

    if view["bias"] != memory["bias"]:
        lines.append(
            f"🔄 Direzione: da {BIAS[memory['bias']]} a {BIAS[view['bias']]} "
            f"(BUY {buy_old} → {buy}, SELL {sell_old} → {sell})"
        )

    elif abs(buy - buy_old) >= 20 or abs(sell - sell_old) >= 20:
        lines.append(
            f"📊 Punteggi: BUY {buy_old} → {buy}, SELL {sell_old} → {sell}"
        )

    for side in (1, -1):

        form = view["sides"][side]["forming"]
        key = f"forming{side}"
        seen = memory.get(key)

        if (
            form
            and f"{symbol}:{side}" not in state["setups"]
            and (
                not seen
                or elapsed(seen["at"], 45, now)
            )
        ):
            lines.append(
                f"🟡 {SIDE[side]} {form[0]} IN FORMAZIONE: {form[1]}. "
                f"Non è un ingresso: serve la conferma M15."
            )
            marks[key] = {"name": form[0], "at": now.isoformat()}

    if not lines:
        return

    def mark():
        memory.update(baseline)
        memory.update(marks)
        memory["update_at"] = now.isoformat()

    updates.append((
        f"<b>{ASSETS[symbol]['name']}</b> {fmt(view['price'])}\n"
        + "\n".join(lines),
        mark
    ))


# =================================================================
# MESSAGGI TELEGRAM
# =================================================================

def fmt(v):
    return f"{v:,.2f}"


def hhmm(value):
    return pd.Timestamp(value).astimezone(ROME).strftime("%H:%M")


def elapsed(since, minutes, now):
    return (
        not since
        or now - pd.Timestamp(since)
        >= pd.Timedelta(minutes=minutes - SLACK_MIN)
    )


def next_news(events, now):

    if events is None:
        return (
            "⚠️ Calendario non disponibile: "
            "controlla le news a mano"
        )

    nxt = sorted(
        e for e in events
        if e[0] > now
    )

    return (
        f"Prossima news USA: "
        f"{html.escape(nxt[0][1])} "
        f"{nxt[0][0].astimezone(ROME):%d/%m %H:%M}"
        if nxt
        else (
            "Nessuna news USA importante "
            "nelle prossime 36 ore"
        )
    )


def signal_message(symbol, s, data, events, now, price, notes=()):

    side = s["side"]
    p = s["plan"]
    ready = s["status"] == "ready"

    m15 = data["m15"]
    x = m15.iloc[-1]

    dist = [
        abs(v - p["entry"])
        for v in [p["stop"]] + p["tps"]
    ]

    profile = volume_profile(m15)
    vw = vwap(m15)

    t1, t4, td = s["trends"]

    grade = (
        "A" if s["score"] >= A_SCORE
        else "B" if s["score"] >= B_SCORE
        else "C"
    )

    warnings = list(notes)

    if grade == "C":
        warnings.insert(
            0,
            "⚠️ Voto C, speculativo: rischia la metà del solito"
        )

    status = (
        "🚀 PRONTO per un possibile ingresso"
        if ready
        else "✅ CONFERMATO: attendi il prezzo in zona, non inseguire"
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
        f"\nOstacolo: {fmt(s['barrier'])}"
        if s["barrier"] is not None
        else ""
    )

    return (
        f"<b>📡 SEGNALE · {ASSETS[symbol]['name']}</b>\n"
        f"{DOT[side]} <b>{SIDE[side]}</b>"
        f" | {s['setup']} | "
        f"Qualità {grade} ({s['score']}/100)\n"
        f"Stato: <b>{status}</b>\n"
        + "".join(f"{w}\n" for w in warnings)
        + "\n"
        f"💲 Prezzo attuale: <code>{fmt(price)}</code>\n"
        f"📍 Zona d'ingresso: <code>{fmt(s['zone'][0])}</code>"
        f" - <code>{fmt(s['zone'][1])}</code>\n"
        f"🛑 SL: <code>{fmt(p['stop'])}</code>\n"
        f"🎯 TP1: <code>{fmt(p['tps'][0])}</code>"
        f" → chiudi 1/3, SL a pareggio\n"
        f"🎯 TP2: <code>{fmt(p['tps'][1])}</code>"
        f" → chiudi 1/3, SL su TP1\n"
        f"🎯 TP3: <code>{fmt(p['tps'][2])}</code>"
        f" → chiudi il resto\n"
        f"⚖️ R/R: "
        + " · ".join(f"TP{i} 1:{r:g}" for i, r in enumerate(TP_R, 1))
        + ("" if ready else "\n<i>Livelli indicativi: si aggiornano quando è PRONTO.</i>")
        + "\n\n"
        f"<b>Su MT5 usa le distanze</b> "
        f"(il prezzo ActivTrades può differire):\n"
        f"SL {fmt(dist[0])} | TP1 {fmt(dist[1])} "
        f"| TP2 {fmt(dist[2])} | TP3 {fmt(dist[3])}\n\n"
        f"Timeframe M15 | Trend H1 {ARROW[t1]} | H4 {ARROW[t4]} "
        f"| D1 {ARROW[td]}\n"
        f"Struttura M15: {structure(m15)}\n"
        f"RSI {x.rsi:.0f} | ADX {x.adx:.0f} "
        f"| ATR {fmt(x.atr)}\n"
        f"{levels}{obstacle}\n\n"
        f"<b>Conferme</b>\n"
        + "\n".join(
            f"• {r}"
            for r in s["reasons"]
        )
        + "\n\n"
        f"{next_news(events, now)}{titles}\n\n"
        f"⏱ {now.astimezone(ROME):%d/%m %H:%M} "
        f"| valido fino alle {hhmm(s['valid_until'])}\n"
        f"<i>È un segnale, non un ordine eseguito: il bot non apre "
        f"operazioni e non vede il tuo conto ActivTrades.</i>\n"
        f"<i>Rischia al massimo 0,5-1% del conto. "
        f"Non è una garanzia né un consiglio finanziario.</i>"
    )


def trade_message(tr, event):

    head = (
        f"{ASSETS[tr['symbol']]['name']} "
        f"{SIDE[tr['side']]}"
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
            "⌛ Tempo massimo raggiunto: chiudi a mercato"
        )
    }[event]

    result = (
        f"\nRisultato simulato: {tr['r']:+.2f}R"
        if tr["closed"]
        and event in ("stop", "tp3", "expired")
        else ""
    )

    return (
        f"<b>🧪 SIMULAZIONE · {head}</b>\n{text}{result}\n"
        f"<i>Le indicazioni valgono solo se hai aperto tu "
        f"l'operazione su ActivTrades.</i>"
    )


# =================================================================
# RIEPILOGO
# =================================================================

def setup_lines(state, symbol, now):

    lines = []

    for s in active_setups(state, symbol):

        health = {
            "stabile": "ancora valido",
            "rafforzato": "rafforzato",
            "indebolito": "indebolito"
        }[s["health"]]

        lines.append(
            f"{DOT[s['side']]} {SIDE[s['side']]} {s['setup']}: "
            f"{'PRONTO' if s['status'] == 'ready' else 'CONFERMATO'}, "
            f"{health}, scade {hhmm(s['valid_until'])}"
        )

    since = (
        pd.Timestamp(state["status_at"])
        if state.get("status_at")
        else now - pd.Timedelta(minutes=SUMMARY_MIN)
    )

    for s in state["setup_history"][-12:]:

        if s["symbol"] == symbol and pd.Timestamp(s["closed_at"]) > since:

            lines.append(
                f"▪️ {SIDE[s['side']]} {s['setup']}: "
                f"{'invalidato' if s['status'] == 'invalid' else 'scaduto'} "
                f"({s['reason']})"
            )

    for tr in state["trades"]:

        if tr["symbol"] == symbol and not tr["closed"]:

            lines.append(
                f"🧪 Simulazione {SIDE[tr['side']]} da {fmt(tr['entry'])}: "
                f"TP presi {tr['hit']}/3, SL {fmt(tr['stop'])}"
            )

    return lines


def diagnosis(item, state, now, force_full):
    """Blocco del riepilogo per uno strumento: (testo, funzione mark)."""

    symbol = item["symbol"]
    name = ASSETS[symbol]["name"]
    memory = state["market"].setdefault(symbol, {})

    if item.get("stale"):

        def mark_stale():
            memory["stale_told"] = True

        return f"<b>{name}</b>: {item['stale']}", mark_stale

    view = item["view"]
    buy, sell = view["sides"][1], view["sides"][-1]
    f = buy["frames"]
    x = f["m15"].iloc[-1]
    old = memory.get("summary")

    lines = setup_lines(state, symbol, now)

    snapshot = {
        "price": view["price"],
        "bias": view["bias"],
        "buy": buy["score"],
        "sell": sell["score"],
        "what": [
            f"{s['side']}:{s['setup']}:{s['status']}:{s['health']}"
            for s in active_setups(state, symbol)
        ] + [
            f"{side}:{view['sides'][side]['forming'][0]}"
            for side in (1, -1)
            if view["sides"][side]["forming"]
        ]
    }

    def mark():
        memory["summary"] = snapshot
        memory.update({
            "bias": view["bias"],
            "score1": buy["score"],
            "score-1": sell["score"]
        })

    changed = (
        force_full
        or not old
        or old["bias"] != snapshot["bias"]
        or abs(old["buy"] - buy["score"]) >= 8
        or abs(old["sell"] - sell["score"]) >= 8
        or abs(old["price"] - view["price"]) >= 0.5 * x.atr
        or old["what"] != snapshot["what"]
    )

    def delta(key, value):
        return f" ({value - old[key]:+d})" if old and value != old[key] else ""

    move = (
        f" ({view['price'] - old['price']:+,.2f})"
        if old else ""
    )

    head = (
        f"<b>{name}</b> {fmt(view['price'])}{move}\n"
        f"Direzione: {BIAS[view['bias']]} | punteggio mercato "
        f"BUY {buy['score']}{delta('buy', buy['score'])} · "
        f"SELL {sell['score']}{delta('sell', sell['score'])} (su 100)"
    )

    why = "\n".join(
        f"{SIDE[side]}: "
        f"{view['sides'][side]['why'] or 'condizioni presenti sull’ultima M15'}"
        for side in (1, -1)
    )

    extra = list(lines)

    if item.get("note"):
        extra.append(item["note"])

    if not changed:
        return "\n".join(
            [head, "Nessuna variazione rilevante. Senza ingresso perché:", why]
            + extra
            + [
                f"Da osservare: sopra {fmt(f['m15'].high.iloc[-BREAKOUT_BARS:].max())} "
                f"| sotto {fmt(f['m15'].low.iloc[-BREAKOUT_BARS:].min())} "
                f"| EMA20 {fmt(x.ema20)}"
            ]
        ), mark

    lead = 1 if buy["score"] >= sell["score"] else -1
    strong, weak = view["sides"][lead]["notes"]

    for side in (1, -1):

        form = view["sides"][side]["forming"]

        if form and f"{symbol}:{side}" not in state["setups"]:
            extra.append(
                f"🟡 {SIDE[side]} {form[0]} in formazione: {form[1]}"
            )

    return "\n".join(
        [
            head,
            f"Trend H1 {ARROW[trend(f['h1'])]} H4 {ARROW[trend(f['h4'])]} "
            f"D1 {ARROW[daily_bias(f['d1'])]} | spread {fmt(view['spread'])}",
            f"RSI {x.rsi:.0f} | ADX H1 {f['h1'].adx.iloc[-1]:.0f} "
            f"| ATR {fmt(x.atr)} | {structure(f['m15'])}",
            f"Forza {SIDE[lead]}: {', '.join(strong) or 'nessun segnale netto'}",
            f"Debolezza {SIDE[lead]}: {', '.join(weak) or 'nessun segnale netto'}",
            why,
            f"Per un BUY: {buy['watch']}",
            f"Per un SELL: {sell['watch']}",
        ]
        + extra
    ), mark


def send_periodic(state, report, updates, events, now):

    # Il riepilogo forzato vale solo per "Run workflow" premuto a mano,
    # non per le esecuzioni lanciate dal timer (ORIGINE=timer)
    manual = (
        os.getenv("GITHUB_EVENT_NAME") == "workflow_dispatch"
        and os.getenv("ORIGINE") != "timer"
    )
    block = time_block(now)

    due = (
        SUMMARIES_ON
        and not block
        and elapsed(state.get("status_at"), SUMMARY_MIN, now)
    )

    # Con mercati fermi e già segnalati non si ripete il messaggio
    fresh = any(
        not item.get("stale")
        or not state["market"].get(item["symbol"], {}).get("stale_told")
        for item in report
    )

    if report and (manual or (due and fresh)):

        head = (
            f"<b>🔎 RIEPILOGO V7 · {now.astimezone(ROME):%d/%m %H:%M}</b>\n"
            f"<i>Informativo, non è un segnale.</i> "
            f"Nuovi segnali: {'in pausa (' + block + ')' if block else 'attivi'}\n"
            f"{next_news(events, now)}"
        )

        health = run_health(state, now)

        if manual or "⚠️" in health:
            head += f"\n{health}"

        blocks = [
            diagnosis(item, state, now, manual)
            for item in report
        ]

        if send(
            "\n\n".join([head] + [text for text, _ in blocks]),
            silent=True
        ):

            state["status_at"] = now.isoformat()

            for _, mark in blocks + updates:
                mark()

    elif (
        updates
        and not block
        and elapsed(state.get("status_at"), UPDATE_MIN, now)
    ):

        if send(
            "\n\n".join(
                [f"<b>🔔 AGGIORNAMENTO {hhmm(now)}</b> <i>(informativo)</i>"]
                + [text for text, _ in updates]
            ),
            silent=True
        ):

            for _, mark in updates:
                mark()


# =================================================================
# SCANSIONE LIVE
# =================================================================

def load_state():

    state = {}

    try:
        state = json.loads(
            STATE_FILE.read_text(encoding="utf-8")
        )

        if not isinstance(state, dict):
            raise ValueError("formato non valido")

    except FileNotFoundError:
        pass

    except ValueError as exc:

        backup = STATE_FILE.with_suffix(".corrotto.json")
        STATE_FILE.replace(backup)
        log.error("state.json illeggibile (%s), copia in %s", exc, backup)
        state = {}

    for key, default in (
        ("trades", []),
        ("last_bar", {}),
        ("rejects", {}),
        ("alerts", {}),
        ("runs", []),
        ("setups", {}),
        ("setup_history", []),
        ("used_bars", []),
        ("market", {}),
        ("outbox", [])
    ):
        state.setdefault(key, default)

    return state


def save_state(state):

    old = state["trades"][:-500]

    state["trades"] = (
        [t for t in old if not t["closed"]]
        + state["trades"][-500:]
    )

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


def scan_new_bars(symbol, state, ctx, now):
    """Cerca nuovi setup nelle candele M15 appena chiuse."""

    data, mirrored, q = ctx["data"], ctx["mirrored"], ctx["q"]
    m5 = ctx["m5"][1]
    m15 = data["m15"]

    last = state["last_bar"].get(symbol)

    new = (
        m15[m15.time > pd.Timestamp(last)]
        if last
        else m15.tail(CATCHUP_BARS)
    )

    if new.empty:
        return None

    newest = m15.time.iloc[-1]

    if ctx["block"]:

        log.info(
            "%s: nessun nuovo segnale (%s)",
            symbol,
            ctx["block"]
        )

        state["last_bar"][symbol] = newest.isoformat()

        return f"Nuovi segnali in pausa: {ctx['block']}"

    note = None
    retry = False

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

        # Scarti dovuti solo alla quotazione: si riprova al giro dopo
        if (
            not sig
            and bar_time == newest
            and any(
                w in ("prezzo già scappato", "spread troppo alto")
                for w in reasons.values()
            )
        ):
            retry = True
            continue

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

        handled, note = register_setup(
            state, symbol, sig, bar_time, ctx, now
        )

        if not handled:
            return None

        break

    else:

        log.info(
            "%s: nessun nuovo segnale",
            symbol
        )

    if not retry:
        state["last_bar"][symbol] = newest.isoformat()

    return note


def process(symbol, state, events, now, report, updates):

    data = {
        key: add_indicators(get_bars(symbol, tf))
        for tf, key in KEYS.items()
    }

    m5 = add_indicators(get_bars(symbol, "5m"))
    m15 = data["m15"]

    open_trades = [
        t for t in state["trades"]
        if t["symbol"] == symbol
        and not t["closed"]
    ]

    # Aggiornamento posizioni simulate

    for tr in open_trades:

        for event in update_trade(tr, m5):
            notify(state, trade_message(tr, event), now)

    age = (
        now
        - (
            m15.time.iloc[-1]
            + DELTA["15m"]
        )
    )

    if age > pd.Timedelta(minutes=40):

        expire_setups(state, symbol, now, "mercato chiuso o dati fermi")

        report.append({
            "symbol": symbol,
            "stale": (
                f"mercato chiuso o dati fermi "
                f"da {age.total_seconds() / 60:.0f} minuti"
            )
        })

        return

    q = get_quote(symbol)

    mirrored = {
        k: mirror(v)
        for k, v in data.items()
    }

    m5s = {1: m5, -1: mirror(m5)}

    view = analyze(data, mirrored, m5s, q)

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

            notify(state, trade_message(tr, "expired"), now)

        elif (
            near_news
            and not tr.get("news_warned")
        ):

            tr["news_warned"] = send(
                f"⚠️ {symbol}: news USA "
                f"({html.escape(near_news[0][1])}). "
                f"Se hai la posizione su ActivTrades, proteggi o riduci."
            )

    ctx = {
        "data": data,
        "mirrored": mirrored,
        "m5": m5s,
        "q": q,
        "view": view,
        "events": events,
        "notes": [],
        "block": (
            time_block(now)
            or ("news importante" if near_news else None)
        )
    }

    # 1. Invalidazioni dei setup attivi

    for s in active_setups(state, symbol):

        side = s["side"]

        why = invalidation(
            s,
            view["sides"][side]["frames"],
            m5s[side],
            q["bid"] if side == 1 else -q["ask"],
            q["ask"] if side == 1 else -q["bid"]
        )

        if why:
            close_setup(state, s, "invalid", why, now)

    # 2. Nuovi setup e riconferme

    note = scan_new_bars(symbol, state, ctx, now)

    # 3. Scadenze, PRONTO, forza e debolezza

    for s in active_setups(state, symbol):

        if s["touched"] != now.isoformat():
            review_setup(state, symbol, s, ctx, now, updates)

    if not ctx["block"]:
        market_updates(state, symbol, view, now, updates)

    report.append({
        "symbol": symbol,
        "view": view,
        "note": note
    })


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

    if gap > 20:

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

    closed = [
        s["status"]
        for s in state["setup_history"]
        if s["created"][:10] == today
    ]

    top = sorted(
        state["rejects"].items(),
        key=lambda kv: -kv[1]
    )[:4]

    text = (
        f"<b>📊 Riepilogo {now:%d/%m}</b>\n"
        f"Segnali simulati oggi: {sent}\n"
        f"Setup chiusi: {closed.count('invalid')} invalidati, "
        f"{closed.count('expired')} scaduti\n"
        f"Storico simulato: {stats(state['trades'])}\n"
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

    flush_outbox(state, now)

    if (
        not state.get("v7_update")
        and send(
            "✅ <b>Bot V7 aggiornato e attivo</b> "
            "(XAUUSD + USTEC).\n"
            "Riepiloghi frequenti, stati dei setup e validità di 15 minuti.\n"
            "Questo messaggio deve arrivare UNA sola volta: "
            "se si ripete, il workflow non sta salvando state.json."
        )
    ):
        state["v7_update"] = state["started_v7"] = now.isoformat()

    state["runs"] = (
        state["runs"] + [now.isoformat()]
    )[-100:]

    events = get_events(now)

    report = []
    updates = []

    for symbol in ASSETS:

        try:

            process(
                symbol,
                state,
                events,
                now,
                report,
                updates
            )

        except Exception as exc:

            log.exception(
                "%s: errore",
                symbol
            )

            expire_setups(
                state, symbol, now,
                "dati non disponibili, impossibile rivalutare",
                grace=10
            )

            report.append({
                "symbol": symbol,
                "stale": f"⚠️ errore: {html.escape(str(exc)[:200])}"
            })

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

    # Un errore nei riepiloghi non deve far perdere lo stato
    for step, args in (
        (send_periodic, (state, report, updates, events, now)),
        (daily_report, (state, now))
    ):

        try:
            step(*args)
        except Exception:
            log.exception("errore in %s", step.__name__)

    save_state(state)


def run_loop():
    """Per PC o VPS sempre accesi: una scansione ogni 5 minuti."""

    log.info("Modalità continua ogni 5 minuti (Ctrl+C per fermare)")

    while True:

        try:
            run_live()
        except Exception:
            log.exception("scansione fallita, riprovo al prossimo giro")

        # Allineato a :00, :05, :10... con 15 secondi per chiudere le candele
        time.sleep(300 - time.time() % 300 + 15)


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
    """Misura i criteri di ingresso (non il ciclo CONFERMATO/PRONTO)."""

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
            and not same_trade(
                trades,
                symbol,
                sig["side"],
                t,
                sig["entry"],
                sig["atr"]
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

    elif sys.argv[1:] == ["loop"]:

        run_loop()

    else:

        run_live()

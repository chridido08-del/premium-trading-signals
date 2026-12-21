
"""
============================================================
PREMIUM TRADING SIGNALS — PROFESSIONAL SIGNAL ALERT BOT
============================================================

STRUMENTI:
- XAUUSD  -> GOLD / ORO
- USTEC   -> US TECH 100 / NASDAQ

PIATTAFORMA:
- ActivTrades MT5
- TradingView per verifica grafica

DATA PROVIDER:
- Biquote API

MODALITA':
- SOLO ANALISI E NOTIFICHE TELEGRAM
- NESSUN ORDINE AUTOMATICO
- NESSUNA GESTIONE AUTOMATICA DEL CAPITALE

SISTEMA OPERATIVO:
- Scansione interna ogni 60 secondi
- Sessione di scansione di 210 secondi
- Avvio programmato GitHub Actions ogni 5 minuti
- Notifica solo di nuovi setup validi
- Anti-duplicazione persistente
- Controllo freschezza dei dati

STRATEGIA:
- Trend principale H1 + conferma M5
- D1 come contesto aggiuntivo
- EMA 20 / EMA 50 / EMA 200
- RSI 14
- MACD 12 / 26 / 9
- ATR 14
- Volume relativo
- Breakout 20 barre
- Pullback EMA20
- Score minimo 80/100
- Stop Loss 1.5 ATR
- Target 1.5R / 2.5R / 3.5R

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
# CONFIGURAZIONE GENERALE
# ============================================================

DATA_URL = "https://biquote.io/api"
TELEGRAM_URL = "https://api.telegram.org"

MIN_SCORE = 80

STATE_FILE = Path("state.json")

TIMEOUT = 20

SCAN_INTERVAL_SECONDS = 60
RUN_WINDOW_SECONDS = 210

MAX_TICK_AGE_SECONDS = 120
MAX_M5_AGE_MINUTES = 12
MAX_H1_AGE_MINUTES = 120
MAX_D1_AGE_HOURS = 72

MAX_RELATIVE_SPREAD = 0.0015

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

log = logging.getLogger("PremiumSignals")


# ============================================================
# SESSIONE HTTP
# ============================================================

SESSION = requests.Session()

SESSION.headers.update({
    "User-Agent": "PremiumTradingSignals/3.0",
    "Accept": "application/json",
})


# ============================================================
# CREDENZIALI
# ============================================================

def get_secret(name):

    value = os.getenv(name, "").strip()

    if not value:
        raise RuntimeError(
            f"Credenziale mancante: {name}"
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

    if response.status_code == 404:
        raise RuntimeError(
            f"Dato non disponibile: {url}"
        )

    if response.status_code == 429:
        retry_after = response.headers.get(
            "Retry-After",
            "60",
        )

        raise RuntimeError(
            f"Limite API raggiunto. Retry: {retry_after}"
        )

    response.raise_for_status()

    try:
        payload = response.json()

    except ValueError as exc:
        raise RuntimeError(
            "Risposta JSON non valida"
        ) from exc

    if not isinstance(payload, dict):
        raise RuntimeError(
            "Formato API inatteso"
        )

    return payload


# ============================================================
# TELEGRAM
# ============================================================

def send_telegram(message):

    token = get_secret("TELEGRAM_BOT_TOKEN")
    chat_id = get_secret("TELEGRAM_CHAT_ID")

    url = f"{TELEGRAM_URL}/bot{token}/sendMessage"

    response = SESSION.post(
        url,
        data={
            "chat_id": chat_id,
            "text": message,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        },
        timeout=TIMEOUT,
    )

    response.raise_for_status()

    try:
        payload = response.json()

    except ValueError as exc:
        raise RuntimeError(
            "Risposta Telegram non valida"
        ) from exc

    if not isinstance(payload, dict) or not payload.get("ok"):
        raise RuntimeError(
            f"Invio Telegram non confermato: {payload}"
        )

    return payload


# ============================================================
# CONTROLLO TICK
# ============================================================

def get_tick(symbol):

    tick = request_json(
        f"{DATA_URL}/{symbol}",
        params={"allowStale": "false"},
    )

    required = (
        "bid",
        "ask",
        "mid",
        "spread",
        "timestamp",
    )

    missing = [
        field for field in required
        if field not in tick
    ]

    if missing:
        raise RuntimeError(
            f"{symbol}: campi tick mancanti: {missing}"
        )

    stamp = pd.to_datetime(
        tick["timestamp"],
        utc=True,
        errors="coerce",
    )

    if pd.isna(stamp):
        raise RuntimeError(
            f"{symbol}: timestamp non valido"
        )

    age = (
        datetime.now(timezone.utc)
        - stamp.to_pydatetime()
    ).total_seconds()

    if age < -30 or age > MAX_TICK_AGE_SECONDS:
        raise RuntimeError(
            f"{symbol}: tick non aggiornato ({age:.0f}s)"
        )

    bid, ask, mid, spread = map(
        float,
        (
            tick["bid"],
            tick["ask"],
            tick["mid"],
            tick["spread"],
        ),
    )

    if (
        bid <= 0
        or ask <= 0
        or mid <= 0
        or ask < bid
        or spread < 0
    ):
        raise RuntimeError(
            f"{symbol}: quotazione non valida"
        )

    relative_spread = spread / mid

    if relative_spread > MAX_RELATIVE_SPREAD:
        raise RuntimeError(
            f"{symbol}: spread eccessivo "
            f"({relative_spread:.5%})"
        )

    tick["_mid"] = mid
    tick["_spread"] = spread
    tick["_quote_age_seconds"] = age

    return tick


# ============================================================
# DOWNLOAD CANDELE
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
            f"{symbol}: nessuna candela {interval}"
        )

    df = pd.DataFrame(rows)

    required = {
        "openTime",
        "open",
        "high",
        "low",
        "close",
        "isOpen",
    }

    missing = required.difference(df.columns)

    if missing:
        raise RuntimeError(
            f"{symbol}: schema incompleto: {sorted(missing)}"
        )

    df = df[
        df["isOpen"].astype(bool) == False
    ].copy()

    if df.empty:
        raise RuntimeError(
            f"{symbol}: nessuna candela completata"
        )

    df["timestamp"] = pd.to_datetime(
        df["openTime"],
        utc=True,
        errors="coerce",
    )

    for col in (
        "open",
        "high",
        "low",
        "close",
    ):
        df[col] = pd.to_numeric(
            df[col],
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
            f"{symbol}: storico insufficiente "
            f"{interval}: {len(df)} barre"
        )

    return df


# ============================================================
# INDICATORI TECNICI
# ============================================================

def indicators(df):

    df = df.copy()

    close = df["close"]
    high = df["high"]
    low = df["low"]

    # EMA
    df["ema20"] = close.ewm(
        span=20,
        adjust=False,
    ).mean()

    df["ema50"] = close.ewm(
        span=50,
        adjust=False,
    ).mean()

    df["ema200"] = close.ewm(
        span=200,
        adjust=False,
    ).mean()

    # RSI 14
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
    ).fillna(50)

    # ATR 14
    previous = close.shift(1)

    tr = pd.concat(
        [
            high - low,
            (high - previous).abs(),
            (low - previous).abs(),
        ],
        axis=1,
    ).max(axis=1)

    df["atr"] = tr.ewm(
        alpha=1 / 14,
        adjust=False,
    ).mean()

    # MACD 12 / 26 / 9
    macd = (
        close.ewm(
            span=12,
            adjust=False,
        ).mean()
        -
        close.ewm(
            span=26,
            adjust=False,
        ).mean()
    )

    df["macd"] = macd

    df["macd_signal"] = macd.ewm(
        span=9,
        adjust=False,
    ).mean()

    df["macd_hist"] = (
        df["macd"] - df["macd_signal"]
    )

    # Volume relativo
    df["volume_avg"] = df["volume"].rolling(
        20
    ).mean()

    df["volume_ratio"] = (
        df["volume"]
        /
        df["volume_avg"].replace(
            0,
            float("nan"),
        )
    )

    # Supporti e resistenze
    df["resistance"] = high.shift(
        1
    ).rolling(20).max()

    df["support"] = low.shift(
        1
    ).rolling(20).min()

    return df


# ============================================================
# CONTROLLO FRESCHEZZA CANDELE
# ============================================================

def latest_completed_bar(df, label, max_age):

    if df.empty:
        raise RuntimeError(
            f"Nessuna candela {label}"
        )

    bar = df.iloc[-1]

    stamp = bar["timestamp"].to_pydatetime()

    age = (
        datetime.now(timezone.utc) - stamp
    )

    if (
        age < timedelta(seconds=-30)
        or age > max_age
    ):
        raise RuntimeError(
            f"Candela {label} non aggiornata: {age}"
        )

    return bar


# ============================================================
# ANALISI MULTI-TIMEFRAME
# ============================================================

def no_signal(score, side, status):

    return {
        "score": int(score),
        "side": side,
        "signal": None,
        "status": status,
    }


def analyze(symbol):

    # Download storico
    m5 = indicators(
        get_bars(symbol, "5m", 288)
    )

    h1 = indicators(
        get_bars(symbol, "1h", 168)
    )

    d1 = indicators(
        get_bars(symbol, "1d", 250)
    )

    # Ultime candele chiuse
    b5 = latest_completed_bar(
        m5,
        "M5",
        timedelta(minutes=MAX_M5_AGE_MINUTES),
    )

    b1h = latest_completed_bar(
        h1,
        "H1",
        timedelta(minutes=MAX_H1_AGE_MINUTES),
    )

    b1d = latest_completed_bar(
        d1,
        "D1",
        timedelta(hours=MAX_D1_AGE_HOURS),
    )

    # TREND PRINCIPALE H1 + CONFERMA OPERATIVA M5
    # D1 resta un contesto: non blocca da solo un setup valido.

    long_trend = (
        b1h["close"] > b1h["ema20"] > b1h["ema50"]
        and
        b5["close"] > b5["ema20"] > b5["ema50"]
    )

    short_trend = (
        b1h["close"] < b1h["ema20"] < b1h["ema50"]
        and
        b5["close"] < b5["ema20"] < b5["ema50"]
    )

    if not long_trend and not short_trend:
        return no_signal(
            0,
            "NEUTRAL",
            "Trend H1/M5 non confermato",
        )

    side = (
        "LONG"
        if long_trend
        else "SHORT"
    )

    # D1: conferma aggiuntiva, non obbligatoria
    daily_aligned = (
        b1d["close"] > b1d["ema20"] > b1d["ema50"]
        if side == "LONG"
        else
        b1d["close"] < b1d["ema20"] < b1d["ema50"]
    )

    # Direzione candela M5
    bullish = b5["close"] > b5["open"]
    bearish = b5["close"] < b5["open"]

    candle_ok = (
        bullish
        if side == "LONG"
        else bearish
    )

    # MACD
    macd_ok = (
        (
            b5["macd"] > b5["macd_signal"]
            and b5["macd_hist"] > 0
        )
        if side == "LONG"
        else (
            b5["macd"] < b5["macd_signal"]
            and b5["macd_hist"] < 0
        )
    )

    # RSI: conferma aggiuntiva più flessibile
    rsi_ok = (
        48 <= b5["rsi"] <= 72
        if side == "LONG"
        else
        28 <= b5["rsi"] <= 52
    )

    # Volume relativo: conferma aggiuntiva
    volume_ok = (
        pd.notna(b5["volume_ratio"])
        and b5["volume_ratio"] >= 0.90
    )

    price = float(b5["close"])
    atr = float(b5["atr"])

    if (
        not pd.notna(atr)
        or not pd.notna(price)
        or atr <= 0
        or price <= 0
    ):
        return no_signal(
            0,
            side,
            "ATR o prezzo non valido",
        )

    # BREAKOUT / PULLBACK
    if side == "LONG":

        breakout = (
            pd.notna(b5["resistance"])
            and price > float(b5["resistance"])
        )

        pullback = (
            abs(price - float(b5["ema20"]))
            <= 0.35 * atr
            and bullish
            and price > b5["ema20"]
        )

    else:

        breakout = (
            pd.notna(b5["support"])
            and price < float(b5["support"])
        )

        pullback = (
            abs(price - float(b5["ema20"]))
            <= 0.35 * atr
            and bearish
            and price < b5["ema20"]
        )

    structure_ok = breakout or pullback

    # ========================================================
    # SCORE 0-100
    # ========================================================

    score = 30

    # Conferme principali
    score += 20 if macd_ok else 0
    score += 20 if structure_ok else 0
    score += 10 if candle_ok else 0

    # Conferme aggiuntive
    score += 10 if rsi_ok else 0
    score += 5 if volume_ok else 0
    score += 5 if daily_aligned else 0

    # MACD, struttura e candela restano obbligatori
    if not macd_ok or not structure_ok or not candle_ok:
        return no_signal(
            score,
            side,
            "Conferme obbligatorie assenti",
        )

    if score < MIN_SCORE:
        return no_signal(
            score,
            side,
            f"Sotto soglia {MIN_SCORE}",
        )

    # ========================================================
    # STOP LOSS E TAKE PROFIT
    # ========================================================

    risk = 1.5 * atr

    if side == "LONG":

        stop = price - risk

        targets = [
            price + risk * 1.5,
            price + risk * 2.5,
            price + risk * 3.5,
        ]

    else:

        stop = price + risk

        targets = [
            price - risk * 1.5,
            price - risk * 2.5,
            price - risk * 3.5,
        ]

    signal = {

        "symbol": symbol,
        "side": side,
        "score": int(score),

        "entry": price,
        "stop": stop,
        "targets": targets,

        "rsi": float(b5["rsi"]),
        "atr": atr,

        "volume": (
            float(b5["volume_ratio"])
            if pd.notna(b5["volume_ratio"])
            else 0.0
        ),

        "structure": (
            "Breakout 20 barre"
            if breakout
            else "Pullback EMA20"
        ),

        "daily_context": (
            "Allineato"
            if daily_aligned
            else "Non allineato"
        ),

        "time": b5["timestamp"].isoformat(),

    }

    return {
        "score": int(score),
        "side": side,
        "signal": signal,
        "status": "Setup valido",
    }


# ============================================================
# MEMORIA PERSISTENTE DEI SEGNALI
# ============================================================

def load_state():

    try:

        data = json.loads(
            STATE_FILE.read_text(
                encoding="utf-8"
            )
        )

        return (
            data
            if isinstance(data, dict)
            else {}
        )

    except FileNotFoundError:

        return {}

    except json.JSONDecodeError:

        log.warning(
            "Memoria segnali non leggibile"
        )

        return {}


def save_state(state):

    temp = STATE_FILE.with_suffix(".tmp")

    temp.write_text(
        json.dumps(
            state,
            indent=2,
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    temp.replace(STATE_FILE)


def is_new_setup(signal, state):

    old = state.get(
        signal["symbol"],
        {},
    )

    if not old.get("active", False):
        return True

    return (
        old.get("side") != signal["side"]
        or
        old.get("structure") != signal["structure"]
    )


def mark_active(signal, state):

    state[signal["symbol"]] = {

        "active": True,

        "side": signal["side"],

        "structure": signal["structure"],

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

            "last_structure": old.get("structure"),

            "invalidated_at": datetime.now(
                timezone.utc
            ).isoformat(),

        }

        return True

    return False


# ============================================================
# FORMATTAZIONE PREZZI
# ============================================================

def format_price(value):

    return f"{value:,.2f}"


# ============================================================
# GENERAZIONE MESSAGGIO TELEGRAM
# ============================================================

def build_message(signal, tick):

    icon = (
        "🟢"
        if signal["side"] == "LONG"
        else "🔴"
    )

    t1, t2, t3 = signal["targets"]

    return (

        f"<b>🔔 PREMIUM SETUP — "
        f"{signal['score']}/100</b>\n\n"

        f"{ASSETS[signal['symbol']]}\n"

        f"{icon} <b>{signal['side']}</b>\n"

        f"⏱ Timing M5 | Trend H1 + M5\n\n"

        f"📍 Entry tecnica: "
        f"<code>{format_price(signal['entry'])}</code>\n"

        f"🛑 Stop Loss: "
        f"<code>{format_price(signal['stop'])}</code>\n\n"

        f"🎯 TP1: "
        f"<code>{format_price(t1)}</code> (1.5R)\n"

        f"🎯 TP2: "
        f"<code>{format_price(t2)}</code> (2.5R)\n"

        f"🎯 TP3: "
        f"<code>{format_price(t3)}</code> (3.5R)\n\n"

        f"📊 RSI: {signal['rsi']:.1f}\n"

        f"📈 Tick volume relativo: "
        f"{signal['volume']:.2f}x\n"

        f"🧩 Struttura: "
        f"{signal['structure']}\n"

        f"📅 Contesto D1: "
        f"{signal['daily_context']}\n"

        f"📐 ATR: "
        f"{format_price(signal['atr'])}\n"

        f"💱 Prezzo medio feed: "
        f"{format_price(tick['_mid'])}\n"

        f"↔️ Spread feed: "
        f"{format_price(tick['_spread'])}\n"

        f"🕒 Candela: {signal['time']}\n"

        f"📡 Fonte: "
        f"{tick.get('source', 'Feed esterno')}\n\n"

        f"<i>Feed indicativo Biquote/MT5: "
        f"non è una quotazione ufficiale o garantita ActivTrades. "
        f"Verifica prezzi, spread e livelli sul tuo MT5. "
        f"Il tick volume non è volume reale centralizzato. "
        f"Score rule-based, non probabilità di profitto. "
        f"Nessun ordine automatico.</i>"

    )


# ============================================================
# ANALISI SINGOLO STRUMENTO
# ============================================================

def process_symbol(symbol, state):

    log.info(
        "Analisi strumento: %s",
        symbol,
    )

    tick = get_tick(symbol)

    result = analyze(symbol)

    signal = result.get("signal")

    if signal is None:

        if mark_inactive(symbol, state):
            save_state(state)

        log.info(
            "%s: nessun setup | Score %s | %s",
            symbol,
            result.get("score"),
            result.get("status"),
        )

        return False

    # Anti-duplicazione
    if not is_new_setup(signal, state):

        log.info(
            "%s: setup già attivo, nessun duplicato",
            symbol,
        )

        return False

    message = build_message(
        signal,
        tick,
    )

    # Prima invia, poi salva lo stato.
    send_telegram(message)

    mark_active(
        signal,
        state,
    )

    save_state(state)

    log.info(
        "%s: NUOVO SETUP INVIATO | %s | %s/100",
        symbol,
        signal["side"],
        signal["score"],
    )

    return True


# ============================================================
# CICLO DI SCANSIONE CONTINUA
# ============================================================

def main():

    get_secret("TELEGRAM_BOT_TOKEN")
    get_secret("TELEGRAM_CHAT_ID")

    state = load_state()

    # Crea subito state.json anche se non ci sono segnali.
    save_state(state)

    total_sent = 0
    total_errors = 0

    window_started = time.monotonic()

    next_scan = window_started

    log.info(
        "=================================================="
    )

    log.info(
        "PREMIUM TRADING SIGNALS AVVIATO"
    )

    log.info(
        "Scansione interna: ogni %s secondi",
        SCAN_INTERVAL_SECONDS,
    )

    log.info(
        "Durata sessione: %s secondi",
        RUN_WINDOW_SECONDS,
    )

    log.info(
        "Punteggio minimo: %s/100",
        MIN_SCORE,
    )

    log.info(
        "Strumenti: GOLD e US TECH 100"
    )

    log.info(
        "Modalità: SOLO SEGNALI, NESSUN ORDINE"
    )

    log.info(
        "=================================================="
    )

    while (
        time.monotonic() - window_started
        < RUN_WINDOW_SECONDS
    ):

        cycle_sent = 0
        cycle_errors = 0

        log.info(
            "NUOVO CICLO DI ANALISI"
        )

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
                    "%s: errore rete/provider: %s",
                    symbol,
                    exc,
                )

            except Exception as exc:

                cycle_errors += 1

                log.exception(
                    "%s: errore analisi: %s",
                    symbol,
                    exc,
                )

        total_sent += cycle_sent
        total_errors += cycle_errors

        log.info(
            "CICLO TERMINATO | "
            "Nuovi segnali: %s | Errori: %s",
            cycle_sent,
            cycle_errors,
        )

        next_scan = max(
            next_scan + SCAN_INTERVAL_SECONDS,
            time.monotonic(),
        )

        remaining_window = (
            RUN_WINDOW_SECONDS
            - (time.monotonic() - window_started)
        )

        sleep_for = min(
            next_scan - time.monotonic(),
            remaining_window,
        )

        if sleep_for > 0:

            log.info(
                "Prossimo controllo tra %.0f secondi",
                sleep_for,
            )

            time.sleep(sleep_for)

    log.info(
        "=================================================="
    )

    log.info(
        "SESSIONE TERMINATA"
    )

    log.info(
        "Totale segnali inviati: %s",
        total_sent,
    )

    log.info(
        "Totale errori: %s",
        total_errors,
    )

    log.info(
        "=================================================="
    )


# ============================================================
# AVVIO
# ============================================================

if __name__ == "__main__":

    main()

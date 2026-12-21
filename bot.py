"""PREMIUM TRADING SIGNALS — scanner CFD 24/5.
Solo analisi e notifiche Telegram: nessun ordine automatico.

Strategia mantenuta dal bot originale:
- Trend multi-timeframe D1/H1/M5 con EMA20/EMA50
- RSI14, MACD 12/26/9, ATR14
- Volume relativo (tick volume del feed CFD)
- Breakout 20 barre o pullback EMA20
- Score originale 0-100, soglia 85, MACD e struttura obbligatori
- Stop 1.5 ATR; target 1.5R, 2.5R, 3.5R

Feed: Biquote API (indicativo, non quotazione ufficiale ActivTrades).
Strumenti: XAUUSD e USTEC.
"""

import os
import json
import logging
from pathlib import Path
from datetime import datetime, timedelta, timezone

import requests
import pandas as pd

# ------------------------------ CONFIG ------------------------------
DATA_URL = "https://biquote.io/api"
TELEGRAM_URL = "https://api.telegram.org"
MIN_SCORE = 85
STATE_FILE = Path("state.json")
TIMEOUT = 20
MAX_TICK_AGE_SECONDS = 120
MAX_M5_AGE_MINUTES = 12
MAX_H1_AGE_MINUTES = 120
MAX_D1_AGE_HOURS = 72

ASSETS = {
    "XAUUSD": "🥇 GOLD / ORO",
    "USTEC": "🇺🇸 US TECH 100 / NASDAQ",
}

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
)
log = logging.getLogger("PremiumSignals")
SESSION = requests.Session()
SESSION.headers.update({
    "User-Agent": "PremiumTradingSignals/2.0",
    "Accept": "application/json",
})


# ------------------------------ CREDENTIALS ------------------------------
def get_secret(name):
    value = os.getenv(name, "").strip()
    if not value:
        raise RuntimeError(f"Credenziale mancante: {name}")
    return value


# ------------------------------ HTTP / API ------------------------------
def request_json(url, params=None):
    """Richiesta HTTP con timeout e gestione errori esplicita."""
    response = SESSION.get(url, params=params, timeout=TIMEOUT)
    if response.status_code == 404:
        raise RuntimeError(f"Dato non disponibile/non aggiornato: {url}")
    if response.status_code == 429:
        retry_after = response.headers.get("Retry-After", "60")
        raise RuntimeError(f"Limite API raggiunto; retry dopo {retry_after}s")
    response.raise_for_status()
    try:
        payload = response.json()
    except ValueError as exc:
        raise RuntimeError("Risposta JSON non valida dal provider") from exc
    if not isinstance(payload, dict):
        raise RuntimeError("Formato risposta API inatteso")
    return payload


def get_tick(symbol):
    """Legge il tick e scarta quote stale o incoerenti."""
    tick = request_json(
        f"{DATA_URL}/{symbol}",
        params={"allowStale": "false"},
    )
    required = ("bid", "ask", "mid", "spread", "timestamp")
    missing = [field for field in required if field not in tick]
    if missing:
        raise RuntimeError(f"{symbol}: campi tick mancanti: {missing}")

    stamp = pd.to_datetime(tick["timestamp"], utc=True, errors="coerce")
    if pd.isna(stamp):
        raise RuntimeError(f"{symbol}: timestamp tick non valido")
    age = (datetime.now(timezone.utc) - stamp.to_pydatetime()).total_seconds()
    if age < -30 or age > MAX_TICK_AGE_SECONDS:
        raise RuntimeError(f"{symbol}: tick non fresco ({age:.0f}s)")

    bid, ask, mid, spread = map(float, (
        tick["bid"], tick["ask"], tick["mid"], tick["spread"]
    ))
    if bid <= 0 or ask <= 0 or mid <= 0 or ask < bid or spread < 0:
        raise RuntimeError(f"{symbol}: valori bid/ask non validi")

    tick["_mid"] = mid
    tick["_spread"] = spread
    tick["_quote_age_seconds"] = age
    return tick


def get_bars(symbol, interval, limit):
    """Scarica OHLC, esclude la candela aperta e controlla lo storico."""
    payload = request_json(
        f"{DATA_URL}/{symbol}/ohlc",
        params={"interval": interval, "limit": limit},
    )
    rows = payload.get("bars", [])
    if not isinstance(rows, list) or not rows:
        raise RuntimeError(f"{symbol}: nessuna candela {interval}")

    df = pd.DataFrame(rows)
    required = {"openTime", "open", "high", "low", "close", "isOpen"}
    missing = required.difference(df.columns)
    if missing:
        raise RuntimeError(f"{symbol}: schema OHLC incompleto: {sorted(missing)}")

    df = df[df["isOpen"].astype(bool) == False].copy()
    if df.empty:
        raise RuntimeError(f"{symbol}: nessuna candela completata {interval}")

    df["timestamp"] = pd.to_datetime(df["openTime"], utc=True, errors="coerce")
    for col in ("open", "high", "low", "close"):
        df[col] = pd.to_numeric(df[col], errors="coerce")

    # Il CFD spot non ha volume centralizzato: si usa tickVolume come proxy.
    if "tickVolume" in df.columns:
        df["volume"] = pd.to_numeric(df["tickVolume"], errors="coerce")
    elif "volume" in df.columns:
        df["volume"] = pd.to_numeric(df["volume"], errors="coerce")
    else:
        df["volume"] = 0.0

    df = (
        df.dropna(subset=["timestamp", "open", "high", "low", "close"])
        .sort_values("timestamp")
        .drop_duplicates(subset=["timestamp"], keep="last")
        .reset_index(drop=True)
    )
    if len(df) < 60:
        raise RuntimeError(f"{symbol}: storico insufficiente {interval}: {len(df)} barre")
    return df


# ------------------------------ INDICATORS ------------------------------
def indicators(df):
    """Formule degli indicatori originali, senza cambiare pesi o soglie."""
    df = df.copy()
    close, high, low = df["close"], df["high"], df["low"]

    df["ema20"] = close.ewm(span=20, adjust=False).mean()
    df["ema50"] = close.ewm(span=50, adjust=False).mean()
    df["ema200"] = close.ewm(span=200, adjust=False).mean()

    delta = close.diff()
    gain = delta.clip(lower=0).ewm(alpha=1 / 14, adjust=False).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1 / 14, adjust=False).mean()
    rs = gain / loss.replace(0, float("nan"))
    df["rsi"] = (100 - 100 / (1 + rs)).fillna(50)

    previous = close.shift(1)
    tr = pd.concat([
        high - low,
        (high - previous).abs(),
        (low - previous).abs(),
    ], axis=1).max(axis=1)
    df["atr"] = tr.ewm(alpha=1 / 14, adjust=False).mean()

    macd = (
        close.ewm(span=12, adjust=False).mean()
        - close.ewm(span=26, adjust=False).mean()
    )
    df["macd"] = macd
    df["macd_signal"] = macd.ewm(span=9, adjust=False).mean()
    df["macd_hist"] = df["macd"] - df["macd_signal"]

    df["volume_avg"] = df["volume"].rolling(20).mean()
    df["volume_ratio"] = df["volume"] / df["volume_avg"].replace(0, float("nan"))
    df["resistance"] = high.shift(1).rolling(20).max()
    df["support"] = low.shift(1).rolling(20).min()
    return df


def latest_completed_bar(df, label, max_age):
    """Restituisce l'ultima barra chiusa e ne verifica la freschezza."""
    if df.empty:
        raise RuntimeError(f"Nessuna barra completata {label}")
    bar = df.iloc[-1]
    stamp = bar["timestamp"].to_pydatetime()
    age = datetime.now(timezone.utc) - stamp
    if age < timedelta(seconds=-30) or age > max_age:
        raise RuntimeError(f"Barra {label} non aggiornata: {age}")
    return bar


# ------------------------------ ANALYSIS ------------------------------
def no_signal(score, side, status):
    return {"score": int(score), "side": side, "signal": None, "status": status}


def analyze(symbol):
    """Mantiene il metodo originale D1/H1/M5 e lo score originale."""
    m5 = indicators(get_bars(symbol, "5m", 288))
    h1 = indicators(get_bars(symbol, "1h", 168))
    d1 = indicators(get_bars(symbol, "1d", 250))

    b5 = latest_completed_bar(m5, "M5", timedelta(minutes=MAX_M5_AGE_MINUTES))
    b1h = latest_completed_bar(h1, "H1", timedelta(minutes=MAX_H1_AGE_MINUTES))
    b1d = latest_completed_bar(d1, "D1", timedelta(hours=MAX_D1_AGE_HOURS))

    long_trend = (
        b1d["close"] > b1d["ema20"] > b1d["ema50"]
        and b1h["close"] > b1h["ema20"] > b1h["ema50"]
        and b5["close"] > b5["ema20"] > b5["ema50"]
    )
    short_trend = (
        b1d["close"] < b1d["ema20"] < b1d["ema50"]
        and b1h["close"] < b1h["ema20"] < b1h["ema50"]
        and b5["close"] < b5["ema20"] < b5["ema50"]
    )
    if not long_trend and not short_trend:
        return no_signal(0, "NEUTRAL", "Trend non allineato")

    side = "LONG" if long_trend else "SHORT"
    bullish = b5["close"] > b5["open"]
    bearish = b5["close"] < b5["open"]
    candle_ok = bullish if side == "LONG" else bearish

    macd_ok = (
        (b5["macd"] > b5["macd_signal"] and b5["macd_hist"] > 0)
        if side == "LONG"
        else (b5["macd"] < b5["macd_signal"] and b5["macd_hist"] < 0)
    )
    rsi_ok = (52 <= b5["rsi"] <= 68) if side == "LONG" else (32 <= b5["rsi"] <= 48)
    volume_ok = pd.notna(b5["volume_ratio"]) and b5["volume_ratio"] >= 1.05

    price = float(b5["close"])
    atr = float(b5["atr"])
    if not pd.notna(atr) or not pd.notna(price) or atr <= 0 or price <= 0:
        return no_signal(0, side, "ATR o prezzo non valido")

    if side == "LONG":
        breakout = pd.notna(b5["resistance"]) and price > float(b5["resistance"])
        pullback = (
            abs(price - float(b5["ema20"])) <= 0.35 * atr
            and bullish and price > b5["ema20"]
        )
    else:
        breakout = pd.notna(b5["support"]) and price < float(b5["support"])
        pullback = (
            abs(price - float(b5["ema20"])) <= 0.35 * atr
            and bearish and price < b5["ema20"]
        )

    structure_ok = breakout or pullback

    # SCORE IDENTICO ALL'ORIGINALE: 30 + 20 + 20 + 10 + 10 + 10.
    score = 30
    score += 20 if macd_ok else 0
    score += 20 if structure_ok else 0
    score += 10 if volume_ok else 0
    score += 10 if rsi_ok else 0
    score += 10 if candle_ok else 0

    if not macd_ok or not structure_ok:
        return no_signal(score, side, "Conferme obbligatorie assenti")
    if score < MIN_SCORE:
        return no_signal(score, side, "Sotto soglia 85")

    # LIVELLI IDENTICI ALL'ORIGINALE.
    risk = 1.5 * atr
    if side == "LONG":
        stop = price - risk
        targets = [price + risk * 1.5, price + risk * 2.5, price + risk * 3.5]
    else:
        stop = price + risk
        targets = [price - risk * 1.5, price - risk * 2.5, price - risk * 3.5]

    signal = {
        "symbol": symbol,
        "side": side,
        "score": int(score),
        "entry": price,
        "stop": stop,
        "targets": targets,
        "rsi": float(b5["rsi"]),
        "atr": atr,
        "volume": float(b5["volume_ratio"]) if pd.notna(b5["volume_ratio"]) else 0.0,
        "structure": "Breakout 20 barre" if breakout else "Pullback EMA20",
        "time": b5["timestamp"].isoformat(),
    }
    return {"score": int(score), "side": side, "signal": signal, "status": "Setup valido"}


# ------------------------------ STATE / DUPLICATES ------------------------------
def load_state():
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except FileNotFoundError:
        return {}
    except json.JSONDecodeError:
        log.warning("state.json non leggibile: inizializzo memoria vuota")
        return {}


def save_state(state):
    """Salvataggio atomico della memoria dei segnali."""
    temp = STATE_FILE.with_suffix(".tmp")
    temp.write_text(json.dumps(state, indent=2, ensure_ascii=False), encoding="utf-8")
    temp.replace(STATE_FILE)


def is_new_setup(signal, state):
    """Notifica solo la comparsa di un setup nuovo, non ogni polling.

    Il setup viene riarmato quando non è più valido; una nuova direzione
    o una diversa struttura costituiscono un nuovo setup.
    """
    old = state.get(signal["symbol"], {})
    if not old.get("active", False):
        return True
    return (
        old.get("side") != signal["side"]
        or old.get("structure") != signal["structure"]
    )


def mark_active(signal, state):
    state[signal["symbol"]] = {
        "active": True,
        "side": signal["side"],
        "structure": signal["structure"],
        "bar_time": signal["time"],
        "sent_at": datetime.now(timezone.utc).isoformat(),
    }


def mark_inactive(symbol, state):
    old = state.get(symbol, {})
    if old.get("active", False):
        state[symbol] = {
            "active": False,
            "last_side": old.get("side"),
            "last_structure": old.get("structure"),
            "invalidated_at": datetime.now(timezone.utc).isoformat(),
        }
        return True
    return False


# ------------------------------ TELEGRAM MESSAGE ------------------------------
def format_price(value):
    return f"{value:,.2f}"


def build_message(signal, tick):
    icon = "🟢" if signal["side"] == "LONG" else "🔴"
    t1, t2, t3 = signal["targets"]
    return (
        f"<b>🔔 PREMIUM SETUP — {signal['score']}/100</b>\n\n"
        f"{ASSETS[signal['symbol']]}\n"
        f"{icon} <b>{signal['side']}</b>\n"
        f"⏱ Timing M5 | Trend H1 + D1\n\n"
        f"📍 Entry tecnica: <code>{format_price(signal['entry'])}</code>\n"
        f"🛑 Stop Loss: <code>{format_price(signal['stop'])}</code>\n\n"
        f"🎯 TP1: <code>{format_price(t1)}</code> (1.5R)\n"
        f"🎯 TP2: <code>{format_price(t2)}</code> (2.5R)\n"
        f"🎯 TP3: <code>{format_price(t3)}</code> (3.5R)\n\n"
        f"📊 RSI: {signal['rsi']:.1f}\n"
        f"📈 Tick volume relativo: {signal['volume']:.2f}x\n"
        f"🧩 Struttura: {signal['structure']}\n"
        f"📐 ATR: {format_price(signal['atr'])}\n"
        f"💱 Prezzo medio feed: {format_price(tick['_mid'])}\n"
        f"↔️ Spread feed: {format_price(tick['_spread'])}\n"
        f"🕒 Candela: {signal['time']}\n"
        f"📡 Fonte: {tick.get('source', 'Feed esterno')}\n\n"
        f"<i>Feed indicativo Biquote/MT5: non è una quotazione ufficiale "
        f"o garantita ActivTrades. Verifica prezzi, spread e livelli sul tuo MT5. "
        f"Il tick volume non è volume reale centralizzato. Score rule-based, "
        f"non probabilità di profitto. Nessun ordine automatico.</i>"
    )


# ------------------------------ PER-SYMBOL WORKFLOW ------------------------------
def process_symbol(symbol, state):
    """Un errore su un asset non blocca l'analisi dell'altro."""
    log.info("Avvio analisi %s", symbol)
    tick = get_tick(symbol)
    result = analyze(symbol)
    signal = result.get("signal")

    if signal is None:
        if mark_inactive(symbol, state):
            save_state(state)
        log.info("%s: nessun setup — %s/100 — %s", symbol, result.get("score"), result.get("status"))
        return False

    if not is_new_setup(signal, state):
        log.info("%s: setup già attivo, nessun duplicato", symbol)
        return False

    # Se Telegram fallisce, lo stato non viene marcato come inviato.
    send_telegram(build_message(signal, tick))
    mark_active(signal, state)
    save_state(state)
    log.info("%s: nuovo setup inviato: %s (%s/100)", symbol, signal["side"], signal["score"])
    return True


# ------------------------------ MAIN ------------------------------
def main():
    get_secret("TELEGRAM_BOT_TOKEN")
    get_secret("TELEGRAM_CHAT_ID")
    state = load_state()
    sent = 0
    errors = 0

    log.info("Scanner avviato: 24/5 best effort, solo nuovi setup, nessun ordine")

    for symbol in ASSETS:
        try:
            if process_symbol(symbol, state):
                sent += 1
        except requests.RequestException as exc:
            errors += 1
            log.error("%s: errore rete/provider: %s", symbol, exc)
        except Exception as exc:
            errors += 1
            log.exception("%s: analisi non completata: %s", symbol, exc)

    log.info("Scansione terminata — nuovi setup: %s — errori: %s", sent, errors)
    # Intenzionalmente nessun riepilogo: Telegram riceve solo setup nuovi e validi.


if __name__ == "__main__":
    main()

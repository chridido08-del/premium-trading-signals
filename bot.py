
"""
PREMIUM TRADING SIGNALS
Analisi tecnica automatizzata e notifiche Telegram.

Asset:
- QQQ: proxy US Tech 100 / Nasdaq
- GLD: proxy Gold

Esecuzione:
- Manuale su ActivTrades
- Nessun ordine automatico
- Solo analisi e notifiche Telegram
"""

import os
import json
import logging
from pathlib import Path
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import requests
import pandas as pd


# ============================================================
# CONFIGURAZIONE
# ============================================================

ALPACA_URL = "https://data.alpaca.markets/v2/stocks"
TELEGRAM_URL = "https://api.telegram.org"

ET = ZoneInfo("America/New_York")

MIN_SCORE = 85
COOLDOWN_MINUTES = 60
STATE_FILE = Path("state.json")
TIMEOUT = 20

ASSETS = {
    "QQQ": "🇺🇸 US TECH 100 / NASDAQ",
    "GLD": "🥇 GOLD / ORO"
}

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)

log = logging.getLogger("PremiumSignals")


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


def alpaca_headers():

    return {
        "APCA-API-KEY-ID": get_secret("ALPACA_API_KEY"),
        "APCA-API-SECRET-KEY": get_secret("ALPACA_SECRET_KEY")
    }


# ============================================================
# TELEGRAM
# ============================================================

def send_telegram(message):

    token = get_secret("TELEGRAM_BOT_TOKEN")
    chat_id = get_secret("TELEGRAM_CHAT_ID")

    response = requests.post(
        f"{TELEGRAM_URL}/bot{token}/sendMessage",
        json={
            "chat_id": chat_id,
            "text": message,
            "parse_mode": "HTML",
            "disable_notification": True,
            "disable_web_page_preview": True
        },
        timeout=TIMEOUT
    )

    response.raise_for_status()

    if not response.json().get("ok"):
        raise RuntimeError("Errore invio Telegram")


# ============================================================
# ORARI DI MERCATO
# ============================================================

def market_is_open():

    now = datetime.now(timezone.utc).astimezone(ET)

    if now.weekday() >= 5:
        return False

    minutes = now.hour * 60 + now.minute

    return 575 <= minutes <= 955


# ============================================================
# DATI ALPACA
# ============================================================

def get_bars(symbol, timeframe, limit):

    response = requests.get(
        f"{ALPACA_URL}/{symbol}/bars",
        headers=alpaca_headers(),
        params={
            "timeframe": timeframe,
            "limit": limit,
            "feed": "iex",
            "adjustment": "raw",
            "sort": "asc"
        },
        timeout=TIMEOUT
    )

    response.raise_for_status()

    rows = response.json().get("bars", [])

    if len(rows) < 60:
        raise RuntimeError(
            f"Dati insufficienti per {symbol}: {timeframe}"
        )

    df = pd.DataFrame(rows)

    df["timestamp"] = pd.to_datetime(
        df["t"],
        utc=True
    )

    df = df.rename(columns={
        "o": "open",
        "h": "high",
        "l": "low",
        "c": "close",
        "v": "volume"
    })

    for col in [
        "open",
        "high",
        "low",
        "close",
        "volume"
    ]:
        df[col] = pd.to_numeric(
            df[col],
            errors="coerce"
        )

    return (
        df.dropna(
            subset=["open", "high", "low", "close"]
        )
        .sort_values("timestamp")
        .reset_index(drop=True)
    )


# ============================================================
# INDICATORI TECNICI
# ============================================================

def indicators(df):

    df = df.copy()

    close = df["close"]
    high = df["high"]
    low = df["low"]

    # Medie mobili esponenziali

    df["ema20"] = close.ewm(
        span=20,
        adjust=False
    ).mean()

    df["ema50"] = close.ewm(
        span=50,
        adjust=False
    ).mean()

    df["ema200"] = close.ewm(
        span=200,
        adjust=False
    ).mean()

    # RSI 14

    delta = close.diff()

    gain = delta.clip(
        lower=0
    ).ewm(
        alpha=1 / 14,
        adjust=False
    ).mean()

    loss = (-delta.clip(
        upper=0
    )).ewm(
        alpha=1 / 14,
        adjust=False
    ).mean()

    rs = gain / loss.replace(
        0,
        float("nan")
    )

    df["rsi"] = (
        100 - 100 / (1 + rs)
    ).fillna(50)

    # ATR 14

    previous = close.shift(1)

    tr = pd.concat([
        high - low,
        (high - previous).abs(),
        (low - previous).abs()
    ], axis=1).max(axis=1)

    df["atr"] = tr.ewm(
        alpha=1 / 14,
        adjust=False
    ).mean()

    # MACD

    macd = (
        close.ewm(
            span=12,
            adjust=False
        ).mean()
        -
        close.ewm(
            span=26,
            adjust=False
        ).mean()
    )

    df["macd"] = macd

    df["macd_signal"] = macd.ewm(
        span=9,
        adjust=False
    ).mean()

    df["macd_hist"] = (
        df["macd"] - df["macd_signal"]
    )

    # Volume

    df["volume_avg"] = df["volume"].rolling(
        20
    ).mean()

    df["volume_ratio"] = (
        df["volume"] /
        df["volume_avg"].replace(
            0,
            float("nan")
        )
    )

    # Supporto e resistenza

    df["resistance"] = (
        high.shift(1).rolling(20).max()
    )

    df["support"] = (
        low.shift(1).rolling(20).min()
    )

    return df


# ============================================================
# ULTIMA CANDELA COMPLETATA
# ============================================================

def completed_bar(df, minutes):

    now = datetime.now(timezone.utc).replace(
        second=0,
        microsecond=0
    )

    cutoff = now - timedelta(
        minutes=now.minute % minutes
    )

    valid = df[
        df["timestamp"] < pd.Timestamp(cutoff)
    ]

    if valid.empty:
        raise RuntimeError(
            "Candela completata non disponibile"
        )

    return valid.iloc[-1]


# ============================================================
# RISULTATO SENZA SEGNALE
# ============================================================

def no_signal(score, side, status):

    return {
        "score": int(score),
        "side": side,
        "signal": None,
        "status": status
    }


# ============================================================
# ANALISI MULTI-TIMEFRAME
# ============================================================

def analyze(symbol):

    data_5m = indicators(
        get_bars(symbol, "5Min", 400)
    )

    data_1h = indicators(
        get_bars(symbol, "1Hour", 250)
    )

    data_1d = indicators(
        get_bars(symbol, "1Day", 250)
    )

    b5 = completed_bar(data_5m, 5)
    b1h = completed_bar(data_1h, 60)

    # Ultima candela giornaliera completata

    b1d = data_1d.iloc[-2]

    age = (
        datetime.now(timezone.utc)
        - b5["timestamp"].to_pydatetime()
    )

    if age > timedelta(minutes=25):
        raise RuntimeError(
            "Dati di mercato troppo vecchi"
        )

    # TREND LONG

    long_trend = (
        b1d["close"] > b1d["ema20"] > b1d["ema50"]
        and
        b1h["close"] > b1h["ema20"] > b1h["ema50"]
        and
        b5["close"] > b5["ema20"] > b5["ema50"]
    )

    # TREND SHORT

    short_trend = (
        b1d["close"] < b1d["ema20"] < b1d["ema50"]
        and
        b1h["close"] < b1h["ema20"] < b1h["ema50"]
        and
        b5["close"] < b5["ema20"] < b5["ema50"]
    )

    if not long_trend and not short_trend:

        return no_signal(
            0,
            "NEUTRAL",
            "Trend non allineato"
        )

    side = (
        "LONG" if long_trend else "SHORT"
    )

    bullish = b5["close"] > b5["open"]
    bearish = b5["close"] < b5["open"]

    candle_ok = (
        bullish if side == "LONG" else bearish
    )

    # CONFERMA MACD

    macd_ok = (
        (
            b5["macd"] > b5["macd_signal"]
            and b5["macd_hist"] > 0
        )
        if side == "LONG"
        else
        (
            b5["macd"] < b5["macd_signal"]
            and b5["macd_hist"] < 0
        )
    )

    # RSI

    rsi_ok = (
        52 <= b5["rsi"] <= 68
        if side == "LONG"
        else
        32 <= b5["rsi"] <= 48
    )

    # VOLUME

    volume_ok = (
        pd.notna(b5["volume_ratio"])
        and b5["volume_ratio"] >= 1.05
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
            "ATR o prezzo non valido"
        )

    # STRUTTURA: BREAKOUT O PULLBACK

    if side == "LONG":

        breakout = (
            price > float(b5["resistance"])
        )

        pullback = (
            abs(
                price - float(b5["ema20"])
            ) <= 0.35 * atr
            and bullish
            and price > b5["ema20"]
        )

    else:

        breakout = (
            price < float(b5["support"])
        )

        pullback = (
            abs(
                price - float(b5["ema20"])
            ) <= 0.35 * atr
            and bearish
            and price < b5["ema20"]
        )

    structure_ok = breakout or pullback

    # ========================================================
    # SCORE 0-100
    # ========================================================

    score = 30

    score += 20 if macd_ok else 0
    score += 20 if structure_ok else 0
    score += 10 if volume_ok else 0
    score += 10 if rsi_ok else 0
    score += 10 if candle_ok else 0

    # CONFERME OBBLIGATORIE

    if not macd_ok or not structure_ok:

        return no_signal(
            score,
            side,
            "Conferme obbligatorie assenti"
        )

    # SOGLIA MINIMA

    if score < MIN_SCORE:

        return no_signal(
            score,
            side,
            "Sotto soglia 85"
        )

    # ========================================================
    # ENTRY / STOP / TARGET
    # ========================================================

    risk = 1.5 * atr

    if side == "LONG":

        stop = price - risk

        targets = [
            price + risk * 1.5,
            price + risk * 2.5,
            price + risk * 3.5
        ]

    else:

        stop = price + risk

        targets = [
            price - risk * 1.5,
            price - risk * 2.5,
            price - risk * 3.5
        ]

    # DATI DEL SEGNALE VALIDO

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
        "time": b5["timestamp"].isoformat()
    }

    return {
        "score": int(score),
        "side": side,
        "signal": signal,
        "status": "Setup valido"
    }


# ============================================================
# MEMORIA SEGNALI
# ============================================================

def load_state():

    try:

        return json.loads(
            STATE_FILE.read_text(
                encoding="utf-8"
            )
        )

    except (
        FileNotFoundError,
        json.JSONDecodeError
    ):

        return {}


def save_state(state):

    STATE_FILE.write_text(
        json.dumps(
            state,
            indent=2
        ),
        encoding="utf-8"
    )


def is_duplicate(signal, state):

    previous = state.get(
        signal["symbol"],
        {}
    )

    if previous.get("side") != signal["side"]:
        return False

    try:

        last = datetime.fromisoformat(
            previous["sent_at"]
        )

        return (
            datetime.now(timezone.utc) - last
            <
            timedelta(minutes=COOLDOWN_MINUTES)
        )

    except (
        KeyError,
        ValueError,
        TypeError
    ):

        return False


# ============================================================
# MESSAGGIO SEGNALE TELEGRAM
# ============================================================

def format_price(value):

    return f"{value:,.2f}"


def build_message(s):

    icon = (
        "🟢" if s["side"] == "LONG"
        else "🔴"
    )

    t1, t2, t3 = s["targets"]

    return (
        f"<b>🔔 PREMIUM SETUP — {s['score']}/100</b>\n\n"
        f"{ASSETS[s['symbol']]}\n"
        f"{icon} <b>{s['side']}</b>\n"
        f"⏱ Operativo 5m | Conferme 1H + 1D\n\n"
        f"📍 Entry: <code>{format_price(s['entry'])}</code>\n"
        f"🛑 Stop Loss: <code>{format_price(s['stop'])}</code>\n\n"
        f"🎯 TP1: <code>{format_price(t1)}</code> (1.5R)\n"
        f"🎯 TP2: <code>{format_price(t2)}</code> (2.5R)\n"
        f"🎯 TP3: <code>{format_price(t3)}</code> (3.5R)\n\n"
        f"📊 RSI: {s['rsi']:.1f}\n"
        f"📈 Volume: {s['volume']:.2f}x media\n"
        f"🧩 Struttura: {s['structure']}\n"
        f"📐 ATR: {format_price(s['atr'])}\n"
        f"🕒 Candela: {s['time']}\n\n"
        f"<i>Score tecnico rule-based, non probabilità "
        f"di profitto. QQQ e GLD sono ETF proxy e non "
        f"replicano esattamente i CFD ActivTrades. "
        f"Verifica quotazione, spread e livelli sul broker. "
        f"Nessun ordine automatico.</i>"
    )


# ============================================================
# RIEPILOGO TELEGRAM
# ============================================================

def build_summary(results, market_open):

    now = datetime.now(
        timezone.utc
    ).astimezone(ET)

    lines = [
        "<b>📊 PREMIUM TRADING — RIEPILOGO</b>",
        f"🕒 {now.strftime('%d/%m/%Y %H:%M')} New York",
        ""
    ]

    if not market_open:

        lines.append(
            "🌙 Mercato USA chiuso: punteggi non aggiornati."
        )

    else:

        for symbol, label in ASSETS.items():

            result = results.get(symbol)

            if result is None:

                lines.append(
                    f"<b>{label}</b>: N/D — analisi non disponibile"
                )

                lines.append("")
                continue

            score = result.get("score")
            side = result.get("side", "N/D")
            status = result.get("status", "N/D")

            score_text = (
                "N/D"
                if score is None
                else f"{score}/100"
            )

            direction = {
                "LONG": "🟢 LONG",
                "SHORT": "🔴 SHORT",
                "NEUTRAL": "⚪ NEUTRO"
            }.get(side, side)

            lines.append(
                f"<b>{label}</b>"
            )

            lines.append(
                f"Score: <b>{score_text}</b> | {direction}"
            )

            lines.append(
                f"Stato: {status}"
            )

            lines.append("")

    lines.append(
        "<i>Score tecnico rule-based, non probabilità "
        "di profitto. QQQ e GLD sono ETF proxy e non "
        "replicano esattamente i CFD ActivTrades. "
        "Verifica sempre prezzi e spread sul broker. "
        "Nessun ordine automatico.</i>"
    )

    return "\n".join(lines)


# ============================================================
# ESECUZIONE PRINCIPALE
# ============================================================

def main():

    # Controllo credenziali

    for key in [
        "ALPACA_API_KEY",
        "ALPACA_SECRET_KEY",
        "TELEGRAM_BOT_TOKEN",
        "TELEGRAM_CHAT_ID"
    ]:

        get_secret(key)

    market_open = market_is_open()

    results = {}
    state = load_state()

    # ANALISI SOLO A MERCATO APERTO

    if market_open:

        for symbol in ASSETS:

            try:

                analysis = analyze(symbol)

                results[symbol] = analysis

                signal = analysis.get("signal")

                # Nessun setup valido

                if signal is None:

                    log.info(
                        "%s: score %s/100 — %s",
                        symbol,
                        analysis.get("score", "N/D"),
                        analysis.get("status", "Nessun setup")
                    )

                    continue

                # Controllo duplicati

                if is_duplicate(signal, state):

                    results[symbol]["status"] = (
                        "Segnale già notificato (cooldown)"
                    )

                    log.info(
                        "%s: segnale già notificato.",
                        symbol
                    )

                    continue

                # Invio segnale

                send_telegram(
                    build_message(signal)
                )

                # Aggiornamento memoria

                state[symbol] = {
                    "side": signal["side"],
                    "sent_at": datetime.now(
                        timezone.utc
                    ).isoformat(),
                    "bar_time": signal["time"]
                }

                save_state(state)

                log.info(
                    "%s: segnale inviato, score %s",
                    symbol,
                    signal["score"]
                )

            except Exception:

                log.exception(
                    "Errore durante l'analisi di %s",
                    symbol
                )

                results[symbol] = {
                    "score": None,
                    "side": "N/D",
                    "signal": None,
                    "status": "Errore dati/analisi"
                }

    else:

        log.info(
            "Mercato USA chiuso: nessuna analisi."
        )

    # INVIO RIEPILOGO A OGNI ESECUZIONE

    try:

        summary = build_summary(
            results,
            market_open
        )

        send_telegram(summary)

        log.info(
            "Riepilogo Telegram inviato."
        )

    except Exception:

        log.exception(
            "Errore durante l'invio del riepilogo Telegram"
        )


# ============================================================
# AVVIO
# ============================================================

if __name__ == "__main__":

    main()

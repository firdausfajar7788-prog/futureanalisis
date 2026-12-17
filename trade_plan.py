"""
trade_plan.py — Spot-only signal engine.
Consumes CLOSED OHLCV candles from volume.py (Binance source).
No order execution, no futures, no short signals.
"""
from __future__ import annotations

import html
import math
from datetime import datetime, timezone

import numpy as np
import pandas as pd


def _normalize(df: pd.DataFrame) -> pd.DataFrame:
    if df is None or df.empty:
        return pd.DataFrame()
    d = df.copy()
    if "VolUSD" in d.columns and "Volume" not in d.columns:
        d["Volume"] = pd.to_numeric(d["VolUSD"], errors="coerce")
    elif "Volume" not in d.columns and "VolUSD" not in d.columns:
        d["Volume"] = 0.0
    for c in ("Open", "High", "Low", "Close", "Volume"):
        if c not in d.columns:
            return pd.DataFrame()
        d[c] = pd.to_numeric(d[c], errors="coerce")
    if "Time" in d.columns:
        d["Time"] = pd.to_datetime(d["Time"], errors="coerce")
    else:
        d["Time"] = pd.date_range(end=pd.Timestamp.utcnow(), periods=len(d), freq="1h")
    return (d.dropna(subset=["Open", "High", "Low", "Close"])
             .sort_values("Time").drop_duplicates("Time").reset_index(drop=True))


def _ema(s: pd.Series, period: int) -> pd.Series:
    return s.ewm(span=period, adjust=False).mean()


def _rsi(close: pd.Series, period: int = 14) -> pd.Series:
    delta = close.diff()
    gain = delta.clip(lower=0).ewm(alpha=1/period, adjust=False, min_periods=period).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1/period, adjust=False, min_periods=period).mean()
    rs = gain / loss.replace(0, np.nan)
    out = 100 - (100 / (1 + rs))
    return out.where(loss != 0, 100.0)


def _atr(d: pd.DataFrame, period: int = 14) -> pd.Series:
    prev = d["Close"].shift()
    tr = pd.concat([(d["High"] - d["Low"]),
                    (d["High"] - prev).abs(),
                    (d["Low"] - prev).abs()], axis=1).max(axis=1)
    return tr.ewm(alpha=1/period, adjust=False, min_periods=period).mean()


def _macd_hist(close: pd.Series) -> pd.Series:
    line = _ema(close, 12) - _ema(close, 26)
    signal = line.ewm(span=9, adjust=False).mean()
    return line - signal


def _volume_ratio(d: pd.DataFrame, lookback: int = 20) -> float:
    # Baseline excludes the candle being evaluated.
    base = d["Volume"].iloc[-lookback-1:-1].median()
    current = float(d["Volume"].iloc[-1])
    if pd.isna(base) or base <= 0:
        return 0.0
    return current / float(base)


def _resample_4h(d: pd.DataFrame) -> pd.DataFrame:
    x = d.set_index("Time").resample("4h", label="left", closed="left").agg(
        {"Open":"first", "High":"max", "Low":"min", "Close":"last", "Volume":"sum"}
    ).dropna().reset_index()
    return x


def generate_trade_plan(
    candles: pd.DataFrame,
    symbol: str,
    timeframe: str = "1h",
    htf_candles: pd.DataFrame | None = None,
    account_balance: float = 1000.0,
    risk_pct: float = 1.0,
    min_confidence: int = 3,
    min_rr: float = 1.5,
    max_sl_pct: float = 8.0,
    resistance_levels: list | None = None,
    fee_pct: float = 0.1,
) -> dict | None:
    """
    Return a BUY plan or None. Only closed candles should be passed in.
    The strategy is intentionally long-only for spot trading.
    """
    d = _normalize(candles)
    if len(d) < 80:
        return None

    close = d["Close"]
    ema20, ema50, ema200 = _ema(close, 20), _ema(close, 50), _ema(close, 200)
    rsi = _rsi(close)
    atr_s = _atr(d)
    hist = _macd_hist(close)
    vr = _volume_ratio(d)
    i = len(d) - 1
    price = float(close.iloc[i])
    atr = float(atr_s.iloc[i]) if pd.notna(atr_s.iloc[i]) and atr_s.iloc[i] > 0 else price * 0.02
    rsi_now = float(rsi.iloc[i]) if pd.notna(rsi.iloc[i]) else 50.0
    trend_up = bool(ema20.iloc[i] > ema50.iloc[i] and price > ema50.iloc[i])

    # Tanpa data 4H yang cukup, sinyal tidak diberikan
    htf_up = False
    if htf_candles is not None and not htf_candles.empty:
        h = _normalize(htf_candles)
        if len(h) >= 55:
            htf_up = bool(_ema(h["Close"], 20).iloc[-1] > _ema(h["Close"], 50).iloc[-1])

    prior_high = float(d["High"].iloc[-21:-1].max())
    prior_low = float(d["Low"].iloc[-21:-1].min())
    candle_low = float(d["Low"].iloc[-1])
    candle_high = float(d["High"].iloc[-1])
    candle_open = float(d["Open"].iloc[-1])
    bullish_close = price > candle_open
    hist_up = bool(hist.iloc[i] > 0 and hist.iloc[i] >= hist.iloc[i-1])

    setup = None
    reasons = []
    confidence = 0

    # A) Pullback in an established uptrend.
    near_ema = abs(price - float(ema20.iloc[i])) <= 0.8 * atr
    if trend_up and near_ema and 42 <= rsi_now <= 63 and hist_up:
        setup = "BUY_THE_DIP"
        reasons += ["Tren 1H bullish: EMA20 di atas EMA50 dan harga di atas EMA50",
                    "Harga pullback dekat EMA20", "RSI berada di area momentum sehat",
                    "MACD histogram menguat"]

    # B) Breakout of the prior 20-candle high with volume confirmation.
    elif price > prior_high and bullish_close and vr >= 1.3 and hist_up:
        setup = "BREAKOUT"
        reasons += ["Close menembus high 20 candle sebelumnya",
                    "Candle bullish dengan volume relatif meningkat",
                    "MACD histogram positif/menguat"]

    # C) Sweep of prior low then close back above it (bullish reclaim).
    elif candle_low < prior_low and price > prior_low and bullish_close and rsi_now < 55:
        setup = "LIQUIDITY_GRAB"
        reasons += ["Harga menyapu low 20 candle lalu reclaim di atas level tersebut",
                    "Candle ditutup bullish setelah sweep"]

    if setup is None or not htf_up:
        return None

    # Confidence scoring. A plan must pass the threshold before alerting.
    confidence += int(trend_up)
    confidence += int(hist_up)
    confidence += int(vr >= 1.0)
    confidence += int(45 <= rsi_now <= 65)
    confidence += int(price > float(ema200.iloc[i]))  # HTF sudah syarat wajib, tidak diberi poin
    confidence = min(5, confidence)
    if confidence < min_confidence:
        return None

    entry = price
    if setup == "BUY_THE_DIP":
        sl = min(float(d["Low"].iloc[-6:].min()) - 0.25 * atr, entry - 1.2 * atr)
    elif setup == "BREAKOUT":
        sl = min(prior_high - 0.8 * atr, entry - 1.5 * atr)
    else:
        sl = min(candle_low - 0.25 * atr, entry - 1.0 * atr)

    risk = entry - sl
    if risk <= 0:
        return None
    sl_pct = risk / entry * 100
    if sl_pct > max_sl_pct:
        return None

    # Target dibatasi resistance / likuiditas terdekat di atas entry
    fee = max(0.0, float(fee_pct)) / 100
    resistance = min((float(x) for x in (resistance_levels or []) if x > entry), default=None)
    tp2 = entry + 2.5 * risk
    if resistance is not None:
        tp2 = min(tp2, resistance)
    tp1 = entry + min(1.5 * risk, 0.6 * (tp2 - entry))
    tp3 = max(entry + 4.0 * risk, tp2 + risk)
    cost = entry * fee * 2
    rr = (tp2 - entry - cost) / (risk + cost)  # bersih setelah fee
    if rr < min_rr:
        return None

    # Ukuran posisi spot: risiko dibatasi DAN nilai beli tidak melebihi modal
    balance = max(0.0, float(account_balance))
    units = min(balance * max(0.0, float(risk_pct)) / 100 / (risk + cost), balance / (entry * (1 + fee)))
    max_loss = units * (risk + cost)
    candle_time = d["Time"].iloc[-1]
    if hasattr(candle_time, "to_pydatetime"):
        candle_time = candle_time.to_pydatetime()
    if candle_time.tzinfo is not None:
        candle_time = candle_time.astimezone(timezone.utc).replace(tzinfo=None)

    labels = {
        "BUY_THE_DIP": "BUY THE DIP",
        "BREAKOUT": "BREAKOUT BUY",
        "LIQUIDITY_GRAB": "LIQUIDITY GRAB BUY",
    }
    return {
        "symbol": symbol.upper(),
        "timeframe": timeframe,
        "setup_type": setup,
        "setup_label": labels[setup],
        "signal": "STRONG BUY" if confidence >= 4 else "BUY",
        "order_type": "MARKET",
        "confidence": int(confidence),
        "price": float(price),
        "entry": float(entry),
        "stop_loss": float(sl),
        "tp1": float(tp1),
        "tp2": float(tp2),
        "tp3": float(tp3),
        "rr": float(rr),
        "volume_ratio": float(vr),
        "rsi": float(rsi_now),
        "atr": float(atr),
        "candle_time": candle_time,
        "reasons": reasons + [f"HTF 4H bullish: {htf_up}", f"Relative volume: {vr:.2f}x"],
        "invalidations": [f"1H close di bawah SL {sl:.8g}", "Setup gugur jika momentum MACD berbalik bearish"],
        "account_balance": float(account_balance),
        "risk_pct": float(risk_pct),
        "max_loss_usd": float(max_loss),
        "units": float(units),
        "position_usd": float(units * entry),
    }


def signal_to_row(plan: dict, source: str = "github_actions") -> dict:
    return {
        "timestamp": datetime.now(timezone.utc).replace(tzinfo=None).isoformat(),
        "candle_time": plan["candle_time"].isoformat(),
        "symbol": plan["symbol"],
        "timeframe": plan["timeframe"],
        "setup_type": plan["setup_type"],
        "signal": plan["signal"],
        "order_type": plan["order_type"],
        "confidence": int(plan["confidence"]),
        "price": float(plan["price"]),
        "entry": float(plan["entry"]),
        "sl": float(plan["stop_loss"]),
        "tp1": float(plan["tp1"]),
        "tp2": float(plan["tp2"]),
        "tp3": float(plan["tp3"]),
        "rr": float(plan["rr"]),
        "volume_ratio": float(plan["volume_ratio"]),
        "rsi": float(plan["rsi"]),
        "reasons": "\n".join(plan["reasons"]),
        "invalidations": "\n".join(plan["invalidations"]),
        "status": "PENDING",
        "source": source,
        "risk_pct": float(plan["risk_pct"]),
        "position_usd": float(plan["position_usd"]),
        "units": float(plan["units"]),
    }


def format_signal_telegram(plan: dict) -> str:
    e = html.escape
    return (
        f"🎯 <b>TRADING SIGNAL — {e(plan['signal'])}</b>\n"
        f"<b>{e(plan['symbol'])}</b> · {e(plan['timeframe'])} · {e(plan['setup_label'])}\n"
        f"Confidence: <b>{plan['confidence']}/5</b> · RVOL {plan['volume_ratio']:.2f}x · RSI {plan['rsi']:.1f}\n\n"
        f"📍 Entry: <b>{plan['entry']:.8g}</b>\n"
        f"🛑 Stop Loss: <b>{plan['stop_loss']:.8g}</b>\n"
        f"🥇 TP1: <b>{plan['tp1']:.8g}</b>\n"
        f"🥈 TP2: <b>{plan['tp2']:.8g}</b>\n"
        f"🥉 TP3: <b>{plan['tp3']:.8g}</b>\n"
        f"Risk:Reward bersih ke TP2: <b>1:{plan['rr']:.2f}</b>\n\n"
        f"Risk sizing: {plan['risk_pct']:.2f}% · Est. position ${plan['position_usd']:.2f} · Max loss ${plan['max_loss_usd']:.2f}\n"
        f"🧠 <b>Reasons</b>\n" + "\n".join("• " + e(x) for x in plan["reasons"][:5]) +
        "\n\n⚠️ Spot signal only. Not an automatic order. Confirm chart and liquidity before entry."
    )

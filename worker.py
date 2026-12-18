"""
Integrated worker:
1) Volume alert 1H close from volume.py
2) Spot-only trading signals from trade_plan.py
Does not execute exchange orders.
"""
import ast
import logging
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pandas as pd
import requests
import streamlit as st
import yfinance as yf
from supabase import create_client

from trade_plan import generate_trade_plan, signal_to_row, format_signal_telegram

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("integrated-worker")

FUNCS = """
utcnow get_secret esc nz format_usd fmt_price cached get_supabase get_watchlist
insert_alert delete_alert recent_alert_exists send_telegram telegram_configured
format_alert fetch_binance fetch_yf get_data load_all baseline_series analyze_volume
atr_last detect_zones
""".split()
CONSTS = {"BINANCE_HOSTS", "DIR_LABEL", "BASELINE_MODES", "DEFAULT_WATCHLIST"}


def load_volume_core(path="volume.py"):
    path = Path(path)
    if not path.exists():
        raise FileNotFoundError(f"{path} tidak ditemukan. Pastikan dashboard tetap bernama volume.py.")
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    keep = [
        n for n in tree.body
        if (isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name in FUNCS)
        or (isinstance(n, ast.Assign) and any(getattr(t, "id", None) in CONSTS for t in n.targets))
    ]
    found = {n.name for n in keep if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
    missing = sorted(set(FUNCS) - found)
    if missing:
        raise RuntimeError(f"Fungsi volume.py tidak ditemukan: {missing}")

    ns = dict(globals(), _CACHE={}, _LOCK=threading.Lock(), z_len=5, z_margin=0.3, z_touch=2)
    module = ast.Module(body=keep, type_ignores=[])
    exec(compile(module, str(path), "exec"), ns)
    return ns


def closed_candles(df, now, hours=1):
    if df is None or df.empty:
        return pd.DataFrame()
    d = df.copy()
    d["Time"] = pd.to_datetime(d["Time"], errors="coerce")
    d = d.dropna(subset=["Time"]).sort_values("Time")
    cutoff = pd.Timestamp(now - timedelta(hours=hours))
    # Time is Binance candle OPEN time; include only candles whose close time has passed.
    return d[d["Time"] <= cutoff].reset_index(drop=True)


def build_4h(hourly):
    if hourly is None or hourly.empty:
        return pd.DataFrame()
    d = hourly.copy()
    d["Time"] = pd.to_datetime(d["Time"])
    return (d.set_index("Time")
             .resample("4h", label="left", closed="left")
             .agg({"Open":"first", "High":"max", "Low":"min", "Close":"last", "VolUSD":"sum"})
             .dropna().reset_index())


def duplicate_error(exc):
    code = getattr(exc, "code", None)
    msg = str(exc).lower()
    return code == "23505" or "23505" in msg or "duplicate key" in msg or "unique constraint" in msg


def insert_signal(sb, row):
    try:
        # Unique DB index on (symbol,timeframe,setup_type,candle_time) is the final dedupe guard.
        res = sb.table("signal_history").insert(row).execute()
        return "ok", (res.data[0].get("id") if res.data else None)
    except Exception as exc:
        if duplicate_error(exc):
            return "dup", None
        log.exception("Insert signal gagal: %s", exc)
        return "error", None


def insert_volume_row(sb, row):
    try:
        # Use the same Supabase table as volume.py, but log the actual API error.
        res = sb.table("volume_alerts").insert(row).execute()
        return "ok", (res.data[0].get("id") if res.data else None)
    except Exception as exc:
        if duplicate_error(exc):
            return "dup", None
        log.exception("Insert volume_alerts gagal: %s", exc)
        return "error", None


def process_volume(a, data, params, now):
    sent = errors = missing = duplicates = 0
    for symbol, raw in data.items():
        result = a["analyze_volume"](raw, params)
        if result is None:
            log.warning("VOLUME %s: data belum cukup/tidak tersedia", symbol)
            missing += 1
            continue
        log.info("VOLUME %s ratio=%.2fx status=%s", symbol, result["ratio"], result["status"])
        candle_time = result["candle_time"]
        if not result["eligible"] or now - candle_time > timedelta(hours=2, minutes=30):
            continue

        row = {
            "timestamp": a["utcnow"]().isoformat(),
            "candle_time": candle_time.isoformat(),
            "symbol": symbol,
            "direction": result["direction"],
            "threshold": float(params["thr"]),
            "ratio": a["nz"](result["ratio"]),
            "volume": a["nz"](result["vol_usd"]),
            "avg_volume": a["nz"](result["baseline"]),
            "price": a["nz"](result["price"]),
            "price_change": a["nz"](result["change"]),
            "move_pct": a["nz"](result["ret"]),
            "buy_pressure": a["nz"](result["taker"]),
        }
        status, alert_id = insert_volume_row(a["get_supabase"](), row)
        if status == "dup":
            duplicates += 1
            continue
        if status != "ok":
            log.error("VOLUME %s: simpan ke Supabase gagal (status=%s)", symbol, status)
            errors += 1
            continue

        ok, err = a["send_telegram"](a["format_alert"](symbol, result, params))
        if ok:
            sent += 1
        else:
            log.error("VOLUME Telegram %s: %s", symbol, err)
            a["delete_alert"](alert_id)
            errors += 1
    return {"sent": sent, "errors": errors, "missing": missing, "duplicates": duplicates}


def process_signals(a, data, sb, now):
    sent = errors = missing = duplicates = 0
    balance = float(os.getenv("ACCOUNT_BALANCE_USD", "1000"))
    risk_pct = float(os.getenv("RISK_PCT", "1.0"))
    min_conf = int(os.getenv("SIGNAL_MIN_CONFIDENCE", "3"))
    min_rr = float(os.getenv("SIGNAL_MIN_RR", "1.5"))
    max_sl_pct = float(os.getenv("SIGNAL_MAX_SL_PCT", "8.0"))

    for symbol, raw in data.items():
        d1 = closed_candles(raw, now, 1)
        if len(d1) < 80:
            log.warning("SIGNAL %s: candle 1H tertutup kurang (%d)", symbol, len(d1))
            missing += 1
            continue
        d4 = build_4h(d1)
        # Drop any incomplete 4H bar.
        d4 = closed_candles(d4, now, 4)
        buy_zones, _ = a["detect_zones"](d1, 5, 0.3, 2)
        plan = generate_trade_plan(
            d1, symbol, timeframe="1h", htf_candles=d4,
            account_balance=balance, risk_pct=risk_pct,
            min_confidence=min_conf, min_rr=min_rr, max_sl_pct=max_sl_pct,
            resistance_levels=[z["low"] for z in buy_zones],
            fee_pct=float(os.getenv("FEE_PCT", "0.1")),
        )
        if plan is None:
            log.info("SIGNAL %s: no valid setup", symbol)
            continue

        if now - plan["candle_time"] > timedelta(hours=2, minutes=30):
            log.warning("SIGNAL %s: data basi, dilewati", symbol)
            continue

        row = signal_to_row(plan)
        status, signal_id = insert_signal(sb, row)
        if status == "dup":
            duplicates += 1
            continue
        if status != "ok":
            errors += 1
            continue

        ok, err = a["send_telegram"](format_signal_telegram(plan))
        if ok:
            sent += 1
            log.info("SIGNAL %s %s conf=%s RR=%.2f", symbol, plan["setup_type"], plan["confidence"], plan["rr"])
        else:
            log.error("SIGNAL Telegram %s: %s", symbol, err)
            if signal_id is not None:
                try:
                    sb.table("signal_history").delete().eq("id", signal_id).execute()
                except Exception:
                    log.exception("Rollback signal row gagal untuk %s", symbol)
            errors += 1
    return {"sent": sent, "errors": errors, "missing": missing, "duplicates": duplicates}


def evaluate_signal(row, candles, fee, max_hours=72):
    """Return (status, result_r) atau None bila masih berjalan / data tidak lengkap."""
    start = pd.to_datetime(row["candle_time"])
    if start.tzinfo is not None:
        start = start.tz_convert("UTC").tz_localize(None)
    if candles.empty or candles["Time"].iloc[0] > start + timedelta(hours=1):
        return None
    entry, sl, tp = float(row["entry"]), float(row["sl"]), float(row["tp2"])
    net_r = lambda exit_: round((exit_ - entry - (entry + exit_) * fee) / (entry - sl), 4)
    future = candles[candles["Time"] > start].head(max_hours)
    for c in future.itertuples():
        if c.Low <= sl:  # konservatif: SL didahulukan bila satu candle menyentuh keduanya
            return "LOSS", net_r(min(sl, c.Open))
        if c.High >= tp:
            return "WIN", net_r(tp)
    if len(future) >= max_hours:
        return "TIMEOUT", net_r(float(future["Close"].iloc[-1]))
    return None


def track_signals(a, data, sb, now):
    closed = errors = 0
    fee = float(os.getenv("FEE_PCT", "0.1")) / 100
    rows = (sb.table("signal_history").select("*").eq("status", "PENDING")
            .eq("source", "github_actions").order("timestamp").execute().data or [])
    for row in rows:
        symbol = row["symbol"]
        raw = data.get(symbol)
        if raw is None:
            raw = a["get_data"](symbol)
        result = evaluate_signal(row, closed_candles(raw, now, 1), fee)
        if result is None:
            continue
        status, r = result
        res = (sb.table("signal_history")
               .update({"status": status, "result_r": r, "closed_at": now.isoformat()})
               .eq("id", row["id"]).execute())
        if not res.data:
            log.error("TRACK %s: update ditolak (cek policy RLS)", symbol)
            errors += 1
            continue
        closed += 1
        ok, err = a["send_telegram"](f"📒 <b>{a['esc'](symbol)}</b> {status}: {r:+.2f}R")
        if not ok:
            log.warning("TRACK Telegram %s: %s", symbol, err)
    log.info("TRACK | aktif=%d ditutup=%d errors=%d", len(rows), closed, errors)
    return errors


def main():
    app_file = os.getenv("APP_FILE", "volume.py")
    a = load_volume_core(app_file)
    sb = a["get_supabase"]()
    if sb is None:
        raise RuntimeError("Supabase belum terhubung. Periksa SUPABASE_URL dan SUPABASE_KEY.")
    if not a["telegram_configured"]():
        raise RuntimeError("Telegram belum terkonfigurasi. Periksa TELEGRAM_BOT_TOKEN dan TELEGRAM_CHAT_ID.")

    def env_float(name, default):
        return float(os.getenv(name, str(default)))

    params = {
        "thr": env_float("THR", 2.5),
        "lookback": int(os.getenv("LOOKBACK", "48")),
        "min_usd": env_float("MIN_USD", 50000),
        "move_thr": env_float("MOVE_THR", 0.5),
        "mode": a["BASELINE_MODES"][0],
    }
    watchlist = a["get_watchlist"]()
    if not watchlist:
        raise RuntimeError("Watchlist kosong.")

    log.info("Mulai integrated worker | watchlist=%s", ",".join(watchlist))
    data = a["load_all"](watchlist)
    now = a["utcnow"]()

    volume_stats = process_volume(a, data, params, now)
    signal_stats = process_signals(a, data, sb, now)
    track_errors = track_signals(a, data, sb, now)

    log.info(
        "SELESAI | volume sent=%d dup=%d missing=%d errors=%d | "
        "signals sent=%d dup=%d missing=%d errors=%d",
        volume_stats["sent"], volume_stats["duplicates"], volume_stats["missing"], volume_stats["errors"],
        signal_stats["sent"], signal_stats["duplicates"], signal_stats["missing"], signal_stats["errors"],
    )
    # Missing data / no setup is a warning, not a workflow failure.
    if volume_stats["errors"] or signal_stats["errors"] or track_errors:
        raise RuntimeError("Ada kegagalan operasional pada penyimpanan atau pengiriman alert. Periksa log di atas.")


if __name__ == "__main__":
    main()

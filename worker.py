"""Sekali jalan: cek candle 1H yang sudah close, simpan alert, kirim Telegram.
Fungsi diambil langsung dari app.py (tanpa menjalankan dashboard) supaya logikanya selalu sama."""
import ast, logging, os, sys, threading, time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd
import requests
import streamlit as st
import yfinance as yf
from supabase import create_client

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("worker")

FUNCS = """utcnow get_secret esc nz format_usd fmt_price cached get_supabase get_watchlist insert_alert
delete_alert recent_alert_exists send_telegram telegram_configured format_alert fetch_binance fetch_yf
get_data load_all baseline_series analyze_volume atr_last detect_zones""".split()
CONSTS = {"BINANCE_HOSTS", "DIR_LABEL", "BASELINE_MODES", "DEFAULT_WATCHLIST"}


def load_app(path):
    tree = ast.parse(open(path, encoding="utf-8").read())
    keep = [n for n in tree.body
            if (isinstance(n, ast.FunctionDef) and n.name in FUNCS)
            or (isinstance(n, ast.Assign) and any(getattr(t, "id", None) in CONSTS for t in n.targets))]
    missing = set(FUNCS) - {n.name for n in keep if isinstance(n, ast.FunctionDef)}
    if missing:
        sys.exit(f"Fungsi tidak ditemukan di {path}: {missing}")
    ns = dict(globals(), _CACHE={}, _LOCK=threading.Lock(), z_len=5, z_margin=0.3, z_touch=2)
    try:
        from trade_plan import plan_text
        ns["plan_text"] = plan_text
    except ImportError:
        pass
    exec(compile(ast.Module(body=keep, type_ignores=[]), path, "exec"), ns)
    return ns


def main():
    a = load_app(os.getenv("APP_FILE", "volume.py"))
    if a["get_supabase"]() is None or not a["telegram_configured"]():
        sys.exit("Secret Supabase / Telegram belum lengkap")

    env = lambda k, d: float(os.getenv(k) or d)
    p = {"thr": env("THR", 2.5), "lookback": int(env("LOOKBACK", 48)), "min_usd": env("MIN_USD", 50000),
         "move_thr": env("MOVE_THR", 0.5), "mode": a["BASELINE_MODES"][0]}

    data = a["load_all"](a["get_watchlist"]())
    failed = sent = 0
    for sym, df in data.items():
        r = a["analyze_volume"](df, p)
        if r is None:
            log.warning("%s: data tidak tersedia", sym)
            failed += 1
            continue
        log.info("%s ratio %.2fx %s", sym, r["ratio"], r["status"])
        # Lewati candle basi (data tertunda)
        if not r["eligible"] or a["utcnow"]() - r["candle_time"] > timedelta(hours=2, minutes=30):
            continue
        row = {"timestamp": a["utcnow"]().isoformat(), "candle_time": r["candle_time"].isoformat(),
               "symbol": sym, "direction": r["direction"], "threshold": p["thr"]}
        for col, key in (("ratio", "ratio"), ("volume", "vol_usd"), ("avg_volume", "baseline"),
                         ("price", "price"), ("price_change", "change"), ("move_pct", "ret"),
                         ("buy_pressure", "taker")):
            row[col] = a["nz"](r[key])
        status, aid = a["insert_alert"](row)
        if status == "dup":
            continue
        ok, err = a["send_telegram"](a["format_alert"](sym, r, p))
        if ok:
            sent += 1
        else:
            log.error("telegram %s: %s", sym, err)
            a["delete_alert"](aid)
        if not ok or status == "error":
            failed += 1

    log.info("Selesai: %d alert terkirim, %d masalah", sent, failed)
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()

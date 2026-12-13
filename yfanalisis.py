"""
Crypto Signal Pro v3 — fokus: KAPAN BELI & KAPAN JUAL
Gabungan Signal Pro + Volume Monitor (spot / long-only).

BELI  : 3 setup (Breakout, Liquidity Grab/sweep, Buy The Dip Fib) -> entry MARKET di close candle sinyal.
        Volume (RVOL median + buy pressure taker) & tren TF lebih besar dipakai sebagai konfirmasi.
JUAL  : SL kena | TP2 tercapai (50% keluar di TP1, SL geser ke breakeven) | sinyal EXIT:
        (a) MACD death cross + close < EMA20, (b) StochRSI jenuh-beli berbalik turun, (c) close tembus EMA50.
Semua analisis memakai candle yang SUDAH CLOSE (tidak repaint).
Backtest & tracker paper trading memakai SATU fungsi simulasi yang sama.

SQL Supabase (jalankan sekali):
    create table if not exists watchlist (symbol text primary key, added_at timestamptz default now());
    create table if not exists signal_history (
      id bigint generated always as identity primary key,
      timestamp timestamptz default now(), candle_time timestamptz,
      symbol text, timeframe text, setup_type text, signal text, order_type text,
      entry float8, sl float8, tp1 float8, tp2 float8, tp3 float8, rr float8,
      reasons text, status text default 'OPEN', source text, result_r float8, closed_at timestamptz);
    alter table signal_history add column if not exists candle_time timestamptz;
    create unique index if not exists uq_signal on signal_history(symbol, timeframe, setup_type, candle_time);
    -- bersihkan data lama (format limit-order versi sebelumnya):
    update signal_history set status='EXPIRED' where status in ('PENDING','FILLED');

Butuh streamlit >= 1.50 (memakai width="stretch").
"""
import os
import re
import json
import time
import logging
import threading
from datetime import datetime, timedelta, timezone
from concurrent.futures import ThreadPoolExecutor

import numpy as np
import pandas as pd
import plotly.graph_objects as go
from plotly.subplots import make_subplots
import requests
import streamlit as st
import yfinance as yf
from dotenv import load_dotenv
from streamlit_autorefresh import st_autorefresh
from supabase import create_client

load_dotenv()
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("csp")

st.set_page_config(page_title="🤖 Crypto Signal Pro", layout="wide", initial_sidebar_state="expanded")
st.markdown("""
<style>
.stApp { background:#0a0a1a; }
[data-testid="stMetric"] { background:linear-gradient(145deg,#111827,#0b1220); border:1px solid #1e293b;
  border-radius:16px; padding:14px; }
.stButton > button { background:linear-gradient(145deg,#00ff88,#00cc66); color:#000; font-weight:700;
  border:none; border-radius:10px; }
.reason { padding:3px 0; color:#cbd5e1; font-size:14px; }
</style>
""", unsafe_allow_html=True)

# =========================================================
# CONFIG
# =========================================================
DEFAULT_CFG = dict(
    min_conf=3,        # confidence minimum (1-5)
    min_rr=1.5,        # RR minimum ke TP2
    max_sl_pct=8.0,    # jarak SL maksimum (%)
    min_vol=0.7,       # RVOL minimum (volume candle / median baseline)
    vol_lookback=48,   # jumlah candle baseline volume
    use_htf=True,      # filter tren TF lebih besar
    fee_pct=0.2,       # fee + slippage round-trip (%)
    max_hold=48,       # maksimum candle menahan posisi
)
TIMEFRAMES = ["15m", "1h", "4h"]
TF_MIN = {"15m": 15, "1h": 60, "4h": 240, "1d": 1440}
HTF_OF = {"15m": "1h", "1h": "4h", "4h": "1d"}
HTF_RULE = {"15m": "60min", "1h": "240min", "4h": "1D"}
WARMUP_DAYS = {"15m": 3, "1h": 8, "4h": 35, "1d": 150}
CLOSED = ("WIN", "LOSS", "EXIT", "TIMEOUT")
COLS = ["Time", "Open", "High", "Low", "Close", "Volume", "VolUSD", "TakerBuyUSD"]
BINANCE_HOSTS = ["https://data-api.binance.vision", "https://api.binance.com", "https://api.binance.us"]
SETUP_SHORT = {"BREAKOUT": "🅱️ BO", "LIQUIDITY_GRAB": "🅲 LIQ", "BUY_THE_DIP": "🅰️ DIP", "WAIT": "⏳"}
VALID_SETUPS = tuple(k for k in SETUP_SHORT if k != "WAIT")


# =========================================================
# HELPER
# =========================================================
def utcnow():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def iso(dt):
    return pd.Timestamp(dt).strftime("%Y-%m-%dT%H:%M:%SZ")


def get_secret(name, default=""):
    v = os.getenv(name)
    if v:
        return v.strip()
    try:
        return str(st.secrets.get(name, default)).strip()
    except Exception:
        return default


def esc(s):
    return str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def fmt_price(v):
    if v is None or pd.isna(v):
        return "-"
    if v >= 1000: return f"${v:,.2f}"
    if v >= 100: return f"${v:,.3f}"
    if v >= 1: return f"${v:,.4f}"
    if v >= 0.01: return f"${v:,.6f}"
    return f"${v:,.8f}"


@st.cache_resource
def _store():
    # cache global yang bertahan antar-rerun (variabel modul biasa di-reset tiap rerun Streamlit)
    return {}, threading.Lock()


_CACHE, _LOCK = _store()


def _cached(key, ttl, fn):
    now = time.time()
    with _LOCK:
        hit = _CACHE.get(key)
        if hit and now - hit[0] < ttl:
            return hit[1]
    val = fn()
    with _LOCK:
        if len(_CACHE) > 500:
            _CACHE.clear()
        _CACHE[key] = (now, val)
    return val


def db_bust():
    with _LOCK:
        for k in [k for k in _CACHE if k[0] == "db"]:
            del _CACHE[k]


# =========================================================
# SUPABASE (opsional)
# =========================================================
@st.cache_resource
def _make_client(url, key):
    return create_client(url, key)  # exception tidak ikut ter-cache -> otomatis dicoba lagi


def get_supabase():
    url, key = get_secret("SUPABASE_URL"), get_secret("SUPABASE_KEY")
    if not url or not key:
        try:
            url, key = st.secrets["supabase"]["url"], st.secrets["supabase"]["key"]
        except Exception:
            return None
    try:
        return _make_client(url, key)
    except Exception as e:
        log.error("Supabase init: %s", e)
        return None


def db_ok():
    return get_supabase() is not None


def get_watchlist():
    sb = get_supabase()
    if sb is None:
        return ["BTC", "ETH", "SOL"]
    try:
        try:
            res = sb.table("watchlist").select("symbol").order("added_at").execute()
        except Exception:
            res = sb.table("watchlist").select("symbol").execute()
        return [r["symbol"] for r in res.data] if res.data else ["BTC"]
    except Exception as e:
        log.warning("get_watchlist: %s", e)
        return ["BTC"]


def add_coin(symbol):
    sb = get_supabase()
    if sb is None:
        return True
    try:
        sb.table("watchlist").insert({"symbol": symbol}).execute()
        return True
    except Exception as e:
        log.warning("add_coin: %s", e)
        return False


def remove_coin(symbol):
    sb = get_supabase()
    if sb is None:
        return True
    try:
        sb.table("watchlist").delete().eq("symbol", symbol).execute()
        return True
    except Exception as e:
        log.warning("remove_coin: %s", e)
        return False


def get_signals(limit=1000):
    def _load():
        sb = get_supabase()
        if sb is None:
            return []
        try:
            res = sb.table("signal_history").select("*").order("timestamp", desc=True).limit(limit).execute()
            return res.data or []
        except Exception as e:
            log.warning("get_signals: %s", e)
            return []
    return _cached(("db", "signals"), 10, _load)


def insert_signal(row):
    """Return (status, id): ok | dup | error | nodb. Unique index menjamin dedupe atomik."""
    sb = get_supabase()
    if sb is None:
        return "nodb", None
    try:
        res = sb.table("signal_history").insert(row).execute()
        db_bust()
        return "ok", (res.data[0].get("id") if res.data else None)
    except Exception as e:
        if "23505" in str(e) or "duplicate" in str(e).lower():
            return "dup", None
        log.warning("insert_signal: %s", e)
        return "error", None


def close_signal(sig_id, fields):
    """Update bersyarat (status masih OPEN) -> hanya satu sesi yang menang, notifikasi tidak dobel."""
    sb = get_supabase()
    if sb is None:
        return False
    try:
        res = sb.table("signal_history").update(fields).eq("id", sig_id).eq("status", "OPEN").execute()
        db_bust()
        return bool(res.data)
    except Exception as e:
        log.warning("close_signal: %s", e)
        return False


# =========================================================
# TELEGRAM
# =========================================================
def telegram_configured():
    return bool(get_secret("TELEGRAM_BOT_TOKEN") and get_secret("TELEGRAM_CHAT_ID"))


def send_telegram(text):
    token, chat = get_secret("TELEGRAM_BOT_TOKEN"), get_secret("TELEGRAM_CHAT_ID")
    if not token or not chat:
        return False, "TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID belum diisi"
    try:
        r = requests.post(f"https://api.telegram.org/bot{token}/sendMessage",
                          json={"chat_id": chat, "text": text[:4000], "parse_mode": "HTML",
                                "disable_web_page_preview": True}, timeout=10)
        if r.status_code == 200:
            return True, ""
        try:
            return False, r.json().get("description", f"HTTP {r.status_code}")
        except Exception:
            return False, f"HTTP {r.status_code}"
    except Exception as e:
        return False, str(e)


def fmt_buy(p):
    e = p["entry"]
    pc = lambda v: (v / e - 1) * 100
    t = (f"🟢 <b>BUY {esc(p['symbol'])}</b> · {esc(p['timeframe'])}\n{esc(p['label'])}\n"
         f"Confidence {'⭐' * p['confidence']} ({p['confidence']}/5)\n\n"
         f"🎯 Entry (market): <b>{fmt_price(e)}</b>\n"
         f"🛑 SL: <b>{fmt_price(p['stop_loss'])}</b> ({pc(p['stop_loss']):+.2f}%)\n"
         f"🥇 TP1: <b>{fmt_price(p['tp1'])}</b> ({pc(p['tp1']):+.2f}%) → jual 50%, SL ke breakeven\n"
         f"🥈 TP2: <b>{fmt_price(p['tp2'])}</b> ({pc(p['tp2']):+.2f}%) → jual sisa\n"
         f"📊 RR 1:{p['rr']:.2f}\n\n"
         f"💰 Posisi ${p['position_usd']:.2f} · risiko ${p['max_loss_usd']:.2f}\n\n"
         "🧠 " + "\n".join(esc(r) for r in p["reasons"][:6]) + "\n\n"
         "🔴 <b>JUAL</b> jika SL kena, TP2 tercapai, atau muncul sinyal SELL "
         "(MACD death cross + close &lt; EMA20 / StochRSI balik turun / close tembus EMA50).\n"
         f"🕐 candle {p['candle_time']:%Y-%m-%d %H:%M} UTC\n<i>Bukan saran finansial.</i>")
    return t


def fmt_close(row, status, r_val, reason=""):
    icon = {"WIN": "✅ TP", "LOSS": "🛑 SL", "EXIT": "🔴 SELL", "TIMEOUT": "⌛ TIMEOUT"}[status]
    t = (f"{icon} <b>{esc(row['symbol'])}</b> · {esc(row.get('timeframe'))}\n"
         f"{esc(row.get('signal', ''))}\nHasil: <b>{r_val:+.2f}R</b>")
    if reason:
        t += f"\nAlasan jual: {esc(reason)}"
    return t


# =========================================================
# DATA (closed candle only)
# =========================================================
def _drop_open(df, interval):
    """Buang candle yang belum close -> tidak ada repaint."""
    if df is None or df.empty:
        return df
    end = df["Time"] + pd.Timedelta(minutes=TF_MIN[interval])
    return df[end <= pd.Timestamp(utcnow())].reset_index(drop=True)


def _klines_df(raw):
    df = pd.DataFrame(raw, columns=["t", "Open", "High", "Low", "Close", "Volume", "ct",
                                    "VolUSD", "n", "tb", "TakerBuyUSD", "ig"])
    df["Time"] = pd.to_datetime(df["t"], unit="ms")
    for c in COLS[1:]:
        df[c] = pd.to_numeric(df[c], errors="coerce")
    return df[COLS]


def resample_ohlc(df, rule):
    agg = {"Open": "first", "High": "max", "Low": "min", "Close": "last"}
    for c in ("Volume", "VolUSD"):
        if c in df:
            agg[c] = "sum"
    if "TakerBuyUSD" in df:
        agg["TakerBuyUSD"] = lambda s: s.sum(min_count=1)
    return (df.set_index("Time").resample(rule).agg(agg)
            .dropna(subset=["Open", "Close"]).reset_index())


def _fetch_yf(symbol, interval):
    yf_int = {"15m": "15m", "1h": "1h", "4h": "1h", "1d": "1d"}[interval]
    period = {"15m": "30d", "1h": "60d", "4h": "60d", "1d": "1y"}[interval]
    try:
        df = yf.download(f"{symbol}-USD", interval=yf_int, period=period, progress=False, auto_adjust=False)
        if df is None or df.empty:
            return None
        if isinstance(df.columns, pd.MultiIndex):
            df.columns = df.columns.get_level_values(0)
        df = df.reset_index()
        df = df.rename(columns={df.columns[0]: "Time"})
        t = pd.to_datetime(df["Time"])
        if t.dt.tz is not None:
            t = t.dt.tz_convert("UTC").dt.tz_localize(None)
        df["Time"] = t
        df = df.dropna(subset=["Open", "High", "Low", "Close", "Volume"])
        df["VolUSD"] = df["Volume"] * df["Close"]
        df["TakerBuyUSD"] = np.nan
        df = df[COLS]
        if interval == "4h":
            df = resample_ohlc(df, "240min")
        return _drop_open(df, interval).reset_index(drop=True)
    except Exception as e:
        log.warning("yfinance %s: %s", symbol, e)
        return None


def get_klines(symbol, interval, limit=500):
    def _load():
        df = None
        for host in BINANCE_HOSTS:
            try:
                r = requests.get(f"{host}/api/v3/klines", timeout=8,
                                 params={"symbol": f"{symbol}USDT", "interval": interval, "limit": limit})
                raw = r.json() if r.status_code == 200 else None
                if raw:
                    df = _klines_df(raw)
                    break
            except Exception as e:
                log.warning("binance %s %s: %s", host, symbol, e)
        if df is None:
            df = _fetch_yf(symbol, interval)
        if df is None or df.empty:
            return None
        df = _drop_open(df, interval).tail(limit).reset_index(drop=True)
        return df if len(df) >= 60 and df["Close"].iloc[-1] > 0 else None
    return _cached(("d", symbol, interval, limit), 30, _load)


@st.cache_data(ttl=120, show_spinner=False)
def get_history(symbol, interval, days):
    """Candle historis (pagination Binance, 1000/request), hanya candle closed."""
    end_ms = int(time.time() * 1000)
    start_ms = end_ms - int(days * 86400 * 1000)
    for host in BINANCE_HOSTS:
        frames, cursor = [], start_ms
        try:
            while cursor < end_ms:
                r = requests.get(f"{host}/api/v3/klines", timeout=15,
                                 params={"symbol": f"{symbol}USDT", "interval": interval,
                                         "startTime": cursor, "endTime": end_ms, "limit": 1000})
                r.raise_for_status()
                raw = r.json()
                if not raw:
                    break
                frames.append(_klines_df(raw))
                nxt = int(raw[-1][0]) + 1
                if nxt <= cursor or len(raw) < 1000:
                    break
                cursor = nxt
            if frames:
                out = pd.concat(frames, ignore_index=True).drop_duplicates("Time").sort_values("Time")
                return _drop_open(out, interval).reset_index(drop=True)
        except Exception as e:
            log.warning("history %s %s: %s", host, symbol, e)
    fb = _fetch_yf(symbol, interval)
    return fb if fb is not None else pd.DataFrame(columns=COLS)


# =========================================================
# INDIKATOR
# =========================================================
def EMA(s, p):
    return s.ewm(span=p, adjust=False).mean()


def RSI(close, period=14):
    d = close.diff()
    ag = d.clip(lower=0).ewm(alpha=1 / period, adjust=False, min_periods=period).mean()
    al = (-d.clip(upper=0)).ewm(alpha=1 / period, adjust=False, min_periods=period).mean()
    rsi = 100 - 100 / (1 + ag / al.replace(0, np.nan))
    return rsi.where(al != 0, 100.0)


def MACD(close, fast=12, slow=26, sig=9):
    line = EMA(close, fast) - EMA(close, slow)
    signal = line.ewm(span=sig, adjust=False).mean()
    return line, signal, line - signal


def StochRSI(close, period=14, smooth_k=3, smooth_d=3):
    rsi = RSI(close, period)
    lo, hi = rsi.rolling(period).min(), rsi.rolling(period).max()
    raw = ((rsi - lo) / (hi - lo).replace(0, np.nan) * 100).fillna(50)
    k = raw.rolling(smooth_k).mean()
    return k, k.rolling(smooth_d).mean()


def ATR(df, period=14):
    h, l, c = df["High"], df["Low"], df["Close"]
    tr = pd.concat([h - l, (h - c.shift()).abs(), (l - c.shift()).abs()], axis=1).max(axis=1)
    return tr.ewm(alpha=1 / period, adjust=False, min_periods=period).mean()


def ADX(df, period=14):
    h, l = df["High"], df["Low"]
    up, dn = h.diff(), -l.diff()
    plus = pd.Series(np.where((up > dn) & (up > 0), up, 0.0), index=df.index)
    minus = pd.Series(np.where((dn > up) & (dn > 0), dn, 0.0), index=df.index)
    atr = ATR(df, period)
    pdi = 100 * plus.ewm(alpha=1 / period, adjust=False).mean() / atr
    mdi = 100 * minus.ewm(alpha=1 / period, adjust=False).mean() / atr
    dx = 100 * (pdi - mdi).abs() / (pdi + mdi).replace(0, np.nan)
    return dx.ewm(alpha=1 / period, adjust=False).mean()


def add_indicators(df, vol_lb=48):
    """Semua indikator kausal (tidak melihat masa depan) -> aman dipakai untuk backtest."""
    x = df.reset_index(drop=True).copy()
    c = x["Close"]
    x["ema20"], x["ema50"] = EMA(c, 20), EMA(c, 50)
    x["rsi"] = RSI(c)
    x["dif"], x["dea"], x["hist"] = MACD(c)
    x["k"], x["d"] = StochRSI(c)
    x["atr"], x["adx"] = ATR(x), ADX(x)
    base = x["VolUSD"].shift(1).rolling(vol_lb, min_periods=max(6, vol_lb // 2)).median()
    x["rvol"] = x["VolUSD"] / base.replace(0, np.nan)
    x["taker"] = x["TakerBuyUSD"] / x["VolUSD"].replace(0, np.nan) * 100
    return x


def exit_reasons(x):
    """Sinyal JUAL berbasis event pada candle close. '' = tidak ada sinyal."""
    dif, dea, k, d, h, c = x["dif"], x["dea"], x["k"], x["d"], x["hist"], x["Close"]
    a = ((dif.shift(1) >= dea.shift(1)) & (dif < dea) & (c < x["ema20"])).to_numpy()
    b = ((k.shift(1) > 75) & (k.shift(1) >= d.shift(1)) & (k < d) & (h < h.shift(1))).to_numpy()
    e = ((c.shift(1) >= x["ema50"].shift(1)) & (c < x["ema50"])).to_numpy()
    return pd.Series(np.select(
        [a, b, e],
        ["MACD death cross + close < EMA20", "StochRSI jenuh-beli berbalik turun", "Close menembus EMA50 ke bawah"],
        default=""), index=x.index)


# =========================================================
# LEVEL: zona likuiditas (cluster ATR), fibonacci
# =========================================================
def detect_zones(df, atr, length=5, margin=0.3, min_touches=2):
    """Equal highs (buy-side) / equal lows (sell-side). Zona yang sudah tersapu dibuang."""
    if df is None or len(df) < 2 * length + 30:
        return [], []
    d = df.reset_index(drop=True)
    w = 2 * length + 1
    ph = d["High"] == d["High"].rolling(w, center=True).max()
    pl = d["Low"] == d["Low"].rolling(w, center=True).min()
    tol, pad = atr * margin, atr * 0.1
    price = float(d["Close"].iloc[-1])

    def build(idxs, vals, side):
        if not idxs:
            return []
        pts = sorted(zip(vals, idxs))
        groups, cur = [], [pts[0]]
        for pt in pts[1:]:
            if pt[0] - cur[0][0] <= tol:
                cur.append(pt)
            else:
                groups.append(cur)
                cur = [pt]
        groups.append(cur)
        zones = []
        for g in groups:
            if len(g) < min_touches:
                continue
            gv, gi = [p[0] for p in g], [p[1] for p in g]
            lo, hi = min(gv) - pad, max(gv) + pad
            after = d.iloc[max(gi) + 1:]
            swept = bool((after["High"] > hi).any()) if side == "buy" else bool((after["Low"] < lo).any())
            if swept:
                continue
            zones.append({"side": side, "price": float(np.mean(gv)), "low": float(lo), "high": float(hi),
                          "touches": len(g)})
        return zones

    buy = build(d.index[ph].tolist(), d.loc[ph, "High"].tolist(), "buy")
    sell = build(d.index[pl].tolist(), d.loc[pl, "Low"].tolist(), "sell")
    buy.sort(key=lambda z: abs(z["price"] - price))
    sell.sort(key=lambda z: abs(z["price"] - price))
    return buy, sell


def get_fibonacci(df, lookback=100):
    r = df.tail(lookback).reset_index(drop=True)
    hi_i, lo_i = int(r["High"].idxmax()), int(r["Low"].idxmin())
    hi, lo = float(r["High"].iloc[hi_i]), float(r["Low"].iloc[lo_i])
    diff = hi - lo
    if diff <= 0:
        return None
    trend = "up" if lo_i < hi_i else "down"
    ratios = [0.236, 0.382, 0.5, 0.618, 0.786]
    lv = {q: hi - diff * q for q in ratios} if trend == "up" else {q: lo + diff * q for q in ratios}
    return {"trend": trend, "high": hi, "low": lo, "range": diff, "levels": lv}


def _targets(entry, risk, cands):
    cands = sorted(c for c in cands if c is not None and c >= entry + risk)
    tps = [cands[k] if k < len(cands) else entry + risk * m for k, m in enumerate((1.5, 2.5, 4.0))]
    for k in (1, 2):
        if tps[k] <= tps[k - 1]:
            tps[k] = tps[k - 1] + risk * 0.75
    return tps


# =========================================================
# ENGINE SINYAL BELI
# =========================================================
def evaluate(x, symbol, tf, cfg, htf_ok=True, balance=1000.0, risk_pct=2.0):
    """x = DataFrame ber-indikator; baris terakhir = candle CLOSED terakhir. Return plan (action BUY / WAIT)."""
    if x is None or len(x) < 120:
        return None
    x = x.reset_index(drop=True)
    L, P = x.iloc[-1], x.iloc[-2]
    price = float(L["Close"])
    atr = float(L["atr"]) if pd.notna(L["atr"]) and L["atr"] > 0 else price * 0.02
    rvol = float(L["rvol"]) if pd.notna(L["rvol"]) else 1.0
    taker = float(L["taker"]) if pd.notna(L["taker"]) else None
    adx = float(L["adx"]) if pd.notna(L["adx"]) else 0.0
    k0, d0 = float(L["k"]), float(L["d"])
    macd_up = bool(L["dif"] > L["dea"])
    hist_up = bool(L["hist"] > P["hist"])
    bull_candle = bool(L["Close"] > L["Open"])
    cross = bool(((x["k"].shift(1) < x["d"].shift(1)) & (x["k"] > x["d"])).iloc[-2:].any())
    ctime = x["Time"].iloc[-1]
    base = dict(symbol=symbol, timeframe=tf, price=price, atr=atr, rvol=rvol, taker=taker, adx=adx,
                rsi=float(L["rsi"]), htf_ok=bool(htf_ok), candle_time=ctime.to_pydatetime(),
                age_min=(utcnow() - (ctime + timedelta(minutes=TF_MIN[tf])).to_pydatetime()).total_seconds() / 60,
                bearish=bool(price < L["ema50"] and L["ema20"] < L["ema50"]),
                sell_reason=exit_reasons(x.tail(3)).iloc[-1])

    def wait(reason):
        return {**base, "action": "WAIT", "setup_type": "WAIT", "label": f"⏳ WAIT — {reason}",
                "confidence": 0, "entry": price, "stop_loss": price, "tp1": price, "tp2": price, "tp3": price,
                "rr": 0.0, "reasons": [reason], "units": 0.0, "position_usd": 0.0, "max_loss_usd": 0.0}

    if cfg["use_htf"] and not htf_ok:
        return wait("Tren TF lebih besar bearish (filter HTF)")
    if rvol < cfg["min_vol"]:
        return wait(f"Volume terlalu rendah (RVOL {rvol:.2f}x)")

    zb, zs = detect_zones(x.iloc[:-2], atr)          # zona yang ada SEBELUM 2 candle terakhir
    up_levels = [z["price"] for z in zb if z["price"] > price]
    cands, rejects = [], []

    # --- 1) BREAKOUT: close menembus high 20 candle terakhir ---
    res20 = float(x["High"].iloc[-21:-1].max())
    if price > res20 * 1.001 and price - res20 <= 1.5 * atr:
        if macd_up and rvol >= 1.3 and price > L["ema50"] and (taker is None or taker >= 52):
            sl = min(res20 - 0.5 * atr, price - 1.2 * atr)
            tps = _targets(price, price - sl, up_levels)
            why = [f"✅ Close menembus high 20 candle ({fmt_price(res20)})"]
            if taker is not None:
                why.append(f"✅ Buy pressure {taker:.0f}%")
            cands.append(("BREAKOUT", f"🅱️ BREAKOUT (tembus {fmt_price(res20)})", price, sl, tps, why))
        else:
            rejects.append("Breakout belum terkonfirmasi (butuh MACD bullish, RVOL ≥ 1.3x, di atas EMA50, buy pressure ≥ 52%)")

    # --- 2) LIQUIDITY GRAB: sweep equal-lows lalu close kembali di atas zona ---
    sweep_low = float(x["Low"].iloc[-2:].min())
    for z in zs:
        if sweep_low < z["low"] and price > z["price"]:
            if rvol >= 1.0 and (macd_up or hist_up):
                sl = sweep_low - 0.2 * atr
                if price - sl < 0.8 * atr:
                    sl = price - 0.8 * atr
                fib_ = get_fibonacci(x, 100)
                extra = list(fib_["levels"].values()) + [fib_["high"]] if fib_ else []
                tps = _targets(price, price - sl, up_levels + extra)
                cands.append(("LIQUIDITY_GRAB", f"🅲 LIQUIDITY GRAB (SSL {fmt_price(z['price'])} ×{z['touches']})",
                              price, sl, tps, [f"✅ Sweep di bawah SSL {fmt_price(z['price'])}, close kembali di atas zona"]))
            else:
                rejects.append("Sweep SSL terdeteksi tapi volume/momentum belum mendukung")
            break

    # --- 3) BUY THE DIP: pullback ke Fib 0.5-0.618 + konfirmasi pembalikan ---
    fib = get_fibonacci(x, 100)
    if fib and fib["trend"] == "up" and fib["range"] >= 3 * atr:
        lv = fib["levels"]
        f5, f618, f786 = lv[0.5], lv[0.618], lv[0.786]
        if f618 * 0.985 <= price <= f5 * 1.01:
            if cross and hist_up and bull_candle and k0 < 50:
                sl = min(f786 * 0.997, price - 1.2 * atr)
                tps = _targets(price, price - sl, [lv[0.382], lv[0.236], fib["high"]])
                cands.append(("BUY_THE_DIP", f"🅰️ BUY THE DIP (zona Fib 0.5–0.618)", price, sl, tps,
                              [f"✅ Pullback ke zona Fib ({fmt_price(f618)}–{fmt_price(f5)}) pada uptrend swing",
                               f"✅ StochRSI cross up (K={k0:.0f}) + histogram naik + candle bullish"]))
            else:
                rejects.append("Harga di zona Fib tapi belum ada konfirmasi (StochRSI cross, histogram naik, candle bullish)")

    if not cands:
        return wait(rejects[0] if rejects else "Tidak ada setup — harga di tengah range")

    setup, label, entry, sl, (tp1, tp2, tp3), why = cands[0]
    risk = entry - sl
    if risk <= 0:
        return wait("Setup tidak valid (SL >= entry)")
    sl_pct = risk / entry * 100
    if sl_pct > cfg["max_sl_pct"]:
        return wait(f"SL terlalu jauh ({sl_pct:.1f}%)")
    rr = (tp2 - entry) / risk
    if rr < cfg["min_rr"]:
        return wait(f"RR terlalu rendah (1:{rr:.2f}, minimal 1:{cfg['min_rr']})")

    conf, reasons = 0.0, list(why)
    if macd_up:
        conf += 1; reasons.append("✅ MACD bullish (DIF > DEA)")
    elif hist_up:
        conf += 0.5; reasons.append("🟡 Histogram MACD mulai naik")
    if cross and k0 < 50:
        conf += 1; reasons.append(f"✅ StochRSI cross up (K={k0:.0f})")
    elif k0 > d0 and k0 < 60:
        conf += 0.5; reasons.append(f"🟡 StochRSI bullish (K={k0:.0f})")
    if rvol >= 1.2:
        conf += 1; reasons.append(f"✅ Volume tinggi (RVOL {rvol:.2f}x vs median)")
    elif rvol >= 1.0:
        conf += 0.5; reasons.append(f"🟡 Volume cukup (RVOL {rvol:.2f}x)")
    else:
        reasons.append(f"⚠️ Volume biasa (RVOL {rvol:.2f}x)")
    if taker is not None and taker >= 55:
        conf += 0.5; reasons.append(f"✅ Buy pressure {taker:.0f}%")
    if cfg["use_htf"] and htf_ok:
        conf += 1; reasons.append(f"✅ Searah tren {HTF_OF[tf]} (EMA20 > EMA50)")
    if adx >= 20:
        conf += 0.5; reasons.append(f"✅ ADX {adx:.0f} (trending)")
    else:
        reasons.append(f"ℹ️ ADX {adx:.0f} (lemah/sideways)")
    conf_i = min(5, int(conf + 0.5))

    max_loss = balance * risk_pct / 100
    units = min(max_loss / risk, balance / entry)       # tidak melebihi modal (spot)
    return {**base, "action": "BUY", "setup_type": setup, "label": label, "confidence": conf_i,
            "entry": float(entry), "stop_loss": float(sl), "tp1": float(tp1), "tp2": float(tp2), "tp3": float(tp3),
            "rr": float(rr), "reasons": reasons, "units": units, "position_usd": units * entry,
            "max_loss_usd": units * risk}


def is_valid(plan, cfg, min_conf=None):
    mc = cfg["min_conf"] if min_conf is None else min_conf
    return bool(plan and plan["action"] == "BUY" and plan["confidence"] >= mc and plan["rr"] >= cfg["min_rr"])


def plan_to_row(plan, source="auto"):
    return {"timestamp": iso(utcnow()), "candle_time": iso(plan["candle_time"]),
            "symbol": plan["symbol"], "timeframe": plan["timeframe"], "setup_type": plan["setup_type"],
            "signal": plan["label"], "order_type": "MARKET", "entry": float(plan["entry"]),
            "sl": float(plan["stop_loss"]), "tp1": float(plan["tp1"]), "tp2": float(plan["tp2"]),
            "tp3": float(plan["tp3"]), "rr": float(plan["rr"]),
            "reasons": json.dumps(plan["reasons"], ensure_ascii=False), "status": "OPEN", "source": source}


# =========================================================
# SIMULASI TRADE (SATU fungsi untuk backtest & tracker)
# Entry MARKET di OPEN candle setelah sinyal. 50% keluar di TP1 lalu SL geser ke breakeven; sisa ke TP2.
# Dalam satu candle SL dicek lebih dulu (konservatif). Sinyal EXIT -> keluar di close candle tsb.
# =========================================================
def simulate_trade(fut, sl, tp1, tp2, fee_pct, max_hold, exit_flags=None, force_close=False):
    n = len(fut)
    if n == 0:
        return {"status": "OPEN", "r": 0.0, "bars": 0, "closed_idx": None}
    O, H, L, C = (fut[c].to_numpy(float) for c in ("Open", "High", "Low", "Close"))
    fill = O[0]
    risk = fill - sl
    if risk <= 0 or tp1 <= fill:                      # gap: entry sudah tidak valid
        return {"status": "EXPIRED", "r": 0.0, "bars": 0, "closed_idx": 0}
    cost = fill * fee_pct / 100 / risk
    r1, r2 = (tp1 - fill) / risk, (tp2 - fill) / risk
    stage, locked = 1, 0.0

    def res(status, r, i):
        return {"status": status, "r": float(r), "bars": i + 1, "closed_idx": i}

    for i in range(n):
        if stage == 1:
            if L[i] <= sl:
                return res("LOSS", -1 - cost, i)
            if H[i] >= tp1:
                stage, locked = 2, 0.5 * r1           # cek TP2/BE baru mulai candle berikutnya
        else:
            if L[i] <= fill:
                return res("WIN", locked - cost, i)
            if H[i] >= tp2:
                return res("WIN", locked + 0.5 * r2 - cost, i)
        mtm = (C[i] - fill) / risk
        now_r = locked + (0.5 if stage == 2 else 1.0) * mtm - cost
        if exit_flags is not None and exit_flags[i]:
            return res("EXIT", now_r, i)
        if i + 1 >= max_hold:
            return res("TIMEOUT", now_r, i)
    mtm = (C[-1] - fill) / risk
    now_r = locked + (0.5 if stage == 2 else 1.0) * mtm - cost
    return res("TIMEOUT" if force_close else "OPEN", now_r, n - 1)


def perf_stats(rs):
    rs = pd.Series(rs, dtype=float).dropna()
    if rs.empty:
        return dict(n=0, wins=0, losses=0, win_rate=0.0, avg_r=0.0, pf=0.0, total_r=0.0, max_dd=0.0)
    wins, losses = rs[rs > 0], rs[rs <= 0]
    gl = abs(losses.sum())
    pf = wins.sum() / gl if gl > 0 else (float("inf") if wins.sum() > 0 else 0.0)
    cum = rs.cumsum()
    dd = float((cum - np.maximum(cum.cummax(), 0)).min())
    return dict(n=len(rs), wins=len(wins), losses=len(losses), win_rate=len(wins) / len(rs) * 100,
                avg_r=float(rs.mean()), pf=float(pf), total_r=float(rs.sum()), max_dd=dd)


def fmt_pf(pf):
    return "∞" if pf == float("inf") else f"{pf:.2f}"


# =========================================================
# BACKTEST (tanpa lookahead; HTF dari candle HTF yang sudah selesai)
# =========================================================
def htf_bool_array(df, tf):
    rule = HTF_RULE.get(tf)
    if rule is None:
        return np.ones(len(df), bool)
    h = resample_ohlc(df, rule)
    bull = (EMA(h["Close"], 20) > EMA(h["Close"], 50)).to_numpy()
    bull[:55] = False
    s = pd.Series(bull, index=h["Time"]).shift(1)       # nilai baru tersedia setelah candle HTF selesai
    return s.reindex(df["Time"], method="ffill").fillna(False).astype(bool).to_numpy()


def run_backtest(df, symbol, tf, cfg, min_conf, step, progress=None):
    x = add_indicators(df, cfg["vol_lookback"])
    n = len(x)
    ef = (exit_reasons(x) != "").to_numpy()
    htf = htf_bool_array(df, tf) if cfg["use_htf"] else np.ones(n, bool)
    rows, i = [], 150
    while i < n - 2:
        plan = evaluate(x.iloc[max(0, i - 299):i + 1], symbol, tf, cfg, bool(htf[i]))
        if is_valid(plan, cfg, min_conf):
            j = i + 1
            fut = x.iloc[j:j + cfg["max_hold"]]
            sim = simulate_trade(fut, plan["stop_loss"], plan["tp1"], plan["tp2"], cfg["fee_pct"],
                                 cfg["max_hold"], ef[j:j + cfg["max_hold"]], force_close=True)
            if sim["status"] != "EXPIRED":
                rows.append({"Date": x["Time"].iloc[i], "Setup": plan["setup_type"], "Conf": plan["confidence"],
                             "Entry": plan["entry"], "SL": plan["stop_loss"], "TP1": plan["tp1"],
                             "TP2": plan["tp2"], "RR": plan["rr"], "Status": sim["status"], "R": sim["r"],
                             "Bars": sim["bars"]})
            i += max(step, sim["bars"])
        else:
            i += step
        if progress and i % 50 == 0:
            progress(min(i / n, 1.0))
    bt = pd.DataFrame(rows)
    return bt, (perf_stats(bt["R"]) if not bt.empty else {})


# =========================================================
# SCANNER, ALERT, TRACKER
# =========================================================
def htf_live(symbol, tf):
    h = HTF_OF.get(tf)
    df = get_klines(symbol, h, 300) if h else None
    if df is None or len(df) < 55:
        return False
    return bool(EMA(df["Close"], 20).iloc[-1] > EMA(df["Close"], 50).iloc[-1])


def scan_symbol(sym, cfg, tfs, balance, risk_pct):
    out = {}
    for tf in tfs:
        df = get_klines(sym, tf, 500)
        if df is None or len(df) < 150:
            continue
        x = add_indicators(df, cfg["vol_lookback"])
        htf = htf_live(sym, tf) if cfg["use_htf"] else True
        plan = evaluate(x, sym, tf, cfg, htf, balance, risk_pct)
        if plan:
            out[tf] = plan
    return out


def process_alerts(scan, cfg, send_tg):
    """Insert dulu (dedupe atomik per coin+TF+setup+candle), baru kirim Telegram. 1 posisi aktif per coin."""
    sent = 0
    active = {r["symbol"] for r in get_signals() if r.get("status") == "OPEN"}
    for sym, per_tf in scan.items():
        valid = [p for p in per_tf.values() if is_valid(p, cfg)]
        if not valid or sym in active:
            continue
        best = max(valid, key=lambda p: (p["confidence"], TF_MIN[p["timeframe"]]))
        if best["age_min"] > TF_MIN[best["timeframe"]] * 0.5:      # sinyal basi -> tampil saja, tidak di-alert
            continue
        key = (sym, best["timeframe"], best["setup_type"], best["candle_time"])
        if key in st.session_state.alert_seen:
            continue
        st.session_state.alert_seen.add(key)
        status, _ = insert_signal(plan_to_row(best))
        if status in ("dup", "error"):
            continue
        active.add(sym)
        if send_tg and telegram_configured():
            ok, err = send_telegram(fmt_buy(best))
            if not ok:
                log.warning("telegram: %s", err)
        sent += 1
    return sent


def update_positions(cfg, send_tg):
    """Replay candle sejak sinyal (idempotent). Tutup posisi saat SL/TP/SELL/TIMEOUT dan kirim notifikasi JUAL."""
    changed = 0
    for r in [r for r in get_signals() if r.get("status") == "OPEN"]:
        try:
            tf = r.get("timeframe") if r.get("timeframe") in TF_MIN else "1h"
            ct = pd.to_datetime(r.get("candle_time") or r["timestamp"], utc=True).tz_convert(None)
            days = int((utcnow() - ct).total_seconds() / 86400) + WARMUP_DAYS.get(tf, 8) + 1
            df = get_history(r["symbol"], tf, min(days, 365))
            if df is None or df.empty:
                continue
            x = add_indicators(df, cfg["vol_lookback"])
            why = exit_reasons(x).to_numpy()
            mask = (x["Time"] > ct).to_numpy()
            fut = x[mask]
            if fut.empty:
                continue
            sim = simulate_trade(fut, r["sl"], r["tp1"], r["tp2"], cfg["fee_pct"], cfg["max_hold"],
                                 why[mask] != "")
            st_ = sim["status"]
            if st_ == "EXPIRED":
                new = {"status": "EXPIRED", "result_r": 0.0, "closed_at": iso(utcnow())}
            elif st_ in CLOSED:
                end = fut["Time"].iloc[sim["closed_idx"]] + timedelta(minutes=TF_MIN[tf])
                new = {"status": st_, "result_r": round(sim["r"], 4), "closed_at": iso(end)}
            else:
                continue
            if close_signal(r["id"], new):
                changed += 1
                if send_tg and st_ in CLOSED and telegram_configured():
                    reason = why[mask][sim["closed_idx"]] if st_ == "EXIT" else ""
                    send_telegram(fmt_close(r, st_, sim["r"], reason))
        except Exception as exc:
            log.exception("update_positions id=%s: %s", r.get("id"), exc)
    return changed


def decide(per_tf, pos, cfg):
    """Keputusan per coin -> (aksi, tf, plan, catatan)."""
    if pos:
        tf = pos.get("timeframe")
        p = per_tf.get(tf)
        if p and p["sell_reason"]:
            return "🔴 SELL", tf, p, p["sell_reason"]
        return "🟡 HOLD", tf, p, "Posisi paper masih aktif"
    valid = [p for p in per_tf.values() if is_valid(p, cfg)]
    if valid:
        b = max(valid, key=lambda p: (p["confidence"], TF_MIN[p["timeframe"]]))
        return "🟢 BUY", b["timeframe"], b, b["label"]
    sells = [p for p in per_tf.values() if p["sell_reason"]]
    if sells:
        p = max(sells, key=lambda p: TF_MIN[p["timeframe"]])
        return "🔴 SELL (jika punya)", p["timeframe"], p, p["sell_reason"]
    if per_tf and all(p["bearish"] for p in per_tf.values()):
        p = max(per_tf.values(), key=lambda p: TF_MIN[p["timeframe"]])
        return "⛔ AVOID", p["timeframe"], p, "Tren turun (close < EMA20 < EMA50)"
    if per_tf:
        p = max(per_tf.values(), key=lambda p: TF_MIN[p["timeframe"]])
        return "⏳ WAIT", p["timeframe"], p, p["reasons"][0]
    return None


# =========================================================
# CHART
# =========================================================
def create_chart(x, symbol, tf, plan=None, buys=()):
    x = x.copy()
    x["er"] = exit_reasons(x)
    d = x.tail(300).reset_index(drop=True)
    fig = make_subplots(rows=4, cols=1, shared_xaxes=True, vertical_spacing=0.03, row_heights=[0.5, 0.15, 0.17, 0.18],
                        subplot_titles=(f"{symbol} {tf}", "Volume USD (terang = RVOL ≥ 1.5x)", "MACD", "StochRSI"))
    fig.add_trace(go.Candlestick(x=d["Time"], open=d["Open"], high=d["High"], low=d["Low"], close=d["Close"],
                                 increasing_line_color="#00ff88", decreasing_line_color="#ff3b5c", name="Price"), 1, 1)
    fig.add_trace(go.Scatter(x=d["Time"], y=d["ema20"], line=dict(color="#00a2ff", width=1.4), name="EMA20"), 1, 1)
    fig.add_trace(go.Scatter(x=d["Time"], y=d["ema50"], line=dict(color="#ffaa00", width=1.4, dash="dash"),
                             name="EMA50"), 1, 1)
    s = d[d["er"] != ""]
    if not s.empty:
        fig.add_trace(go.Scatter(x=s["Time"], y=s["High"] * 1.006, mode="markers", name="SELL",
                                 marker=dict(symbol="triangle-down", size=12, color="#ff3b5c"),
                                 text=s["er"], hoverinfo="text+x"), 1, 1)
    bx = [(t, p) for t, p in buys if t >= d["Time"].iloc[0]]
    if bx:
        fig.add_trace(go.Scatter(x=[b[0] for b in bx], y=[b[1] * 0.994 for b in bx], mode="markers", name="BUY",
                                 marker=dict(symbol="triangle-up", size=12, color="#00ff88")), 1, 1)
    if plan and plan.get("action") == "BUY":
        for y, col, dash, txt in ((plan["entry"], "#00c8ff", "solid", "ENTRY"), (plan["stop_loss"], "#ff3b5c", "solid", "SL"),
                                  (plan["tp1"], "#00ff88", "dot", "TP1"), (plan["tp2"], "#00ff88", "dot", "TP2")):
            fig.add_hline(y=y, line_color=col, line_dash=dash, line_width=1.5, row=1, col=1,
                          annotation_text=f" {txt} {fmt_price(y)}", annotation_position="left",
                          annotation_font=dict(size=10, color=col))
    up = (d["Close"] >= d["Open"]).to_numpy()
    fig.add_trace(go.Bar(x=d["Time"], y=d["VolUSD"], name="Volume",
                         marker=dict(color=np.where(up, "#00ff88", "#ff3b5c"),
                                     opacity=np.where(d["rvol"].fillna(0) >= 1.5, 1.0, 0.35))), 2, 1)
    fig.add_trace(go.Scatter(x=d["Time"], y=d["dif"], line=dict(color="#00a2ff", width=1.3), name="DIF"), 3, 1)
    fig.add_trace(go.Scatter(x=d["Time"], y=d["dea"], line=dict(color="#ff00ff", width=1.3), name="DEA"), 3, 1)
    fig.add_trace(go.Bar(x=d["Time"], y=d["hist"], marker_color=np.where(d["hist"] >= 0, "#00ff88", "#ff3b5c"),
                         opacity=0.5, name="Hist"), 3, 1)
    fig.add_trace(go.Scatter(x=d["Time"], y=d["k"], line=dict(color="#ffaa00", width=1.3), name="K"), 4, 1)
    fig.add_trace(go.Scatter(x=d["Time"], y=d["d"], line=dict(color="#ff00ff", width=1.3, dash="dash"), name="D"), 4, 1)
    fig.add_hline(y=80, line_dash="dash", line_color="red", row=4, col=1)
    fig.add_hline(y=20, line_dash="dash", line_color="green", row=4, col=1)
    fig.update_layout(template="plotly_dark", height=850, hovermode="x unified", dragmode="pan",
                      xaxis_rangeslider_visible=False, paper_bgcolor="#0a0a1a", plot_bgcolor="#0a0a1a",
                      font=dict(color="#94a3b8"), margin=dict(l=10, r=10, t=50, b=10), showlegend=False)
    fig.update_xaxes(gridcolor="rgba(255,255,255,0.03)")
    fig.update_yaxes(gridcolor="rgba(255,255,255,0.03)")
    return fig


def equity_chart(rs, title):
    cum = pd.Series(rs, dtype=float).cumsum()
    fig = go.Figure(go.Scatter(y=cum, mode="lines", line=dict(color="#00ff88", width=2), fill="tozeroy",
                               fillcolor="rgba(0,255,136,0.08)"))
    fig.update_layout(template="plotly_dark", height=300, title=title, paper_bgcolor="#0a0a1a",
                      plot_bgcolor="#0a0a1a", margin=dict(l=10, r=10, t=40, b=10), yaxis_title="Kumulatif R")
    return fig


def render_plan(plan, key):
    c = st.columns(4)
    e = plan["entry"]
    pc = lambda v: f"{(v / e - 1) * 100:+.2f}%"
    c[0].metric("🎯 Entry (market)", fmt_price(e))
    c[1].metric("🛑 Stop Loss", fmt_price(plan["stop_loss"]), pc(plan["stop_loss"]), delta_color="off")
    c[2].metric("🥇 TP1 (jual 50%)", fmt_price(plan["tp1"]), pc(plan["tp1"]), delta_color="off")
    c[3].metric("🥈 TP2 (jual sisa)", fmt_price(plan["tp2"]), pc(plan["tp2"]), delta_color="off")
    c = st.columns(4)
    c[0].metric("📊 Risk/Reward", f"1 : {plan['rr']:.2f}")
    c[1].metric("⭐ Confidence", f"{plan['confidence']}/5")
    c[2].metric("💰 Posisi", f"${plan['position_usd']:.2f}", f"{plan['units']:.6f} unit", delta_color="off")
    c[3].metric("💵 Risiko", f"${plan['max_loss_usd']:.2f}")
    for r in plan["reasons"]:
        st.markdown(f"<div class='reason'>{r}</div>", unsafe_allow_html=True)
    st.caption("🔴 Jual jika SL kena / TP2 tercapai / sinyal SELL (MACD death cross + close<EMA20, "
               "StochRSI balik turun, atau close tembus EMA50).")
    b = st.columns(2)
    if b[0].button("📱 Kirim ke Telegram", key=f"tg_{key}", width="stretch"):
        ok, err = send_telegram(fmt_buy(plan))
        st.success("✅ Terkirim") if ok else st.error(f"❌ {err}")
    if b[1].button("📝 Lacak sebagai paper trade", key=f"trk_{key}", width="stretch"):
        status, _ = insert_signal(plan_to_row(plan, "manual"))
        {"ok": st.success, "dup": st.info}.get(status, st.error)(
            {"ok": "✅ Disimpan & dilacak otomatis", "dup": "Sinyal candle ini sudah tersimpan",
             "nodb": "Supabase belum terhubung"}.get(status, "❌ Gagal simpan (cek tabel/kolom Supabase)"))


# =========================================================
# STATE & SIDEBAR
# =========================================================
if "watchlist" not in st.session_state:
    st.session_state.watchlist = get_watchlist()
for k_, v_ in (("alert_seen", set()), ("scan_ts", 0.0), ("track_ts", 0.0)):
    st.session_state.setdefault(k_, v_)

st.title("🤖 Crypto Signal Pro")
st.caption("Kapan BELI & kapan JUAL · candle closed (tanpa repaint) · volume + likuiditas + tren TF besar · paper trading")

with st.sidebar:
    st.header("⚙️ Settings")
    st.success("☁️ Supabase terhubung") if db_ok() else st.warning("⚠️ Tanpa database: posisi tidak dilacak")

    st.subheader("📋 Watchlist")
    ca, cb = st.columns([3, 1])
    new_coin = ca.text_input("Add Coin", placeholder="BTC", label_visibility="collapsed")
    if cb.button("➕", width="stretch") and new_coin:
        coin = re.sub(r"[^A-Z0-9]", "", new_coin.upper())
        if not coin:
            st.error("❌ Simbol tidak valid")
        elif coin in st.session_state.watchlist:
            st.warning(f"⚠️ {coin} sudah ada")
        elif get_klines(coin, "1h", 500) is None:
            st.error(f"❌ Data {coin} tidak ditemukan")
        elif add_coin(coin):
            st.session_state.watchlist.append(coin)
            st.rerun()
    cols = st.columns(3)
    for idx, coin in enumerate(list(st.session_state.watchlist)):
        if cols[idx % 3].button(f"✕ {coin}", key=f"del_{coin}", width="stretch") and remove_coin(coin):
            st.session_state.watchlist.remove(coin)
            st.rerun()

    st.divider()
    st.subheader("💰 Position Sizing")
    account_balance = st.number_input("Modal ($)", min_value=10.0, value=150.0, step=50.0)
    risk_pct = st.slider("Risk per trade (%)", 0.5, 5.0, 2.0, 0.5)
    st.caption(f"Risiko per trade: **${account_balance * risk_pct / 100:.2f}** (posisi dibatasi ≤ modal)")

    st.divider()
    st.subheader("🧪 Strategi")
    cfg = dict(DEFAULT_CFG)
    scan_tfs = st.multiselect("Timeframe scan", TIMEFRAMES, default=["1h", "4h"]) or ["1h"]
    cfg["min_conf"] = st.slider("Min confidence", 1, 5, DEFAULT_CFG["min_conf"])
    cfg["min_rr"] = st.slider("Min RR (ke TP2)", 1.0, 4.0, DEFAULT_CFG["min_rr"], 0.1)
    cfg["max_sl_pct"] = st.slider("Max jarak SL (%)", 1.0, 15.0, DEFAULT_CFG["max_sl_pct"], 0.5)
    cfg["min_vol"] = st.slider("Min RVOL", 0.1, 2.0, DEFAULT_CFG["min_vol"], 0.1)
    cfg["vol_lookback"] = st.slider("Baseline volume (candle)", 12, 168, DEFAULT_CFG["vol_lookback"], 6)
    cfg["max_hold"] = st.slider("Max hold (candle)", 10, 200, DEFAULT_CFG["max_hold"], 2)
    cfg["use_htf"] = st.toggle("Filter tren TF lebih besar", value=True)
    cfg["fee_pct"] = st.number_input("Fee+slippage round-trip (%)", 0.0, 2.0, DEFAULT_CFG["fee_pct"], 0.05)

    st.divider()
    st.subheader("🔄 Otomatis")
    auto_on = st.toggle("Auto scan", value=False)
    track_on = st.toggle("Auto update posisi (SELL/TP/SL)", value=True)
    refresh = st.slider("Interval (detik)", 30, 300, 60, 10)
    send_tg = st.toggle("Kirim Telegram otomatis", value=True)
    if telegram_configured():
        if st.button("🚀 Test Telegram", width="stretch"):
            ok, err = send_telegram("🤖 <b>Crypto Signal Pro</b> aktif ✅")
            st.success("✅ Terkirim") if ok else st.error(f"❌ {err}")
    else:
        st.warning("Token/chat ID Telegram belum diisi")

if auto_on or track_on:
    st_autorefresh(interval=refresh * 1000, key="app_refresh")

if db_ok() and track_on and time.time() - st.session_state.track_ts >= refresh - 2:
    st.session_state.track_ts = time.time()
    n_upd = update_positions(cfg, send_tg)
    if n_upd:
        st.toast(f"📌 {n_upd} posisi ditutup/diperbarui")


def run_scan(symbols, tfs):
    def one(s):
        try:
            return s, scan_symbol(s, cfg, tfs, account_balance, risk_pct)
        except Exception as e:
            log.warning("scan %s: %s", s, e)
            return s, {}
    with ThreadPoolExecutor(max_workers=6) as ex:
        return dict(ex.map(one, symbols))


tab1, tab2, tab3, tab4 = st.tabs(["🎯 Sinyal Beli/Jual", "📈 Chart", "📋 Posisi & Performa", "🧪 Backtest"])

# ==================== TAB 1: SINYAL ====================
with tab1:
    if st.button("🔍 Scan sekarang") or "scan" not in st.session_state or (
            auto_on and time.time() - st.session_state.scan_ts >= refresh - 2):
        with st.spinner("Scanning watchlist..."):
            st.session_state.scan = run_scan(st.session_state.watchlist[:40], scan_tfs)
            st.session_state.scan_ts = time.time()
            n_alert = process_alerts(st.session_state.scan, cfg, send_tg)
        if n_alert:
            st.toast(f"🔔 {n_alert} sinyal BUY baru")

    scan = {s: v for s, v in st.session_state.scan.items() if s in st.session_state.watchlist}
    pos_by = {r["symbol"]: r for r in get_signals() if r.get("status") == "OPEN"}
    rows, buys = [], []
    for sym, per_tf in scan.items():
        dec = decide(per_tf, pos_by.get(sym), cfg)
        if not dec:
            continue
        aksi, tf, p, note = dec
        pos = pos_by.get(sym)
        src = pos if pos else p
        rows.append({"Coin": sym, "Aksi": aksi, "TF": tf,
                     "Setup": SETUP_SHORT.get(p["setup_type"], "") if (p and not pos) else (pos or {}).get("setup_type", ""),
                     "Conf": f"{p['confidence']}⭐" if (p and aksi.startswith("🟢")) else "",
                     "Harga": fmt_price(p["price"]) if p else "-",
                     "Entry": fmt_price(src["entry"]) if (aksi.startswith(("🟢", "🟡")) or pos) else "-",
                     "SL": fmt_price(src["stop_loss"] if "stop_loss" in src else src["sl"]) if (aksi.startswith(("🟢", "🟡")) or pos) else "-",
                     "TP1": fmt_price(src["tp1"]) if (aksi.startswith(("🟢", "🟡")) or pos) else "-",
                     "TP2": fmt_price(src["tp2"]) if (aksi.startswith(("🟢", "🟡")) or pos) else "-",
                     "RVOL": f"{p['rvol']:.2f}x" if p else "-",
                     "Buy%": f"{p['taker']:.0f}%" if (p and p["taker"] is not None) else "-",
                     "Umur": f"{p['age_min']:.0f}m" if p else "-", "Catatan": note})
        if aksi.startswith("🟢"):
            buys.append((sym, p))
    if rows:
        order = {"🟢": 0, "🔴": 1, "🟡": 2, "⛔": 3, "⏳": 4}
        rows.sort(key=lambda r: order.get(r["Aksi"][0], 9))
        st.caption(f"Scan terakhir: {datetime.fromtimestamp(st.session_state.scan_ts):%H:%M:%S} · "
                   f"TF: {', '.join(scan_tfs)} · sinyal dari candle yang sudah close")
        st.dataframe(pd.DataFrame(rows), width="stretch", hide_index=True)
    else:
        st.info("Belum ada data (cek koneksi / watchlist).")

    if buys:
        st.subheader("🟢 Detail sinyal BELI")
        for sym, p in buys:
            with st.expander(f"{sym} · {p['timeframe']} · {p['label']} · {'⭐' * p['confidence']}", expanded=True):
                render_plan(p, f"{sym}_{p['timeframe']}")

# ==================== TAB 2: CHART ====================
with tab2:
    c1, c2 = st.columns(2)
    ch_coin = c1.selectbox("Coin", st.session_state.watchlist, key="ch_coin")
    ch_tf = c2.selectbox("Timeframe", TIMEFRAMES, index=1, key="ch_tf")
    df = get_klines(ch_coin, ch_tf, 500) if ch_coin else None
    if df is not None and len(df) >= 150:
        x = add_indicators(df, cfg["vol_lookback"])
        htf = htf_live(ch_coin, ch_tf) if cfg["use_htf"] else True
        plan = evaluate(x, ch_coin, ch_tf, cfg, htf, account_balance, risk_pct)
        buys_hist = []
        for r in get_signals():
            if r.get("symbol") == ch_coin and r.get("timeframe") == ch_tf and r.get("candle_time"):
                buys_hist.append((pd.to_datetime(r["candle_time"], utc=True).tz_convert(None), float(r["entry"])))
        st.plotly_chart(create_chart(x, ch_coin, ch_tf, plan, buys_hist), width="stretch")
        if plan:
            m = st.columns(5)
            aksi = "🟢 BUY" if is_valid(plan, cfg) else ("🔴 SELL" if plan["sell_reason"] else "⏳ WAIT")
            m[0].metric("Status", aksi)
            m[1].metric("RSI", f"{plan['rsi']:.1f}")
            m[2].metric("RVOL", f"{plan['rvol']:.2f}x")
            m[3].metric("Buy pressure", f"{plan['taker']:.0f}%" if plan["taker"] is not None else "-")
            m[4].metric("ADX", f"{plan['adx']:.1f}")
            if plan["sell_reason"]:
                st.error(f"🔴 Sinyal JUAL di candle terakhir: {plan['sell_reason']}")
            if plan["action"] == "BUY":
                render_plan(plan, f"chart_{ch_coin}_{ch_tf}")
            else:
                st.warning("⏳ " + plan["reasons"][0])
    else:
        st.error("❌ Data tidak tersedia")

# ==================== TAB 3: POSISI & PERFORMA ====================
with tab3:
    allr = get_signals()
    open_r = [r for r in allr if r.get("status") == "OPEN"]
    closed = [r for r in allr if r.get("status") in CLOSED and r.get("result_r") is not None]
    closed.sort(key=lambda r: r.get("closed_at") or r["timestamp"])
    if st.button("🔄 Update posisi sekarang"):
        st.success(f"{update_positions(cfg, send_tg)} posisi diperbarui")
        st.rerun()
    st.subheader("⏳ Posisi aktif")
    if open_r:
        tbl = []
        for r in sorted(open_r, key=lambda r: r["timestamp"], reverse=True):
            d_ = get_klines(r["symbol"], r["timeframe"] if r.get("timeframe") in TF_MIN else "1h", 100)
            cur = float(d_["Close"].iloc[-1]) if d_ is not None else None
            risk_ = r["entry"] - r["sl"]
            tbl.append({"Waktu (UTC)": str(r["timestamp"])[:16].replace("T", " "), "Coin": r["symbol"],
                        "TF": r.get("timeframe"), "Setup": r.get("signal"), "Entry": fmt_price(r["entry"]),
                        "Harga": fmt_price(cur), "R berjalan": f"{(cur - r['entry']) / risk_:+.2f}R" if cur and risk_ > 0 else "-",
                        "SL": fmt_price(r["sl"]), "TP1": fmt_price(r["tp1"]), "TP2": fmt_price(r["tp2"])})
        st.dataframe(pd.DataFrame(tbl), width="stretch", hide_index=True)
    else:
        st.caption("Tidak ada posisi aktif.")

    s = perf_stats([r["result_r"] for r in closed])
    st.subheader("📊 Performa nyata (paper trade)")
    m = st.columns(5)
    m[0].metric("Trade selesai", s["n"])
    m[1].metric("Win rate", f"{s['win_rate']:.1f}%")
    m[2].metric("Expectancy", f"{s['avg_r']:+.2f}R")
    m[3].metric("Profit factor", fmt_pf(s["pf"]))
    m[4].metric("Max drawdown", f"{s['max_dd']:.2f}R")
    if closed:
        st.plotly_chart(equity_chart([r["result_r"] for r in closed], "Equity curve live (R)"), width="stretch")
        by = (pd.DataFrame(closed).groupby("setup_type")["result_r"].agg(["count", "mean", "sum"])
              .rename(columns={"count": "Trades", "mean": "Avg R", "sum": "Total R"}).round(2))
        st.dataframe(by, width="stretch")
        dfh = pd.DataFrame(allr).drop(columns=["id"], errors="ignore")
        st.download_button("📥 Download riwayat CSV", dfh.to_csv(index=False), mime="text/csv",
                           file_name=f"history_{utcnow():%Y%m%d}.csv")
        if s["n"] < 30:
            st.warning("⚠️ < 30 trade selesai — belum signifikan secara statistik.")

# ==================== TAB 4: BACKTEST ====================
with tab4:
    st.caption("Entry market di open candle setelah sinyal · SL dicek lebih dulu per candle · 50% TP1 lalu SL ke BE · "
               "sinyal SELL ikut dihitung · fee+slippage · tanpa trade tumpang tindih · HTF tanpa lookahead.")
    q = st.columns(5)
    bt_coin = q[0].selectbox("Coin", st.session_state.watchlist, key="bt_coin")
    bt_tf = q[1].selectbox("Timeframe", TIMEFRAMES, index=1, key="bt_tf")
    bt_days = q[2].selectbox("Rentang", [90, 180, 365], index=1, format_func=lambda v: f"{v} hari")
    bt_conf = q[3].slider("Min confidence", 1, 5, cfg["min_conf"], key="bt_conf")
    bt_step = q[4].slider("Step (candle)", 1, 6, 3)
    if st.button("▶️ Jalankan backtest"):
        with st.spinner("Mengambil data historis..."):
            hist = get_history(bt_coin, bt_tf, bt_days)
        if hist is None or len(hist) < 400:
            st.error("Data tidak cukup.")
        else:
            bar = st.progress(0.0, text="Backtesting...")
            bt, s = run_backtest(hist, bt_coin, bt_tf, cfg, bt_conf, bt_step, lambda v: bar.progress(v))
            bar.empty()
            if bt.empty:
                st.warning("Tidak ada sinyal pada sampel ini.")
            else:
                m = st.columns(5)
                m[0].metric("Trade", s["n"])
                m[1].metric("Win rate", f"{s['win_rate']:.1f}%")
                m[2].metric("Expectancy", f"{s['avg_r']:+.2f}R")
                m[3].metric("Profit factor", fmt_pf(s["pf"]))
                m[4].metric("Max DD", f"{s['max_dd']:.2f}R")
                cut = int(len(bt) * 0.7)
                a, b = perf_stats(bt["R"].iloc[:cut]), perf_stats(bt["R"].iloc[cut:])
                st.markdown("**Uji ketahanan** (70% awal vs 30% akhir; jika jauh berbeda, strategi kemungkinan overfit)")
                w = st.columns(2)
                w[0].metric("Periode awal", f"{a['avg_r']:+.2f}R / trade", f"{a['n']} trade · PF {fmt_pf(a['pf'])}", delta_color="off")
                w[1].metric("Periode akhir", f"{b['avg_r']:+.2f}R / trade", f"{b['n']} trade · PF {fmt_pf(b['pf'])}", delta_color="off")
                st.plotly_chart(equity_chart(bt["R"].tolist(), "Equity curve (R)"), width="stretch")
                by = (bt.groupby("Setup")["R"].agg(["count", "mean", "sum"])
                      .rename(columns={"count": "Trades", "mean": "Avg R", "sum": "Total R"}).round(2))
                st.dataframe(by, width="stretch")
                ex = bt.groupby("Status")["R"].agg(["count", "mean"]).round(2)
                st.markdown("**Cara keluar**")
                st.dataframe(ex, width="stretch")
                st.dataframe(bt.sort_values("Date", ascending=False), width="stretch", hide_index=True)
                if s["n"] < 30:
                    st.warning("⚠️ Sampel < 30 trade — hasil belum signifikan.")

st.divider()
st.caption("Binance (fallback Yahoo) · candle closed · ⚠️ Bukan saran finansial. Uji dengan paper trading ≥ 30 trade sebelum memakai uang nyata.")

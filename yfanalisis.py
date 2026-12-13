"""
Crypto Scanner Binance ID PRO
=============================
Sumber data : Binance Spot (USDT untuk analisis, kurs USDT/IDR untuk tampilan Rupiah). Waktu: WIB.
Jalankan    : streamlit run scanner_binance_id_pro.py
Dependensi  : pip install streamlit pandas numpy requests plotly streamlit-autorefresh
              (opsional) supabase python-dotenv

ALUR BARU
  1. RADAR     : scanner menemukan kandidat berpotensi (skor tinggi, belum lari jauh, belum bearish).
  2. PANTAUAN  : kandidat disimpan (manual / auto) beserta harga, skor, dan level stop saat disimpan.
  3. MONITOR   : setiap candle close, status tiap koin dihitung ulang:
                 🟢 BELI  | 🟣 SIAP (dekat trigger) | 🟡 TUNGGU | 🟠 TELAT (jangan kejar) | ⚪ LEMAH | 🔴 BATAL
     Alert Telegram dikirim saat status berubah menjadi BELI atau BATAL (tidak dobel, status tersimpan).

PENYIMPANAN
  - Jika SUPABASE_URL & SUPABASE_KEY ada: tabel `tracked_coins` (SQL di bawah).
  - Jika tidak ada: file tracked_coins.json di sebelah script (di Streamlit Cloud file ini hilang saat restart,
    jadi pakai Supabase untuk penyimpanan permanen).

SQL Supabase (jalankan sekali):
    create table if not exists tracked_coins (
      symbol text primary key, interval text, added_at timestamptz, source text,
      added_price float8, added_score int, added_signal text,
      stop float8, tp1 float8, tp2 float8,
      status text, status_since timestamptz,
      last_score int, last_signal text, last_price float8, last_candle timestamptz,
      history text);
    -- jika memakai anon key, aktifkan RLS dan buat policy sesuai kebutuhan.

Catatan: semua sinyal dari candle yang SUDAH CLOSE (tidak repaint). Skor = rule buatan, bukan jaminan profit.
"""

import html
import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pandas as pd
import plotly.graph_objects as go
import requests
import streamlit as st
from plotly.subplots import make_subplots

try:
    from dotenv import load_dotenv
    load_dotenv()
except Exception:
    pass

try:
    from streamlit_autorefresh import st_autorefresh
except Exception:
    st_autorefresh = None

try:
    from supabase import create_client
except Exception:
    create_client = None

# =========================================================
# CONFIG
# =========================================================
st.set_page_config(page_title="Crypto Scanner Binance ID Pro", page_icon="🇮🇩", layout="wide",
                   initial_sidebar_state="expanded")

WIB = timezone(timedelta(hours=7))

try:
    _v = tuple(int(p) for p in st.__version__.split(".")[:2])
except Exception:
    _v = (0, 0)
WIDE = {"width": "stretch"} if _v >= (1, 50) else {"use_container_width": True}

st.markdown("""
<style>
.stApp { background:#070b14; }
.block-container { padding-top:1.5rem; }
[data-testid="stMetric"] { background:linear-gradient(145deg,#111827,#0b1220);
    border:1px solid #1e293b; border-radius:14px; padding:14px; }
.sig { border-radius:20px; padding:4px 12px; font-weight:700; border:1px solid; }
.signal-strong { color:#00ff88; border-color:#00ff88; background:rgba(0,255,136,.10); }
.signal-buy    { color:#00c8ff; border-color:#00c8ff; background:rgba(0,200,255,.10); }
.signal-early  { color:#a855f7; border-color:#a855f7; background:rgba(168,85,247,.10); }
.signal-wait   { color:#fbbf24; border-color:#fbbf24; background:rgba(251,191,36,.10); }
.signal-avoid  { color:#ff3b5c; border-color:#ff3b5c; background:rgba(255,59,92,.10); }
.stButton > button { border-radius:10px; font-weight:700; }
</style>
""", unsafe_allow_html=True)

# =========================================================
# CONSTANTS
# =========================================================
BASES = ["https://api.binance.com", "https://data-api.binance.vision"]

SKIP_SYMBOLS = {
    "USDT", "USDC", "DAI", "USDE", "FDUSD", "USDS", "TUSD", "USDD", "PYUSD", "GUSD",
    "BUSD", "USDP", "FRAX", "LUSD", "USD1", "EURC", "EURT", "USDT0", "AEUR", "XUSD", "RLUSD", "BFUSD",
    "EUR", "TRY", "BRL", "GBP", "AUD", "ARS", "UAH", "PLN", "RON", "CZK", "MXN", "ZAR", "JPY", "IDR",
    "WBTC", "WETH", "WSTETH", "STETH", "WBETH", "RETH", "CBETH", "WEETH", "CBBTC",
    "SOLVBTC", "LBTC", "WBNB", "BNSOL",
}
LEVERAGED_SUFFIX = ("UP", "DOWN", "BULL", "BEAR")
BPD = {"1d": 1, "4h": 6, "1h": 24}

BUY_SIGNALS = {"🔥 STRONG BREAKOUT", "🟢 BREAKOUT", "🔥 STRONG BUY", "🟢 BUY SETUP", "🟣 SQUEEZE SETUP"}
ALERT_SIGNALS = {"🔥 STRONG BREAKOUT", "🔥 STRONG BUY", "🟢 BREAKOUT", "🟣 SQUEEZE SETUP"}
READY_SIGNALS = BUY_SIGNALS | {"🟣 WATCHLIST", "🟡 WAIT RESISTANCE"}

BADGES = {
    "🔥 STRONG BREAKOUT": "signal-strong", "🔥 STRONG BUY": "signal-strong",
    "🟢 BREAKOUT": "signal-buy", "🟢 BUY SETUP": "signal-buy",
    "🟣 SQUEEZE SETUP": "signal-early", "🟣 WATCHLIST": "signal-early",
    "🟡 WAIT": "signal-wait", "🟡 WAIT RESISTANCE": "signal-wait", "🔴 AVOID": "signal-avoid",
}

# status pantauan
ST_BUY, ST_READY, ST_WAIT = "🟢 BELI", "🟣 SIAP", "🟡 TUNGGU"
ST_LATE, ST_WEAK, ST_INVALID = "🟠 TELAT", "⚪ LEMAH", "🔴 BATAL"
STATUS_ORDER = [ST_BUY, ST_READY, ST_WAIT, ST_LATE, ST_WEAK, ST_INVALID]
MAX_TRACK = 40

TRACK_COLS = ["symbol", "interval", "added_at", "source", "added_price", "added_score", "added_signal",
              "stop", "tp1", "tp2", "status", "status_since", "last_score", "last_signal", "last_price",
              "last_candle", "history"]
TRACK_FILE = Path(__file__).with_name("tracked_coins.json")

st.session_state.setdefault("selected_symbol", "BTC")
st.session_state.setdefault("last_alert", {})
st.session_state.setdefault("auto_blocked", set())


# =========================================================
# HELPERS
# =========================================================
def get_secret(key):
    v = os.getenv(key)
    if v:
        return v.strip()
    try:
        return str(st.secrets.get(key, "")).strip()
    except Exception:
        return ""


def fmt_price(usd, cur, rate):
    if usd is None or pd.isna(usd):
        return "-"
    if cur == "IDR":
        v = usd * rate
        if v >= 100:
            return f"Rp{v:,.0f}"
        if v >= 1:
            return f"Rp{v:,.2f}"
        return f"Rp{v:,.4f}"
    v = usd
    if v >= 100:
        return f"${v:,.2f}"
    if v >= 1:
        return f"${v:,.3f}"
    if v >= 0.01:
        return f"${v:,.4f}"
    return f"${v:,.8f}"


def fmt_idr(v):
    return f"Rp{v:,.0f}"


def now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def norm_t(s):
    """Normalisasi timestamp (DB mengembalikan +00:00, kita simpan Z) agar perbandingan konsisten."""
    if not s:
        return ""
    try:
        return pd.to_datetime(s, utc=True).strftime("%Y-%m-%dT%H:%M:%SZ")
    except Exception:
        return str(s)


def naive_utc(s):
    try:
        return pd.to_datetime(s, utc=True).tz_convert(None)
    except Exception:
        return None


def _num(v):
    try:
        return None if v is None or not np.isfinite(float(v)) else float(v)
    except Exception:
        return None


@st.cache_resource
def _store():
    # cache + lock global yang bertahan antar-rerun (dipakai di thread)
    return {}, threading.Lock()


_CACHE, _LOCK = _store()


def tcached(key, ttl, fn):
    now = time.time()
    with _LOCK:
        hit = _CACHE.get(key)
        if hit and now - hit[0] < ttl:
            return hit[1]
    val = fn()
    with _LOCK:
        if len(_CACHE) > 400:
            _CACHE.clear()
        _CACHE[key] = (now, val)
    return val


# =========================================================
# BINANCE HTTP
# =========================================================
SESSION = requests.Session()
SESSION.headers.update({"User-Agent": "crypto-scanner-id/2.0"})


def bget(path, params=None, timeout=15):
    last = "unknown error"
    for base in BASES:
        for attempt in range(2):
            try:
                r = SESSION.get(base + path, params=params, timeout=timeout)
                if r.status_code == 200:
                    return r.json()
                last = f"{base}{path} -> HTTP {r.status_code}"
                if r.status_code in (418, 429):
                    time.sleep(1.0 + attempt)
                    continue
                break
            except Exception as e:
                last = f"{base}{path} -> {e}"
                break
    raise RuntimeError(last)


@st.cache_data(ttl=600, show_spinner=False)
def get_usdt_idr():
    try:
        d = bget("/api/v3/ticker/price", {"symbol": "USDTIDR"}, timeout=10)
        return float(d["price"]), "Binance USDT/IDR"
    except Exception:
        pass
    try:
        r = requests.get("https://api.exchangerate-api.com/v4/latest/USD", timeout=10)
        if r.ok:
            return float(r.json()["rates"]["IDR"]), "exchangerate-api"
    except Exception:
        pass
    return 16000.0, "fallback (perkiraan, cek manual)"


@st.cache_data(ttl=3600, show_spinner=False)
def load_exchange_info():
    d = bget("/api/v3/exchangeInfo", timeout=40)
    usdt, idr = set(), set()
    for s in d["symbols"]:
        if s.get("status") != "TRADING":
            continue
        if s["quoteAsset"] == "USDT":
            usdt.add(s["baseAsset"])
        elif s["quoteAsset"] == "IDR":
            idr.add(s["baseAsset"])
    return usdt, idr


@st.cache_data(ttl=120, show_spinner=False)
def load_tickers():
    return bget("/api/v3/ticker/24hr", timeout=30)


@st.cache_data(ttl=300, show_spinner=False)
def load_universe(limit, min_quote_vol, only_idr):
    trading_usdt, idr_pairs = load_exchange_info()
    out = []
    for t in load_tickers():
        s = t["symbol"]
        if not s.endswith("USDT"):
            continue
        base = s[:-4]
        if base in SKIP_SYMBOLS or base.endswith(LEVERAGED_SUFFIX) or base not in trading_usdt:
            continue
        if only_idr and base not in idr_pairs:
            continue
        qv, price = float(t["quoteVolume"]), float(t["lastPrice"])
        if qv < min_quote_vol or price <= 0:
            continue
        out.append({"symbol": base, "price": price, "chg24": float(t["priceChangePercent"]),
                    "qvol": qv, "has_idr": base in idr_pairs})
    out.sort(key=lambda c: c["qvol"], reverse=True)
    for i, c in enumerate(out[:limit], 1):
        c["vol_rank"] = i
    return out[:limit]


@st.cache_data(ttl=3600, show_spinner=False)
def load_tokenomics():
    r = requests.get("https://api.coingecko.com/api/v3/coins/markets",
                     params={"vs_currency": "usd", "order": "market_cap_desc", "per_page": 250, "page": 1},
                     timeout=20)
    r.raise_for_status()
    out = {}
    for c in r.json():
        out.setdefault(c["symbol"].upper(), c)
    return out


@st.cache_data(ttl=120, show_spinner=False)
def load_movers(window, min_quote_vol, only_idr):
    trading_usdt, idr_pairs = load_exchange_info()
    rows = []
    for t in load_tickers():
        sym = t["symbol"]
        if not sym.endswith("USDT"):
            continue
        base = sym[:-4]
        if base in SKIP_SYMBOLS or base.endswith(LEVERAGED_SUFFIX) or base not in trading_usdt:
            continue
        if only_idr and base not in idr_pairs:
            continue
        qv, price = float(t["quoteVolume"]), float(t["lastPrice"])
        if qv < min_quote_vol or price <= 0:
            continue
        rows.append({"symbol": base, "price": price, "qvol": qv, "chg": float(t["priceChangePercent"])})
    rows.sort(key=lambda r: r["qvol"], reverse=True)
    if window != "24h":
        rows = rows[:150]
        for i in range(0, len(rows), 50):
            chunk = rows[i:i + 50]
            syms = json.dumps([c["symbol"] + "USDT" for c in chunk], separators=(",", ":"))
            data = bget("/api/v3/ticker", {"symbols": syms, "windowSize": window}, timeout=20)
            m = {d["symbol"]: d for d in data}
            for c in chunk:
                d = m.get(c["symbol"] + "USDT")
                c["chg"] = float(d["priceChangePercent"]) if d else np.nan
        rows = [r for r in rows if pd.notna(r["chg"])]
    return pd.DataFrame(rows)


@st.cache_data(ttl=120, show_spinner=False)
def load_funding():
    r = requests.get("https://fapi.binance.com/fapi/v1/premiumIndex", timeout=10)
    r.raise_for_status()
    out = {}
    for d in r.json():
        sym = d["symbol"]
        if sym.endswith("USDT") and d.get("lastFundingRate") not in (None, ""):
            out[sym[:-4]] = float(d["lastFundingRate"]) * 100
    return out


@st.cache_data(ttl=3600, show_spinner=False)
def load_fear_greed():
    r = requests.get("https://api.alternative.me/fng/?limit=1", timeout=10)
    r.raise_for_status()
    d = r.json()["data"][0]
    return int(d["value"]), d["value_classification"]


def fetch_klines(symbol, interval, min_len=260):
    limit = 600 if interval == "1d" else 1000
    try:
        k = bget("/api/v3/klines", {"symbol": f"{symbol}USDT", "interval": interval, "limit": limit}, timeout=15)
        if not k:
            return None
        df = pd.DataFrame(k, columns=[
            "open_time", "Open", "High", "Low", "Close", "Volume", "close_time",
            "QuoteVol", "Trades", "TakerBuyBase", "TakerBuyQuote", "Ignore"])
        close_time = df["close_time"].astype("int64")
        df.index = pd.to_datetime(df["open_time"].astype("int64"), unit="ms")
        df = df[["Open", "High", "Low", "Close", "Volume", "QuoteVol", "TakerBuyBase"]].astype(float)
        if close_time.iloc[-1] > int(time.time() * 1000):   # buang candle berjalan
            df = df.iloc[:-1]
        df = df[df["Volume"] > 0]
        return df if len(df) >= min_len else None
    except Exception:
        return None


# =========================================================
# INDIKATOR
# =========================================================
def calculate_rsi(close, period=14):
    delta = close.diff()
    ag = delta.clip(lower=0).ewm(alpha=1 / period, min_periods=period, adjust=False).mean()
    al = (-delta.clip(upper=0)).ewm(alpha=1 / period, min_periods=period, adjust=False).mean()
    rsi = 100 - 100 / (1 + ag / al.replace(0, np.nan))
    return rsi.where(al != 0, 100.0)


def add_indicators(df, lookback=20, btc_close=None, bpd=1):
    x = df.copy()
    c = x["Close"]
    for n in (9, 21, 50, 200):
        x[f"EMA{n}"] = c.ewm(span=n, adjust=False).mean()
    x["RSI"] = calculate_rsi(c)
    ema12, ema26 = c.ewm(span=12, adjust=False).mean(), c.ewm(span=26, adjust=False).mean()
    x["MACD"] = ema12 - ema26
    x["MACD_Signal"] = x["MACD"].ewm(span=9, adjust=False).mean()
    x["MACD_Hist"] = x["MACD"] - x["MACD_Signal"]
    x["MACD_Hist_Up"] = (x["MACD_Hist"] > x["MACD_Hist"].shift(1)).fillna(False)

    prev = c.shift(1)
    tr = pd.concat([x["High"] - x["Low"], (x["High"] - prev).abs(), (x["Low"] - prev).abs()], axis=1).max(axis=1)
    x["ATR"] = tr.ewm(span=14, adjust=False).mean()

    avg = x["Volume"].shift(1).rolling(20).mean()
    x["RVOL"] = np.clip(np.where(avg > 0, x["Volume"] / avg, 1.0), 0, 10)
    x["HighVolDays"] = (x["RVOL"] > 1.3).astype(float).rolling(10).sum()
    x["TakerBuy10"] = x["TakerBuyBase"].rolling(10).sum() / x["Volume"].rolling(10).sum()

    x["Resistance"] = x["High"].shift(1).rolling(lookback).max()
    x["Support"] = x["Low"].shift(1).rolling(lookback).min()

    x["ROC_S"] = c.pct_change(7 * bpd) * 100
    x["ROC_L"] = c.pct_change(20 * bpd) * 100

    atr_pct = x["ATR"] / c * 100
    x["ATR_Rank"] = atr_pct.rolling(100).rank(pct=True)
    x["SqueezeRecent"] = (x["ATR_Rank"] < 0.25).astype(float).rolling(10).max().fillna(0).astype(bool)

    cross = ((c > x["EMA50"]) & (prev <= x["EMA50"].shift(1))).astype(float)
    x["CrossedEMA50"] = cross.rolling(10).max().fillna(0).astype(bool)
    x["EMA21_Rising"] = (x["EMA21"].diff(5) > 0).fillna(False)

    if btc_close is not None:
        btc = btc_close.reindex(x.index).ffill()
        ratio = c / btc
        x["RS_ROC"] = (ratio / ratio.shift(20 * bpd) - 1) * 100
        x["RS_Above"] = (ratio > ratio.ewm(span=21, adjust=False).mean()).fillna(False)
    else:
        x["RS_ROC"] = 0.0
        x["RS_Above"] = False
    return x


# =========================================================
# STRUKTUR & LEVEL
# =========================================================
def get_pivots(df, left=3, right=3):
    h, l = df["High"], df["Low"]
    w = left + right + 1
    return ((h == h.rolling(w, center=True).max()).fillna(False),
            (l == l.rolling(w, center=True).min()).fillna(False))


def get_structure(df):
    if len(df) < 30:
        return "N/A"
    ph, pl = get_pivots(df)
    hs, ls = df.loc[ph, "High"].tail(3).tolist(), df.loc[pl, "Low"].tail(3).tolist()
    if len(hs) < 2 or len(ls) < 2:
        return "Mixed"
    if hs[-1] > hs[-2] and ls[-1] > ls[-2]:
        return "HH/HL Bullish"
    if hs[-1] < hs[-2] and ls[-1] < ls[-2]:
        return "LH/LL Bearish"
    return "Mixed"


def get_pivot_sr(df):
    ph, pl = get_pivots(df)
    price = float(df["Close"].iloc[-1])
    rs = sorted({float(v) for v in df.loc[ph, "High"] if v > price})
    ss = sorted({float(v) for v in df.loc[pl, "Low"] if v < price}, reverse=True)
    return (ss[0] if ss else np.nan), (rs[0] if rs else np.nan)


def fibonacci_levels(df, window=100):
    r = df.tail(window)
    hi, lo = r["High"].max(), r["Low"].min()
    d = hi - lo
    if d <= 0:
        return {}
    return {k: hi - d * k for k in (0.236, 0.382, 0.5, 0.618, 0.786)}


# =========================================================
# TOKENOMICS
# =========================================================
def tokenomics_penalty(cg_coin):
    if not cg_coin:
        return 0, ["Tokenomics N/A"], {}
    mc = cg_coin.get("market_cap") or 0
    fdv = cg_coin.get("fully_diluted_valuation") or 0
    circ = cg_coin.get("circulating_supply") or 0
    total = cg_coin.get("max_supply") or cg_coin.get("total_supply") or 0
    pen, notes = 0, []
    ratio = fdv / mc if mc > 0 and fdv > 0 else None
    pct = circ / total if total > 0 and circ > 0 else None
    if ratio is not None:
        if ratio > 3:
            pen += 8; notes.append(f"FDV/MCap tinggi ({ratio:.1f}x)")
        elif ratio > 2:
            pen += 4; notes.append(f"FDV/MCap {ratio:.1f}x")
    if pct is not None and pct < 0.4:
        pen += 6; notes.append(f"Hanya {pct:.0%} supply beredar")
    info = {"CG Rank": cg_coin.get("market_cap_rank"), "Market Cap": mc, "FDV/MCap": ratio,
            "Circ %": pct * 100 if pct is not None else np.nan}
    return pen, notes, info


# =========================================================
# SCORING
# =========================================================
def make_row(r, structure, pres, psup):
    def g(k, d=np.nan):
        v = r[k]
        return float(v) if pd.notna(v) else d
    return {
        "Close": g("Close"), "EMA9": g("EMA9"), "EMA21": g("EMA21"), "EMA50": g("EMA50"), "EMA200": g("EMA200"),
        "RSI": g("RSI", 50.0), "MACD": g("MACD", 0.0), "MACD_Signal": g("MACD_Signal", 0.0),
        "MACD_Hist_Up": bool(r["MACD_Hist_Up"]), "ATR": g("ATR"), "RVOL": g("RVOL", 1.0),
        "Resistance": g("Resistance"), "Support": g("Support"), "PivotRes": pres, "PivotSup": psup,
        "ROC_S": g("ROC_S", 0.0), "ROC_L": g("ROC_L", 0.0), "RS_ROC": g("RS_ROC", 0.0),
        "RS_Above": bool(r["RS_Above"]), "HighVolDays": g("HighVolDays", 0.0),
        "TakerBuy10": g("TakerBuy10", 0.5), "ATR_Rank": g("ATR_Rank", 0.5),
        "SqueezeRecent": bool(r["SqueezeRecent"]), "CrossedEMA50": bool(r["CrossedEMA50"]),
        "EMA21_Rising": bool(r["EMA21_Rising"]), "Structure": structure,
    }


def score_setup(r, min_rvol=1.5, tok_penalty=0):
    s, why = 0, []
    p = r["Close"]
    e9, e21, e50, e200 = r["EMA9"], r["EMA21"], r["EMA50"], r["EMA200"]
    rsi, rvol, res = r["RSI"], r["RVOL"], r["Resistance"]

    rs = r["RS_ROC"]
    if rs > 10:
        s += 14; why.append(f"Outperform BTC {rs:+.1f}% (20D)")
    elif rs > 5:
        s += 10; why.append(f"Outperform BTC {rs:+.1f}% (20D)")
    elif rs > 0:
        s += 5
    if r["RS_Above"]:
        s += 6; why.append("Rasio vs BTC di atas EMA21")

    hv = r["HighVolDays"]
    if hv >= 5:
        s += 8; why.append(f"Volume tinggi konsisten ({int(hv)}/10 candle)")
    elif hv >= 3:
        s += 5; why.append(f"Volume tinggi berulang ({int(hv)}/10 candle)")
    elif hv >= 2:
        s += 2
    if rvol >= 3:
        s += 6; why.append("RVOL ekstrem")
    elif rvol >= 2:
        s += 5; why.append("RVOL kuat")
    elif rvol >= min_rvol:
        s += 4; why.append("RVOL konfirmasi")
    elif rvol >= 1.2:
        s += 2
    tb = r["TakerBuy10"]
    if tb > 0.53:
        s += 6; why.append(f"Taker buy dominan ({tb:.0%})")
    elif tb > 0.51:
        s += 3

    if p > e9 > e21 > e50:
        s += 8; why.append("EMA bullish alignment")
    elif p > e21 > e50:
        s += 6; why.append("EMA bullish")
    elif p > e50:
        s += 3
    if r["CrossedEMA50"] and r["EMA21_Rising"]:
        s += 6; why.append("Baru merebut EMA50, EMA21 naik (reversal awal)")
    elif r["EMA21_Rising"] and p > e50:
        s += 2
    if p > e200:
        s += 3; why.append("Di atas EMA200")
    if r["Structure"] == "HH/HL Bullish":
        s += 3; why.append("Struktur HH/HL")
    elif r["Structure"] == "LH/LL Bearish":
        s -= 4

    breakout = near = False
    vol_ok = rvol >= min_rvol
    if pd.notna(res) and res > 0:
        if p > res:
            breakout = True
            if vol_ok:
                s += 16; why.append("Breakout terkonfirmasi volume")
            else:
                s += 8; why.append("Breakout tanpa volume kuat")
        elif p >= res * 0.97:
            near = True
            s += 8; why.append("Dekat resistance (<3%)")
    if r["SqueezeRecent"] and (breakout or near):
        s += 4; why.append("Setelah volatilitas menyempit (squeeze)")

    if 50 <= rsi <= 68:
        s += 5; why.append("RSI sehat")
    elif 40 <= rsi < 50:
        s += 2
    elif rsi > 75:
        s -= 5; why.append("RSI overextended")
    elif rsi < 30:
        s += 2
    if r["MACD"] > r["MACD_Signal"]:
        s += 3
        if r["MACD_Hist_Up"]:
            s += 2
        why.append("MACD bullish")
    else:
        s -= 2

    if r["ROC_S"] > 25:
        s -= 8; why.append("Sudah naik >25% dalam 7D (risiko telat masuk)")
    if rsi > 78:
        s -= 4
    if tok_penalty:
        s -= tok_penalty

    score = int(max(0, min(100, round(s))))

    if p > e9 > e21 > e50:
        trend = "🟢 Strong Bullish"
    elif p > e21 > e50:
        trend = "🟢 Bullish"
    elif p > e50:
        trend = "🟡 Recovering"
    else:
        trend = "🔴 Bearish"

    if breakout and vol_ok and score >= 75:
        signal = "🔥 STRONG BREAKOUT"
    elif breakout and vol_ok:
        signal = "🟢 BREAKOUT"
    elif near and r["SqueezeRecent"] and score >= 65:
        signal = "🟣 SQUEEZE SETUP"
    elif score >= 75:
        signal = "🔥 STRONG BUY"
    elif score >= 70:
        signal = "🟢 BUY SETUP"
    elif score >= 55:
        signal = "🟣 WATCHLIST"
    elif score >= 40:
        signal = "🟡 WAIT"
    else:
        signal = "🔴 AVOID"

    if p < e200 and signal in ("🔥 STRONG BUY", "🟢 BUY SETUP", "🟣 SQUEEZE SETUP"):
        signal = "🟣 WATCHLIST"

    atr = r["ATR"]
    if pd.isna(atr) or atr <= 0:
        atr = p * 0.02
    entry = p
    stop = (res - atr * 0.8) if breakout else (min(p - atr * 1.5, e21 * 0.985) if e21 > 0 else p - atr * 1.5)
    risk = max(entry - stop, p * 0.005)
    stop = entry - risk
    tp1, tp2, tp3 = entry + risk * 1.5, entry + risk * 2.5, entry + risk * 4.0

    pres = r["PivotRes"]
    target = pres if pd.notna(pres) and pres > entry else tp2
    rr = (target - entry) / risk if risk > 0 else 0.0

    if (not breakout) and pd.notna(pres) and (pres - p) / p * 100 < 2 and signal in (
            "🔥 STRONG BUY", "🟢 BUY SETUP", "🟣 SQUEEZE SETUP"):
        signal = "🟡 WAIT RESISTANCE"

    return {
        "Score": score, "Signal": signal, "Trend": trend,
        "Breakout": "🔥 YES" if breakout else "⚠️ NEAR" if near else "NO",
        "Squeeze": "✅" if r["SqueezeRecent"] else "-",
        "Entry": float(entry), "Stop Loss": float(stop), "TP1": float(tp1), "TP2": float(tp2), "TP3": float(tp3),
        "Stop %": float(risk / entry * 100), "Risk/Reward": float(rr), "Reasons": why,
    }


# =========================================================
# ANALISIS 1 COIN
# =========================================================
def analyze_coin(t, interval, lookback, min_rvol, btc_close, bpd, cg):
    sym = t["symbol"]
    h = fetch_klines(sym, interval)
    if h is None:
        return None
    x = add_indicators(h, lookback, btc_close, bpd)
    last = x.iloc[-1]
    if last[["EMA200", "RSI", "ATR", "Resistance"]].isna().any():
        return None

    w = x.tail(150)
    structure = get_structure(w)
    psup, pres = get_pivot_sr(w)
    tok_pen, tok_notes, tok_info = tokenomics_penalty(cg.get(sym)) if cg else (0, [], {})
    row = make_row(last, structure, pres, psup)
    setup = score_setup(row, min_rvol, tok_pen)
    if tok_notes and tok_notes != ["Tokenomics N/A"]:
        setup["Reasons"] = setup["Reasons"] + [f"⚠️ {n}" for n in tok_notes]

    candle_open = x.index[-1].to_pydatetime().replace(tzinfo=timezone.utc)
    candle_close = candle_open + (timedelta(days=1) if interval == "1d" else timedelta(hours=4 if interval == "4h" else 1))

    out = {
        "Symbol": sym, "Vol Rank": t["vol_rank"], "Price USD": float(last["Close"]), "Live USD": t["price"],
        "24H %": t["chg24"], "7D %": row["ROC_S"], "RS vs BTC %": row["RS_ROC"],
        "Volume 24H USDT": t["qvol"], "Pair IDR": "✅" if t["has_idr"] else "-",
        "RSI": row["RSI"], "RVOL": row["RVOL"], "Taker Buy 10": row["TakerBuy10"], "ATR Rank": row["ATR_Rank"],
        "Resistance": row["Resistance"], "Support": row["Support"], "Pivot Res": pres, "Pivot Sup": psup,
        "Structure": structure, "Candle Close": candle_close.astimezone(WIB),
        "Tokenomics": ", ".join(tok_notes) if tok_notes else "OK", "History": x,
    }
    out.update(tok_info)
    out.update(setup)
    return out


@st.cache_data(ttl=300, show_spinner=False)
def run_scan(interval, limit, min_qv, only_idr, lookback, min_rvol, use_tok):
    bpd = BPD[interval]
    try:
        uni = load_universe(limit, min_qv, only_idr)
    except Exception as e:
        return pd.DataFrame(), 0, 0, f"Gagal mengambil daftar koin Binance: {e}"
    if not uni:
        return pd.DataFrame(), 0, 0, "Tidak ada koin yang lolos filter volume."

    btc = fetch_klines("BTC", interval)
    btc_close = btc["Close"] if btc is not None else None
    cg = {}
    if use_tok:
        try:
            cg = load_tokenomics()
        except Exception:
            cg = {}

    results, failed = [], 0
    with ThreadPoolExecutor(max_workers=6) as ex:
        futs = [ex.submit(analyze_coin, t, interval, lookback, min_rvol, btc_close, bpd, cg) for t in uni]
        for f in as_completed(futs):
            try:
                r = f.result()
            except Exception:
                r = None
            if r is None:
                failed += 1
            else:
                results.append(r)
    if not results:
        return pd.DataFrame(), failed, len(uni), "Tidak ada data candle yang berhasil dianalisis."

    df = pd.DataFrame(results).sort_values(["Score", "RVOL"], ascending=[False, False]).reset_index(drop=True)
    df["Scanner Rank"] = df.index + 1
    err = "" if btc_close is not None else "Data BTC gagal diambil: relative strength dianggap 0."
    return df, failed, len(uni), err


# =========================================================
# BACKTEST
# =========================================================
def backtest_series(x, horizon, target_pct, stop_pct, min_score, min_rvol, cost_pct, bpd):
    warmup = max(250, 20 * bpd + 30)
    rows, n, i = [], len(x), warmup
    while i < n - horizon - 1:
        r = x.iloc[i]
        if pd.isna(r["EMA200"]) or pd.isna(r["ATR"]) or pd.isna(r["Resistance"]):
            i += 1
            continue
        w = x.iloc[max(0, i - 149): i + 1]
        psup, pres = get_pivot_sr(w)
        setup = score_setup(make_row(r, get_structure(w), pres, psup), min_rvol, 0)
        if setup["Score"] < min_score or setup["Signal"] not in BUY_SIGNALS:
            i += 1
            continue
        f = x.iloc[i + 1: i + 1 + horizon]
        entry = float(x["Open"].iloc[i + 1])
        tp, sl = entry * (1 + target_pct / 100), entry * (1 - stop_pct / 100)
        hit_t, hit_s = bool((f["High"] >= tp).any()), bool((f["Low"] <= sl).any())
        if hit_t and hit_s:
            outcome, ret = "LOSS", -stop_pct
        elif hit_t:
            outcome, ret = "WIN", target_pct
        elif hit_s:
            outcome, ret = "LOSS", -stop_pct
        else:
            outcome, ret = "TIMEOUT", (float(f["Close"].iloc[-1]) / entry - 1) * 100
        rows.append({
            "Date (WIB)": x.index[i].tz_localize("UTC").astimezone(WIB).strftime("%Y-%m-%d %H:%M"),
            "Signal": setup["Signal"], "Score": setup["Score"], "Entry": entry, "Outcome": outcome,
            "Net %": ret - cost_pct, "Max Gain %": (float(f["High"].max()) / entry - 1) * 100,
            "Max DD %": (float(f["Low"].min()) / entry - 1) * 100})
        i += horizon
    return pd.DataFrame(rows)


def bt_stats(bt):
    if bt.empty:
        return {}
    net = bt["Net %"]
    gains, losses = net[net > 0].sum(), -net[net < 0].sum()
    return {"trades": len(bt), "wins": int((bt["Outcome"] == "WIN").sum()),
            "timeouts": int((bt["Outcome"] == "TIMEOUT").sum()),
            "win_rate": float((bt["Outcome"] == "WIN").mean() * 100), "avg_net": float(net.mean()),
            "profit_factor": float(gains / losses) if losses > 0 else float("inf"), "total_net": float(net.sum())}


# =========================================================
# TELEGRAM
# =========================================================
def send_telegram(token, chat_id, text):
    if not token or not chat_id:
        return False
    try:
        r = requests.post(f"https://api.telegram.org/bot{token}/sendMessage",
                          json={"chat_id": chat_id, "text": text[:4000], "parse_mode": "HTML"}, timeout=10)
        return r.ok
    except Exception:
        return False


def telegram_message(row, rate):
    e = html.escape
    return (
        f"🚀 <b>SCANNER BINANCE ID</b>\n\n<b>{e(row['Symbol'])}/USDT</b>\nSinyal: {e(row['Signal'])}\n"
        f"Skor: <b>{row['Score']}/100</b>\n\n"
        f"Harga: {fmt_price(row['Price USD'], 'USD', rate)} ({fmt_price(row['Price USD'], 'IDR', rate)})\n"
        f"24H: {row['24H %']:+.2f}% | 7D: {row['7D %']:+.2f}%\nRS vs BTC (20D): {row['RS vs BTC %']:+.1f}%\n"
        f"RSI: {row['RSI']:.1f} | RVOL: {row['RVOL']:.2f}x\nBreakout: {e(row['Breakout'])} | Squeeze: {e(row['Squeeze'])}\n\n"
        f"Entry: {fmt_price(row['Entry'], 'USD', rate)}\nSL: {fmt_price(row['Stop Loss'], 'USD', rate)} (-{row['Stop %']:.1f}%)\n"
        f"TP1: {fmt_price(row['TP1'], 'USD', rate)}\nTP2: {fmt_price(row['TP2'], 'USD', rate)}\n"
        f"R:R: {row['Risk/Reward']:.2f}\n\nCandle close: {row['Candle Close'].strftime('%Y-%m-%d %H:%M')} WIB")


def tracked_message(sym, tr, a, m, rate):
    e = html.escape
    head = "🟢 <b>PANTAUAN → SIAP BELI</b>" if m["status"] == ST_BUY else "🔴 <b>PANTAUAN → BATAL</b>"
    t = (f"{head}\n<b>{e(sym)}/USDT</b> · {e(tr.get('interval', ''))}\n"
         f"Sinyal: {e(a['Signal'])} · skor <b>{a['Score']}</b> (saat disimpan {tr.get('added_score')})\n"
         f"Harga: {fmt_price(a['Live USD'], 'USD', rate)} ({m['gain']:+.1f}% sejak disimpan)\n"
         f"Alasan: {e(m['reason'])}\n")
    if m["status"] == ST_BUY:
        t += (f"\nEntry: {fmt_price(a['Entry'], 'USD', rate)}\nSL: {fmt_price(a['Stop Loss'], 'USD', rate)} "
              f"(-{a['Stop %']:.1f}%)\nTP1: {fmt_price(a['TP1'], 'USD', rate)}\nTP2: {fmt_price(a['TP2'], 'USD', rate)}\n"
              f"R:R {a['Risk/Reward']:.2f}\n")
    return t + f"\nCandle close: {a['Candle Close'].strftime('%Y-%m-%d %H:%M')} WIB\n<i>Bukan saran finansial.</i>"


# =========================================================
# PENYIMPANAN PANTAUAN (Supabase / file JSON)
# =========================================================
@st.cache_resource
def _sb_client(url, key):
    return create_client(url, key)   # exception tidak ikut ter-cache


def get_sb():
    if create_client is None:
        return None
    url, key = get_secret("SUPABASE_URL"), get_secret("SUPABASE_KEY")
    if not url or not key:
        try:
            url, key = st.secrets["supabase"]["url"], st.secrets["supabase"]["key"]
        except Exception:
            return None
    try:
        return _sb_client(url, key)
    except Exception:
        return None


def _row_in(r):
    r = dict(r)
    h = r.get("history")
    if isinstance(h, str):
        try:
            r["history"] = json.loads(h)
        except Exception:
            r["history"] = []
    elif not h:
        r["history"] = []
    return r


def _row_out(r):
    o = {k: r.get(k) for k in TRACK_COLS}
    for k in ("added_price", "stop", "tp1", "tp2", "last_price"):
        o[k] = _num(o[k])
    for k in ("added_score", "last_score"):
        o[k] = None if o[k] is None else int(o[k])
    o["history"] = json.dumps(r.get("history") or [], ensure_ascii=False)
    for k in ("added_at", "status_since", "last_candle"):
        o[k] = o[k] or None
    return o


def load_tracked():
    if st.session_state.get("store_mode") == "supabase":
        try:
            res = get_sb().table("tracked_coins").select("*").execute()
            return {r["symbol"]: _row_in(r) for r in (res.data or [])}
        except Exception as e:
            st.session_state.store_err = str(e)
    try:
        if TRACK_FILE.exists():
            return {r["symbol"]: _row_in(r) for r in json.loads(TRACK_FILE.read_text(encoding="utf-8"))}
    except Exception as e:
        st.session_state.store_err = str(e)
    return {}


def init_store():
    mode, sb = "file", get_sb()
    if sb is not None:
        try:
            sb.table("tracked_coins").select("symbol").limit(1).execute()
            mode = "supabase"
        except Exception as e:
            st.session_state.store_err = f"Tabel tracked_coins belum ada / akses ditolak: {e}"
    st.session_state.store_mode = mode
    st.session_state.tracked = load_tracked()


def persist(sym):
    tracked = st.session_state.tracked
    if st.session_state.store_mode == "supabase":
        try:
            tb = get_sb().table("tracked_coins")
            if sym in tracked:
                tb.upsert(_row_out(tracked[sym]), on_conflict="symbol").execute()
            else:
                tb.delete().eq("symbol", sym).execute()
            return
        except Exception as e:
            st.session_state.store_err = str(e)
    try:
        TRACK_FILE.write_text(json.dumps([_row_out(r) for r in tracked.values()], ensure_ascii=False, indent=1),
                              encoding="utf-8")
    except Exception as e:
        st.session_state.store_err = str(e)


def add_tracked(a, interval, source="manual"):
    """a = baris scanner / hasil analyze_coin. Menyimpan kondisi saat ini sebagai titik awal pemantauan."""
    sym = a["Symbol"]
    st.session_state.tracked[sym] = {
        "symbol": sym, "interval": interval, "added_at": now_iso(), "source": source,
        "added_price": _num(a["Live USD"]), "added_score": int(a["Score"]), "added_signal": a["Signal"],
        "stop": _num(a["Stop Loss"]), "tp1": _num(a["TP1"]), "tp2": _num(a["TP2"]),
        "status": None, "status_since": None, "last_score": None, "last_signal": None,
        "last_price": None, "last_candle": None, "history": [],
    }
    persist(sym)


def remove_tracked(sym, block=True):
    st.session_state.tracked.pop(sym, None)
    if block:
        st.session_state.auto_blocked.add(sym)
    persist(sym)


# =========================================================
# MONITORING PANTAUAN
# =========================================================
def candidate_mask(d, min_score):
    """Kandidat berpotensi: skor tinggi, sinyal siap/beli, tidak bearish, belum lari jauh, stop wajar."""
    return ((d["Score"] >= min_score) & d["Signal"].isin(READY_SIGNALS) & (d["Trend"] != "🔴 Bearish")
            & (d["7D %"] <= 25) & (d["RSI"] <= 75) & (d["Stop %"] <= 12))


def since_stats(a, tr):
    """Perkembangan sejak koin disimpan: candle sejak itu, % sekarang, max naik, max turun."""
    live = float(a["Live USD"])
    ap = tr.get("added_price") or live
    t0 = naive_utc(tr.get("added_at"))
    hist = a["History"]
    s = hist[hist.index >= t0] if t0 is not None else hist.iloc[0:0]
    hi = max(float(s["High"].max()) if not s.empty else live, live)
    lo = min(float(s["Low"].min()) if not s.empty else live, live)
    return s, (live / ap - 1) * 100, (hi / ap - 1) * 100, (lo / ap - 1) * 100


def monitor_status(a, tr, p):
    """Keputusan: BELI / SIAP / TUNGGU / TELAT / LEMAH / BATAL untuk koin yang dipantau."""
    s, gain, mx, dd = since_stats(a, tr)
    sig, score, price = a["Signal"], int(a["Score"]), float(a["Live USD"])
    stop, tp1 = tr.get("stop"), tr.get("tp1")
    res = a["Resistance"]
    trig = float(res) if pd.notna(res) and res > price else None
    broke = bool(stop and not s.empty and (s["Close"] < stop).any())
    top_why = " · ".join(a["Reasons"][:2]) if a["Reasons"] else ""

    if sig in BUY_SIGNALS and score >= p["buy_min"] and a["Risk/Reward"] >= 1.5:
        status, why = ST_BUY, f"{sig}, skor {score}, R:R 1:{a['Risk/Reward']:.1f}. {top_why}"
    elif broke:
        status, why = ST_INVALID, f"Close di bawah stop awal ({fmt_price(stop, 'USD', 1)}): skenario gagal"
    elif (tp1 and price >= tp1) or a["7D %"] > 25:
        status, why = ST_LATE, "Harga sudah lari jauh dari titik simpan / naik >25% 7D. Jangan kejar, tunggu pullback"
    elif sig in READY_SIGNALS or (a["Breakout"] == "⚠️ NEAR" and score >= 55):
        if sig in BUY_SIGNALS:
            why = f"Sinyal ada tapi belum lolos skor ≥ {p['buy_min']} atau R:R ≥ 1.5"
        elif trig:
            why = f"Dekat trigger: beli jika close di atas {fmt_price(trig, 'USD', 1)}"
        else:
            why = "Setup menguat, tunggu konfirmasi"
        status = ST_READY
    elif score < 40 or a["Trend"] == "🔴 Bearish":
        status, why = ST_WEAK, "Trend lemah / skor rendah"
    else:
        status, why = ST_WAIT, "Belum ada trigger"
    return {"status": status, "reason": why, "trigger": trig, "gain": gain, "max_gain": mx, "max_dd": dd,
            "dist": ((trig / price - 1) * 100) if trig else None}


def analyze_one(sym, iv, lookback, min_rvol, cg, tick_map, idr_set):
    def _load():
        tk = tick_map.get(f"{sym}USDT")
        if tk is None:
            return None
        t = {"symbol": sym, "price": float(tk["lastPrice"]), "chg24": float(tk["priceChangePercent"]),
             "qvol": float(tk["quoteVolume"]), "has_idr": sym in idr_set, "vol_rank": 0}
        btc = tcached(("btc", iv), 300, lambda: fetch_klines("BTC", iv))
        return analyze_coin(t, iv, lookback, min_rvol, btc["Close"] if btc is not None else None, BPD[iv], cg)
    return tcached(("trk", sym, iv, lookback, min_rvol, bool(cg)), 300, _load)


def analyze_tracked_all(tracked, lookback, min_rvol, cg):
    try:
        tick_map = {t["symbol"]: t for t in load_tickers()}
        idr_set = load_exchange_info()[1]
    except Exception:
        return {}
    out = {}
    with ThreadPoolExecutor(max_workers=5) as ex:
        futs = {ex.submit(analyze_one, s, tr.get("interval") or "1d", lookback, min_rvol, cg, tick_map, idr_set): s
                for s, tr in tracked.items()}
        for f, s in futs.items():
            try:
                out[s] = f.result()
            except Exception:
                out[s] = None
    return out


def update_tracked(ana, p, notify, token, chat, rate):
    """Hitung ulang status, simpan jika berubah / ada candle baru, kirim alert saat berubah ke BELI atau BATAL."""
    view, sent = {}, 0
    for sym, tr in list(st.session_state.tracked.items()):
        a = ana.get(sym)
        if a is None:
            continue
        m = monitor_status(a, tr, p)
        view[sym] = {"a": a, "m": m}
        ck = a["Candle Close"].astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        new_candle = norm_t(tr.get("last_candle")) != ck
        old = tr.get("status")
        if not new_candle and m["status"] == old:
            continue
        if new_candle:
            hist = list(tr.get("history") or [])
            hist.append({"t": ck, "score": int(a["Score"]), "sig": a["Signal"], "p": float(a["Price USD"])})
            tr["history"] = hist[-80:]
        if m["status"] != old:
            tr["status_since"] = now_iso()
        tr.update(status=m["status"], last_score=int(a["Score"]), last_signal=a["Signal"],
                  last_price=float(a["Live USD"]), last_candle=ck)
        persist(sym)
        if notify and old and m["status"] != old and m["status"] in (ST_BUY, ST_INVALID):
            if send_telegram(token, chat, tracked_message(sym, tr, a, m, rate)):
                sent += 1
    return view, sent


def trk_chart(tr, buy_min):
    h = tr.get("history") or []
    if len(h) < 2:
        return None
    d = pd.DataFrame(h)
    d["t"] = pd.to_datetime(d["t"], utc=True).dt.tz_convert(WIB)
    fig = make_subplots(specs=[[{"secondary_y": True}]])
    fig.add_trace(go.Scatter(x=d["t"], y=d["score"], name="Skor", mode="lines+markers",
                             line=dict(color="#00ff88")), secondary_y=False)
    fig.add_trace(go.Scatter(x=d["t"], y=d["p"], name="Harga (USD)", line=dict(color="#fbbf24", dash="dot")),
                  secondary_y=True)
    fig.add_hline(y=buy_min, line_dash="dash", line_color="#00c8ff", annotation_text="Batas BELI", row=1, col=1)
    fig.update_layout(template="plotly_dark", height=300, margin=dict(t=20, l=10, r=10, b=10),
                      paper_bgcolor="rgba(0,0,0,0)", plot_bgcolor="rgba(0,0,0,0)")
    fig.update_yaxes(title_text="Skor", range=[0, 100], secondary_y=False)
    return fig


# =========================================================
# STATE AWAL + SIDEBAR
# =========================================================
if "tracked" not in st.session_state:
    init_store()

with st.sidebar:
    st.header("⚙️ Pengaturan")
    currency = st.selectbox("Tampilan harga", ["IDR", "USD"])
    interval = st.selectbox("Timeframe scan", ["1d", "4h", "1h"], index=0,
                            help="1d paling stabil. Candle 1d close jam 07:00 WIB.")
    scan_limit = st.selectbox("Jumlah koin", [30, 50, 100, 150], index=2)
    min_qv_m = st.slider("Min volume 24 jam (juta USDT)", 1, 50, 5)
    only_idr = st.checkbox("Hanya koin yang punya pair IDR di Binance", value=False,
                           help="Filter kasar. Ketersediaan di exchange lokal tetap harus dicek sendiri.")
    lookback = st.slider("Lookback breakout (candle)", 10, 50, 20)
    min_rvol = st.slider("Minimum RVOL", 1.0, 3.0, 1.5, 0.1)
    use_tok = st.checkbox("Penalti tokenomics (CoinGecko)", value=True)

    st.divider()
    st.subheader("📌 Radar & Pantauan")
    radar_min = st.slider("Skor minimum Radar", 50, 90, 65)
    buy_min = st.slider("Skor minimum status BELI", 55, 90, 70)
    auto_save = st.checkbox("Auto-simpan kandidat baru ke Pantauan", value=False,
                            help="Dijalankan sekali per candle baru. Koin yang kamu hapus tidak ditambahkan lagi di sesi ini.")
    auto_min = st.slider("Skor minimum auto-simpan", 60, 95, 75)
    auto_max = st.slider("Maks auto-simpan per scan", 1, 5, 3)
    notify_tracked = st.checkbox("Alert Telegram saat pantauan jadi BELI / BATAL", value=True)
    if st.session_state.store_mode == "supabase":
        st.success("☁️ Pantauan disimpan di Supabase")
    else:
        st.warning("💾 Pantauan disimpan ke file lokal (hilang jika server restart). Pakai Supabase agar permanen.")
    if st.session_state.get("store_err"):
        st.caption(f"⚠️ {st.session_state.store_err[:160]}")

    st.divider()
    st.subheader("💸 Biaya (backtest)")
    fee_side = st.number_input("Fee per sisi (%)", 0.0, 1.0, 0.10, 0.01)
    slip_side = st.number_input("Slippage per sisi (%)", 0.0, 1.0, 0.05, 0.01)
    cost_rt = 2 * (fee_side + slip_side)
    st.caption(f"Biaya round-trip: {cost_rt:.2f}%.")

    st.divider()
    st.subheader("🧮 Manajemen risiko")
    capital_idr = st.number_input("Modal (Rp)", 100_000, 10_000_000_000, 10_000_000, 500_000)
    risk_pct = st.slider("Risiko per trade (% modal)", 0.25, 3.0, 1.0, 0.25)

    st.divider()
    st.subheader("📱 Telegram")
    BOT_TOKEN = st.text_input("Bot Token", value=get_secret("TELEGRAM_BOT_TOKEN"), type="password")
    CHAT_ID = st.text_input("Chat ID", value=get_secret("TELEGRAM_CHAT_ID"))
    send_notifications = st.checkbox("Aktifkan alert scan umum", value=True)
    notify_min_score = st.slider("Skor minimum alert scan umum", 60, 100, 80)

    if st.button("🔄 Force Refresh", **WIDE):
        st.cache_data.clear()
        with _LOCK:
            _CACHE.clear()
        st.session_state.tracked = load_tracked()
        st.rerun()

P = {"buy_min": buy_min}

# =========================================================
# HEADER + SCAN
# =========================================================
rate, rate_src = get_usdt_idr()

st.markdown("""
<h1 style="margin-bottom:0;">🇮🇩 Crypto Scanner <span style="color:#00ff88;">Binance ID Pro</span></h1>
<p style="color:#64748b;">Radar potensi → Pantauan tersimpan → Monitor status BELI / TELAT / BATAL · Relative Strength vs BTC · Volume · Squeeze/Breakout · WIB</p>
""", unsafe_allow_html=True)

with st.spinner("🔎 Memindai Binance..."):
    df, failed, total, err = run_scan(interval, scan_limit, min_qv_m * 1_000_000, only_idr, lookback, min_rvol, use_tok)

if df.empty:
    st.error(f"❌ {err or 'Scan gagal.'}")
    st.info("Jika error 403/451/timeout: jaringan mungkin memblokir api.binance.com. "
            "Kode otomatis mencoba data-api.binance.vision. Coba ganti DNS/jaringan lalu Force Refresh.")
    st.stop()
if err:
    st.warning(err)

# ---- auto-simpan kandidat (sekali per candle baru) ----
scan_ck = df["Candle Close"].max()
if auto_save and st.session_state.get("auto_ck") != (scan_ck, interval):
    st.session_state.auto_ck = (scan_ck, interval)
    room = MAX_TRACK - len(st.session_state.tracked)
    cand_auto = df[candidate_mask(df, auto_min)
                   & ~df["Symbol"].isin(list(st.session_state.tracked) + list(st.session_state.auto_blocked))]
    for _, r_ in cand_auto.head(max(0, min(auto_max, room))).iterrows():
        add_tracked(r_, interval, "auto")

# ---- monitoring pantauan ----
tracked = st.session_state.tracked
cg_all = {}
if use_tok:
    try:
        cg_all = load_tokenomics()
    except Exception:
        cg_all = {}
tview, t_sent = {}, 0
if tracked:
    with st.spinner("📌 Memperbarui pantauan..."):
        ana = analyze_tracked_all(tracked, lookback, min_rvol, cg_all)
        tview, t_sent = update_tracked(ana, P, notify_tracked and bool(BOT_TOKEN and CHAT_ID),
                                       BOT_TOKEN, CHAT_ID, rate)
    if t_sent:
        st.toast(f"📱 {t_sent} alert pantauan terkirim")

buy_now = [s for s, v in tview.items() if v["m"]["status"] == ST_BUY]
if buy_now:
    st.success(f"🟢 Pantauan siap BELI: **{', '.join(buy_now)}** (lihat tab 📌 Pantauan)")

# =========================================================
# METRIK PASAR
# =========================================================
avg_score = df["Score"].mean()
breadth = (df["Trend"] != "🔴 Bearish").mean() * 100
breakout_count = int((df["Breakout"] == "🔥 YES").sum())
strong_count = int(df["Signal"].str.contains("STRONG").sum())
mood = "🟢 BULLISH" if avg_score >= 50 else "🟡 NETRAL" if avg_score >= 35 else "🔴 BEARISH"

c1, c2, c3, c4, c5, c6 = st.columns(6)
c1.metric("Mood Pasar", mood)
c2.metric("Koin dianalisis", f"{len(df)}/{total}", help=f"{failed} koin gagal diambil datanya")
c3.metric("Rata-rata skor", f"{avg_score:.1f}")
c4.metric("Di atas EMA50", f"{breadth:.0f}%")
c5.metric("Breakout / Strong", f"{breakout_count} / {strong_count}")
c6.metric("USDT/IDR", fmt_idr(rate), help=f"Sumber: {rate_src}")
st.caption(f"Sinyal berdasarkan candle {interval} yang close pada {df['Candle Close'].max().strftime('%Y-%m-%d %H:%M')} WIB. "
           f"Gagal diambil: {failed} koin.")

# ---- alert scan umum ----
if BOT_TOKEN and CHAT_ID and send_notifications:
    alerts = df[(df["Score"] >= notify_min_score) & (df["Signal"].isin(ALERT_SIGNALS))]
    sent = 0
    for _, row in alerts.iterrows():
        key = f"{row['Signal']}|{row['Candle Close']:%Y%m%d%H%M}"
        if st.session_state.last_alert.get(row["Symbol"]) == key:
            continue
        if send_telegram(BOT_TOKEN, CHAT_ID, telegram_message(row, rate)):
            st.session_state.last_alert[row["Symbol"]] = key
            sent += 1
        time.sleep(0.3)
    if sent:
        st.sidebar.success(f"📱 {sent} alert terkirim")

# =========================================================
# TOP OPPORTUNITIES
# =========================================================
st.divider()
st.subheader("🔥 Top Opportunities")
top = df.head(5)
for col, (_, row) in zip(st.columns(len(top)), top.iterrows()):
    with col:
        c24 = "#00ff88" if row["24H %"] >= 0 else "#ff3b5c"
        cls = BADGES.get(row["Signal"], "signal-wait")
        st.markdown(f"""
<div style="background:linear-gradient(145deg,#111827,#0b1220);border:1px solid #1e293b;border-radius:16px;padding:18px;min-height:250px;">
<div style="font-size:20px;font-weight:800;">{html.escape(row['Symbol'])}</div>
<div style="color:#64748b;">{fmt_price(row['Price USD'], currency, rate)}</div>
<div style="margin:12px 0;"><span class="sig {cls}">{html.escape(row['Signal'])}</span></div>
<div style="font-size:28px;font-weight:800;">{row['Score']}<span style="font-size:12px;color:#64748b;">/100</span></div>
<div style="margin-top:10px;color:#94a3b8;">24H: <span style="color:{c24};">{row['24H %']:+.2f}%</span></div>
<div style="color:#94a3b8;">RS vs BTC: {row['RS vs BTC %']:+.1f}%</div>
<div style="color:#94a3b8;">RVOL: {row['RVOL']:.2f}x · RSI {row['RSI']:.0f}</div>
</div>""", unsafe_allow_html=True)

# =========================================================
# TABS
# =========================================================
st.divider()
tabP, tabR, tab0, tab1, tab2, tab3, tab4, tab5, tab6 = st.tabs([
    "📌 Pantauan", "🎯 Radar Potensi", "🌐 Market Movers", "🔥 Breakout & Squeeze", "🚀 Sinyal Beli",
    "🔄 Reversal Awal", "📊 Full Scanner", "📈 Chart & Trade Plan", "🧪 Backtest"])


def show_table(data, key):
    if data.empty:
        st.info("Tidak ada setup saat ini.")
        return
    v = pd.DataFrame({
        "#": data["Scanner Rank"], "📌": ["✅" if s in tracked else "" for s in data["Symbol"]],
        "Koin": data["Symbol"], "Skor": data["Score"], "Sinyal": data["Signal"], "Trend": data["Trend"],
        "Harga": [fmt_price(p, currency, rate) for p in data["Live USD"]],
        "24H %": data["24H %"], "7D %": data["7D %"], "RS vs BTC %": data["RS vs BTC %"],
        "RSI": data["RSI"], "RVOL": data["RVOL"], "Taker Buy": data["Taker Buy 10"] * 100,
        "Breakout": data["Breakout"], "Squeeze": data["Squeeze"], "Struktur": data["Structure"],
        "R:R": data["Risk/Reward"], "Stop %": data["Stop %"], "Pair IDR": data["Pair IDR"],
        "Tokenomics": data["Tokenomics"]})
    st.dataframe(v.style.format({
        "Skor": "{:.0f}", "24H %": "{:+.2f}", "7D %": "{:+.2f}", "RS vs BTC %": "{:+.1f}", "RSI": "{:.1f}",
        "RVOL": "{:.2f}x", "Taker Buy": "{:.1f}%", "R:R": "1:{:.2f}", "Stop %": "{:.1f}%"}, na_rep="-"),
        hide_index=True, height=500, key=key, **WIDE)


# ==================== PANTAUAN ====================
with tabP:
    st.subheader("📌 Pantauan koin")
    st.caption("Koin yang disimpan dipantau tiap candle close. BELI = setup valid sekarang · SIAP = dekat trigger · "
               "TELAT = sudah lari, jangan kejar · BATAL = close di bawah stop saat disimpan.")

    a1, a2, a3 = st.columns([2, 1, 1])
    new_sym = a1.text_input("Tambah koin manual (mis. SOL)", key="trk_new").upper().strip()
    iv_new = a2.selectbox("TF pantau", ["1d", "4h", "1h"], index=["1d", "4h", "1h"].index(interval), key="trk_iv")
    if a3.button("➕ Pantau", key="trk_add", **WIDE) and new_sym:
        if len(tracked) >= MAX_TRACK:
            st.error(f"Maksimum {MAX_TRACK} koin pantauan.")
        elif new_sym in tracked:
            st.warning(f"{new_sym} sudah dipantau.")
        else:
            tm = {t["symbol"]: t for t in load_tickers()}
            a_new = analyze_one(new_sym, iv_new, lookback, min_rvol, cg_all, tm, load_exchange_info()[1])
            if a_new is None:
                st.error(f"{new_sym}/USDT tidak ditemukan atau data candle kurang (butuh ≥ 260 candle).")
            else:
                st.session_state.auto_blocked.discard(new_sym)
                add_tracked(a_new, iv_new, "manual")
                st.rerun()

    if not tracked:
        st.info("Belum ada koin dipantau. Buka tab 🎯 Radar Potensi atau tambahkan manual di atas.")
    elif not tview:
        st.warning("Data pantauan belum tersedia (cek koneksi Binance).")
    else:
        counts = {s: sum(1 for v in tview.values() if v["m"]["status"] == s) for s in STATUS_ORDER}
        for col, s in zip(st.columns(6), STATUS_ORDER):
            col.metric(s, counts[s])

        rows = []
        for sym, v in tview.items():
            a, m, tr = v["a"], v["m"], tracked[sym]
            t0 = naive_utc(tr.get("added_at"))
            age = (datetime.now(timezone.utc).replace(tzinfo=None) - t0).days if t0 else 0
            active = m["status"] in (ST_BUY, ST_READY)
            rows.append({
                "Koin": sym, "Status": m["status"], "TF": tr.get("interval"), "Skor": int(a["Score"]),
                "Δ Skor": int(a["Score"]) - int(tr.get("added_score") or a["Score"]), "Sinyal": a["Signal"],
                "Harga": fmt_price(a["Live USD"], currency, rate), "Sejak simpan %": m["gain"],
                "Max naik %": m["max_gain"], "Max turun %": m["max_dd"],
                "Trigger beli >": fmt_price(m["trigger"], currency, rate) if m["trigger"] else "-",
                "Jarak %": m["dist"],
                "Entry": fmt_price(a["Entry"], currency, rate) if active else "-",
                "SL": fmt_price(a["Stop Loss"], currency, rate) if active else "-",
                "TP1": fmt_price(a["TP1"], currency, rate) if active else "-",
                "RVOL": a["RVOL"], "RSI": a["RSI"], "Umur (hari)": age, "Sumber": tr.get("source"),
                "Alasan": m["reason"]})
        tdf = pd.DataFrame(rows)
        tdf["_o"] = tdf["Status"].map({s: i for i, s in enumerate(STATUS_ORDER)})
        tdf = tdf.sort_values(["_o", "Skor"], ascending=[True, False]).drop(columns="_o")
        st.dataframe(tdf.style.format({
            "Δ Skor": "{:+d}", "Sejak simpan %": "{:+.1f}", "Max naik %": "{:+.1f}", "Max turun %": "{:+.1f}",
            "Jarak %": "{:+.1f}", "RVOL": "{:.2f}x", "RSI": "{:.0f}"}, na_rep="-"),
            hide_index=True, key="trk_table", **WIDE)

        b1, b2 = st.columns(2)
        if b1.button("🧹 Hapus semua yang BATAL / LEMAH", key="trk_clean", **WIDE):
            for s_ in [s for s, v in tview.items() if v["m"]["status"] in (ST_INVALID, ST_WEAK)]:
                remove_tracked(s_)
            st.rerun()
        b2.caption(f"{len(tracked)}/{MAX_TRACK} koin dipantau")

        st.markdown("#### 🔎 Detail koin")
        sel = st.selectbox("Pilih koin", list(tdf["Koin"]), key="trk_sel")
        v, tr = tview[sel], tracked[sel]
        a, m = v["a"], v["m"]
        d = st.columns(5)
        d[0].metric("Status", m["status"])
        d[1].metric("Skor", f"{int(a['Score'])}", f"{int(a['Score']) - int(tr.get('added_score') or a['Score']):+d} sejak simpan",
                    delta_color="off")
        d[2].metric("Sejak simpan", f"{m['gain']:+.1f}%", f"max {m['max_gain']:+.1f}% / {m['max_dd']:+.1f}%", delta_color="off")
        d[3].metric("Stop awal", fmt_price(tr.get("stop"), currency, rate))
        d[4].metric("Trigger beli", fmt_price(m["trigger"], currency, rate) if m["trigger"] else "-",
                    f"{m['dist']:+.1f}% dari harga" if m["dist"] is not None else None, delta_color="off")
        st.write(f"**Alasan status:** {m['reason']}")
        fig_t = trk_chart(tr, buy_min)
        if fig_t:
            st.plotly_chart(fig_t, **WIDE)
        else:
            st.caption("Grafik perkembangan muncul setelah ada ≥ 2 candle close sejak koin disimpan.")
        for r_ in a["Reasons"]:
            st.write(f"• {r_}")
        e1, e2, e3 = st.columns(3)
        if e1.button("📈 Buka di Chart", key="trk_chart", **WIDE):
            st.session_state.selected_symbol = sel
            st.info("Pilih tab 📈 Chart & Trade Plan (koin sudah dipilih jika ada di hasil scan).")
        if e2.button("♻️ Simpan ulang dari kondisi sekarang", key="trk_reset", **WIDE,
                     help="Reset titik awal: harga, skor, dan stop diganti dengan kondisi sekarang (status BATAL dihapus)."):
            add_tracked(a, tr.get("interval") or interval, tr.get("source") or "manual")
            st.rerun()
        if e3.button("🗑️ Hapus dari pantauan", key="trk_del", **WIDE):
            remove_tracked(sel)
            st.rerun()

# ==================== RADAR ====================
with tabR:
    st.subheader("🎯 Radar Potensi")
    st.caption(f"Kandidat: skor ≥ {radar_min}, sinyal siap/beli, tidak bearish, 7D ≤ 25%, RSI ≤ 75, stop ≤ 12%. "
               "Simpan yang menarik ke Pantauan agar perkembangannya dimonitor tiap candle.")
    cand = df[candidate_mask(df, radar_min)]
    show_table(cand, "radar_table")
    avail = [s for s in cand["Symbol"] if s not in tracked]
    pick = st.multiselect("Pilih koin untuk dipantau", avail, key="radar_pick")
    if st.button("📌 Simpan ke Pantauan", disabled=not pick, key="radar_save"):
        room = MAX_TRACK - len(tracked)
        for s_ in pick[:max(0, room)]:
            st.session_state.auto_blocked.discard(s_)
            add_tracked(df[df["Symbol"] == s_].iloc[0], interval, "radar")
        if len(pick) > room:
            st.warning(f"Hanya {max(0, room)} yang tersimpan (maksimum {MAX_TRACK}).")
        st.rerun()

# ==================== TABEL LAMA ====================
with tab1:
    show_table(df[(df["Breakout"] == "🔥 YES") | (df["Signal"] == "🟣 SQUEEZE SETUP") |
                  ((df["Breakout"] == "⚠️ NEAR") & (df["Squeeze"] == "✅"))], "t1")
with tab2:
    show_table(df[df["Signal"].isin(BUY_SIGNALS)], "t2")
with tab3:
    st.caption("Baru merebut EMA50, EMA21 mulai naik, belum overextended.")
    show_table(df[df["Reasons"].apply(lambda r: any("reversal awal" in s for s in r)) & (df["RSI"] < 70)], "t3")
with tab4:
    show_table(df, "t4")

# ==================== MARKET MOVERS ====================
with tab0:
    st.subheader("🌐 Market Movers Binance (USDT)")
    try:
        fg = load_fear_greed()
    except Exception:
        fg = None
    cA, cB = st.columns([2, 1])
    window = cA.radio("Periode", ["1h", "4h", "24h"], index=2, horizontal=True,
                      help="1h dan 4h memakai rolling window Binance untuk 150 koin volume terbesar.")
    top_n = cB.slider("Tampilkan top", 5, 25, 10)
    try:
        mv, mv_err = load_movers(window, min_qv_m * 1_000_000, only_idr), ""
    except Exception as e:
        mv, mv_err = pd.DataFrame(), str(e)

    if mv.empty:
        st.warning(f"Data mover tidak tersedia. {mv_err}")
    else:
        scan = df.set_index("Symbol")
        btc_row = mv[mv["symbol"] == "BTC"]
        k = st.columns(5)
        k[0].metric("Fear & Greed", f"{fg[0]} ({fg[1]})" if fg else "N/A",
                    help="Sentimen pasar kripto umum (alternative.me). 0 = takut ekstrem, 100 = serakah ekstrem.")
        k[1].metric(f"BTC {window}", f"{btc_row['chg'].iloc[0]:+.2f}%" if not btc_row.empty else "N/A")
        k[2].metric("Koin naik", f"{(mv['chg'] > 0).mean() * 100:.0f}%", help=f"Dari {len(mv)} koin pada periode {window}")
        k[3].metric("Median perubahan", f"{mv['chg'].median():+.2f}%")
        k[4].metric("Volume 24H total", f"{mv['qvol'].sum() / 1e9:.2f} miliar USDT")

        def movers_view(d, key):
            notes = []
            for _, r in d.iterrows():
                rsi = scan["RSI"].get(r["symbol"], np.nan)
                if r["chg"] > 0 and pd.notna(rsi) and rsi > 75:
                    n = "RSI tinggi, rawan koreksi"
                elif r["qvol"] < 10_000_000 and abs(r["chg"]) >= 15:
                    n = "Likuiditas tipis"
                elif window == "24h" and r["chg"] >= 20:
                    n = "Sudah naik besar, risiko telat masuk"
                elif window == "24h" and r["chg"] <= -15:
                    n = "Turun tajam, tunggu stabil"
                else:
                    n = ""
                notes.append(n)
            v_ = pd.DataFrame({
                "Koin": d["symbol"].values, "📌": ["✅" if s in tracked else "" for s in d["symbol"]],
                f"Ubah {window} %": d["chg"].values,
                "Harga": [fmt_price(p, currency, rate) for p in d["price"]],
                "Vol 24H (jt USDT)": (d["qvol"] / 1e6).values,
                "Skor": d["symbol"].map(scan["Score"]).values,
                "Sinyal": d["symbol"].map(scan["Signal"]).fillna("-").values, "Catatan": notes})
            st.dataframe(v_.style.format({f"Ubah {window} %": "{:+.2f}", "Vol 24H (jt USDT)": "{:,.1f}",
                                          "Skor": "{:.0f}"}, na_rep="-"), hide_index=True, key=key, **WIDE)

        g1, g2 = st.columns(2)
        with g1:
            st.markdown(f"#### 🟢 Top Gainers ({window})")
            movers_view(mv.nlargest(top_n, "chg"), "mv_gain")
        with g2:
            st.markdown(f"#### 🔴 Top Losers ({window})")
            movers_view(mv.nsmallest(top_n, "chg"), "mv_lose")
        st.caption("Gainer dengan skor rendah biasanya pump tanpa dukungan tren; hati-hati mengejar.")

        st.markdown("#### 🗺️ Heatmap (ukuran = volume, warna = perubahan)")
        tm_ = mv.nlargest(60, "qvol")
        fig_tm = go.Figure(go.Treemap(
            labels=tm_["symbol"], parents=[""] * len(tm_), values=tm_["qvol"],
            text=[f"{c:+.1f}%" for c in tm_["chg"]], texttemplate="%{label}<br>%{text}",
            marker=dict(colors=tm_["chg"], colorscale="RdYlGn", cmid=0, cmin=-10, cmax=10),
            hovertemplate="%{label}<br>Volume: %{value:,.0f} USDT<extra></extra>"))
        fig_tm.update_layout(template="plotly_dark", height=450, margin=dict(t=10, l=0, r=0, b=0),
                             paper_bgcolor="rgba(0,0,0,0)")
        st.plotly_chart(fig_tm, **WIDE)

        v1, v2 = st.columns(2)
        with v1:
            st.markdown(f"#### 📈 Lonjakan volume (RVOL, candle {interval})")
            sp = df.nlargest(top_n, "RVOL")
            st.dataframe(pd.DataFrame({"Koin": sp["Symbol"], "RVOL": sp["RVOL"], "24H %": sp["24H %"],
                                       "Skor": sp["Score"], "Sinyal": sp["Signal"]}).style.format(
                {"RVOL": "{:.2f}x", "24H %": "{:+.2f}", "Skor": "{:.0f}"}), hide_index=True, key="mv_rvol", **WIDE)
        with v2:
            st.markdown("#### 🛒 Tekanan beli (taker buy 10 candle)")
            tb = df[df["RVOL"] >= 1.0].nlargest(top_n, "Taker Buy 10")
            st.dataframe(pd.DataFrame({"Koin": tb["Symbol"], "Taker Buy %": tb["Taker Buy 10"] * 100,
                                       "RVOL": tb["RVOL"], "Skor": tb["Score"], "Sinyal": tb["Signal"]}).style.format(
                {"Taker Buy %": "{:.1f}", "RVOL": "{:.2f}x", "Skor": "{:.0f}"}), hide_index=True, key="mv_taker", **WIDE)

        st.markdown("#### ⚖️ Funding rate futures (kepadatan posisi)")
        try:
            fr = load_funding()
            fdf = pd.DataFrame({"Koin": list(fr.keys()), "Funding %": list(fr.values())})
            fdf = fdf[fdf["Koin"].isin(mv["symbol"])]
            f1, f2 = st.columns(2)
            f1.markdown("**Funding tertinggi** (long ramai, rawan long squeeze)")
            f1.dataframe(fdf.nlargest(8, "Funding %").style.format({"Funding %": "{:+.4f}"}),
                         hide_index=True, key="fr_hi", **WIDE)
            f2.markdown("**Funding terendah** (short ramai, potensi short squeeze)")
            f2.dataframe(fdf.nsmallest(8, "Funding %").style.format({"Funding %": "{:+.4f}"}),
                         hide_index=True, key="fr_lo", **WIDE)
        except Exception:
            st.info("Data funding tidak tersedia (endpoint futures Binance bisa diblokir di jaringan tertentu).")

# ==================== CHART & TRADE PLAN ====================
with tab5:
    symbols = df["Symbol"].tolist()
    idx = symbols.index(st.session_state.selected_symbol) if st.session_state.selected_symbol in symbols else 0
    selected = st.selectbox("Pilih koin", symbols, index=idx, key="chart_symbol")
    st.session_state.selected_symbol = selected
    sr = df[df["Symbol"] == selected].iloc[0]
    hist = sr["History"]

    h1, h2 = st.columns([3, 1])
    h1.subheader(f"{selected}/USDT")
    if selected in tracked:
        if h2.button("🗑️ Hapus dari pantauan", key="chart_untrack", **WIDE):
            remove_tracked(selected)
            st.rerun()
    elif h2.button("📌 Pantau koin ini", key="chart_track", **WIDE):
        if len(tracked) >= MAX_TRACK:
            st.error(f"Maksimum {MAX_TRACK} koin pantauan.")
        else:
            st.session_state.auto_blocked.discard(selected)
            add_tracked(sr, interval, "manual")
            st.rerun()

    m = st.columns(6)
    m[0].metric("Harga", fmt_price(sr["Live USD"], currency, rate))
    m[1].metric("Skor", f"{sr['Score']}/100")
    m[2].metric("RSI", f"{sr['RSI']:.1f}")
    m[3].metric("RVOL", f"{sr['RVOL']:.2f}x")
    m[4].metric("RS vs BTC (20D)", f"{sr['RS vs BTC %']:+.1f}%")
    m[5].metric("R:R", f"1:{sr['Risk/Reward']:.2f}")
    st.markdown(f"**Sinyal:** {sr['Signal']}  \n**Trend:** {sr['Trend']}  \n**Struktur:** {sr['Structure']}  \n"
                f"**Tokenomics:** {sr['Tokenomics']}")

    cd = hist.tail(150)
    fig = make_subplots(rows=2, cols=1, shared_xaxes=True, row_heights=[0.75, 0.25], vertical_spacing=0.03)
    fig.add_trace(go.Candlestick(x=cd.index, open=cd["Open"], high=cd["High"], low=cd["Low"], close=cd["Close"],
                                 name="Harga"), row=1, col=1)
    for col_, name in [("EMA9", "EMA 9"), ("EMA21", "EMA 21"), ("EMA50", "EMA 50"), ("EMA200", "EMA 200")]:
        fig.add_trace(go.Scatter(x=cd.index, y=cd[col_], mode="lines", name=name, line=dict(width=1)), row=1, col=1)
    fig.add_trace(go.Bar(x=cd.index, y=cd["Volume"], name="Volume", marker_color="#334155"), row=2, col=1)
    for y, label, dash in [(sr["Resistance"], "Resistance (Donchian)", "dash"), (sr["Support"], "Support", "dash"),
                           (sr["Entry"], "Entry", "dot"), (sr["Stop Loss"], "Stop Loss", "dot"),
                           (sr["TP1"], "TP1", "dot"), (sr["TP2"], "TP2", "dot")]:
        if pd.notna(y):
            fig.add_hline(y=y, line_dash=dash, annotation_text=label, row=1, col=1)
    if pd.notna(sr["Pivot Res"]):
        fig.add_hline(y=sr["Pivot Res"], line_dash="longdash", annotation_text="Pivot Res (target)", row=1, col=1)
    if selected in tracked:
        t0 = naive_utc(tracked[selected].get("added_at"))
        if t0 is not None and t0 >= cd.index[0]:
            fig.add_vline(x=t0, line_dash="dot", line_color="#00c8ff", annotation_text="Disimpan", row=1, col=1)
    fig.update_layout(template="plotly_dark", height=650, xaxis_rangeslider_visible=False,
                      paper_bgcolor="rgba(0,0,0,0)", plot_bgcolor="rgba(0,0,0,0)")
    st.plotly_chart(fig, **WIDE)

    st.subheader("🎯 Trade Plan")
    p_ = st.columns(5)
    p_[0].metric("Entry", fmt_price(sr["Entry"], currency, rate))
    p_[1].metric("Stop Loss", fmt_price(sr["Stop Loss"], currency, rate), f"-{sr['Stop %']:.1f}%", delta_color="off")
    p_[2].metric("TP1", fmt_price(sr["TP1"], currency, rate))
    p_[3].metric("TP2", fmt_price(sr["TP2"], currency, rate))
    p_[4].metric("TP3", fmt_price(sr["TP3"], currency, rate))

    st.subheader("🧮 Ukuran posisi")
    risk_idr = capital_idr * risk_pct / 100
    stop_frac = sr["Stop %"] / 100
    pos_idr = min(risk_idr / stop_frac, capital_idr) if stop_frac > 0 else 0
    q = st.columns(4)
    q[0].metric("Risiko maksimum", fmt_idr(risk_idr))
    q[1].metric("Nilai posisi", fmt_idr(pos_idr), help="Dibatasi maksimal sebesar modal (tanpa leverage).")
    q[2].metric("Risiko aktual", fmt_idr(pos_idr * stop_frac))
    q[3].metric("Jumlah koin", f"{pos_idr / (sr['Entry'] * rate):,.4f} {selected}")
    st.caption("Belum termasuk fee/pajak dan selisih harga eksekusi. Stop dihitung dari ATR.")

    st.subheader("📐 Fibonacci (100 candle)")
    fib = fibonacci_levels(hist, 100)
    if fib:
        st.dataframe(pd.DataFrame([{"Level": k_, "Harga": fmt_price(v_, currency, rate)} for k_, v_ in fib.items()]),
                     hide_index=True, **WIDE)
    st.subheader("🧠 Alasan skor")
    for r_ in sr["Reasons"] or ["Tidak ada alasan tambahan."]:
        st.write(f"• {r_}")

# ==================== BACKTEST ====================
with tab6:
    st.subheader("🧪 Backtest rule scanner")
    st.caption(f"Entry = open candle berikutnya. Target & stop di candle yang sama dihitung LOSS. Tidak kena keduanya = TIMEOUT. "
               f"Sinyal tidak tumpang tindih. Biaya round-trip {cost_rt:.2f}% dikurangkan. Penalti tokenomics tidak ikut.")
    b1, b2, b3, b4 = st.columns(4)
    bt_h = b1.slider("Horizon (candle)", 3, 30, 7 if interval == "1d" else 24)
    bt_t = b2.slider("Target %", 2.0, 20.0, 6.0, 0.5)
    bt_s = b3.slider("Stop %", 1.0, 12.0, 3.0, 0.5)
    bt_min = b4.slider("Skor minimum", 50, 90, 70)
    bpd = BPD[interval]
    mode = st.radio("Cakupan", ["Satu koin", "Top N koin (lebih bermakna)"], horizontal=True)

    if mode == "Satu koin":
        bt_sym = st.selectbox("Koin", df["Symbol"].tolist(), key="bt_symbol")
        if st.button("▶️ Jalankan backtest", key="bt_one", **WIDE):
            with st.spinner("Menjalankan walk-forward..."):
                bt = backtest_series(df[df["Symbol"] == bt_sym].iloc[0]["History"], bt_h, bt_t, bt_s, bt_min,
                                     min_rvol, cost_rt, bpd)
            if bt.empty:
                st.warning("Tidak ada sinyal dengan parameter ini.")
            else:
                s = bt_stats(bt)
                k = st.columns(5)
                k[0].metric("Trade", s["trades"])
                k[1].metric("Win rate", f"{s['win_rate']:.1f}%")
                k[2].metric("Timeout", s["timeouts"])
                k[3].metric("Rata-rata net/trade", f"{s['avg_net']:+.2f}%")
                k[4].metric("Profit factor", "∞" if s["profit_factor"] == float("inf") else f"{s['profit_factor']:.2f}")
                st.dataframe(bt.sort_values("Date (WIB)", ascending=False), hide_index=True, **WIDE)
                if s["trades"] < 30:
                    st.warning("Sampel < 30 trade. Coba mode Top N koin.")
    else:
        n_bt = st.slider("Jumlah koin", 5, min(50, len(df)), min(20, len(df)))
        if st.button("▶️ Jalankan backtest Top N", key="bt_many", **WIDE):
            prog = st.progress(0.0)
            frames, per_coin, subset = [], [], df.head(n_bt)
            for j, (_, r0) in enumerate(subset.iterrows(), 1):
                bt = backtest_series(r0["History"], bt_h, bt_t, bt_s, bt_min, min_rvol, cost_rt, bpd)
                if not bt.empty:
                    bt.insert(0, "Koin", r0["Symbol"])
                    frames.append(bt)
                    s = bt_stats(bt)
                    per_coin.append({"Koin": r0["Symbol"], "Trade": s["trades"], "Win %": s["win_rate"],
                                     "Avg net %": s["avg_net"], "Total net %": s["total_net"]})
                prog.progress(j / len(subset))
            prog.empty()
            if not frames:
                st.warning("Tidak ada sinyal pada koin-koin ini dengan parameter tersebut.")
            else:
                s = bt_stats(pd.concat(frames, ignore_index=True))
                k = st.columns(5)
                k[0].metric("Total trade", s["trades"])
                k[1].metric("Win rate", f"{s['win_rate']:.1f}%")
                k[2].metric("Timeout", s["timeouts"])
                k[3].metric("Rata-rata net/trade", f"{s['avg_net']:+.2f}%")
                k[4].metric("Profit factor", "∞" if s["profit_factor"] == float("inf") else f"{s['profit_factor']:.2f}")
                st.dataframe(pd.DataFrame(per_coin).sort_values("Total net %", ascending=False).style.format(
                    {"Win %": "{:.1f}", "Avg net %": "{:+.2f}", "Total net %": "{:+.1f}"}), hide_index=True, **WIDE)
                st.caption("Survivorship bias: koin yang sudah delist/sepi tidak ikut. Anggap angka ini batas atas.")
                if s["avg_net"] <= 0:
                    st.error("Rata-rata net per trade ≤ 0 setelah biaya. Rule ini belum terbukti punya edge.")

# =========================================================
# EXPORT & FOOTER
# =========================================================
st.divider()
export_df = df.drop(columns=["History", "Reasons"], errors="ignore").copy()
export_df["Candle Close"] = export_df["Candle Close"].astype(str)
st.download_button("📥 Download CSV", export_df.to_csv(index=False).encode("utf-8"),
                   f"scanner_binance_id_{datetime.now(WIB).strftime('%Y%m%d_%H%M')}.csv", "text/csv")
st.caption(f"Update: {datetime.now(WIB).strftime('%Y-%m-%d %H:%M:%S')} WIB · Sumber: Binance Spot"
           f"{' + CoinGecko (tokenomics)' if use_tok else ''} · Timeframe {interval} · Bukan nasihat keuangan.")

if st_autorefresh is not None:
    st_autorefresh(interval=300_000, key="scanner_refresh")

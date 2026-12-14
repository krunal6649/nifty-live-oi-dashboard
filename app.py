"""
Live Open Interest Dashboard (NIFTY / BANKNIFTY / FINNIFTY / MIDCPNIFTY)
-------------------------------------------------------------------------
Runs on your own computer. Pulls the live option chain from NSE every minute,
saves every snapshot to a local SQLite file, and serves a dashboard at
http://127.0.0.1:5000

    pip install -r requirements.txt
    python app.py            # live NSE data
    python app.py --demo     # fake data, to try the screens when the market is closed

For personal/educational use. NSE data is delayed by a few seconds to a minute
and NSE may throttle heavy polling; keep the interval at 60s or more.
"""
import argparse
import datetime as dt
import math
import os
import random
import socket
import sqlite3
import sys
import threading
import time

import requests
from flask import Flask, jsonify, request, Response

IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "oi_data.db")
INDEX_SYMS = ["NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "NIFTYNXT50"]
BSE_SYMS = ["SENSEX", "BANKEX"]  # BSE indices: not available from NSE
SYMBOLS = INDEX_SYMS
STRIKE_STEP = {"NIFTY": 50, "BANKNIFTY": 100, "FINNIFTY": 50, "MIDCPNIFTY": 25, "NIFTYNXT50": 100}
_step_cache = {}

FALLBACK_STOCKS = ["RELIANCE", "HDFCBANK", "ICICIBANK", "SBIN", "TCS", "INFY", "AXISBANK", "KOTAKBANK", "LT", "ITC", "BHARTIARTL",
    "HINDUNILVR", "BAJFINANCE", "MARUTI", "SUNPHARMA", "TATASTEEL", "WIPRO", "HCLTECH", "ADANIENT", "ADANIPORTS", "ONGC",
    "NTPC", "POWERGRID", "COALINDIA", "ULTRACEMCO", "TITAN", "ASIANPAINT", "M&M", "JSWSTEEL", "TECHM", "INDUSINDBK",
    "BAJAJFINSV", "HINDALCO", "DRREDDY", "CIPLA", "EICHERMOT", "GRASIM", "BPCL", "TRENT", "HAL", "BEL", "DLF", "VEDL",
    "PNB", "BANKBARODA", "IRCTC", "TATAPOWER", "SBILIFE", "HDFCLIFE", "APOLLOHOSP"]
_stock_cache = {"t": 0, "list": []}

app = Flask(__name__)
db_lock = threading.Lock()
pollers = {}
CONFIG = {"demo": False, "interval": 30, "expiries_to_track": 3}


# ----------------------------------------------------------------- database
def db():
    con = sqlite3.connect(DB_PATH, check_same_thread=False)
    con.row_factory = sqlite3.Row
    return con


def init_db():
    with db_lock, db() as con:
        con.executescript("""
        CREATE TABLE IF NOT EXISTS snap(
            ts INTEGER, day TEXT, symbol TEXT, expiry TEXT, strike REAL,
            ce_oi REAL, ce_chg REAL, ce_vol REAL, ce_ltp REAL,
            pe_oi REAL, pe_chg REAL, pe_vol REAL, pe_ltp REAL, ce_iv REAL, pe_iv REAL);
        CREATE INDEX IF NOT EXISTS i_snap ON snap(symbol, day, expiry, ts);
        CREATE TABLE IF NOT EXISTS spot(ts INTEGER, day TEXT, symbol TEXT, spot REAL);
        CREATE INDEX IF NOT EXISTS i_spot ON spot(symbol, day, ts);
        CREATE TABLE IF NOT EXISTS expiries(symbol TEXT PRIMARY KEY, list TEXT);
        """)
        for col in ("ce_iv", "pe_iv"):  # upgrade an older database file
            try:
                con.execute(f"ALTER TABLE snap ADD COLUMN {col} REAL")
            except sqlite3.OperationalError:
                pass


def save_snapshot(symbol, ts, spot, rows_by_expiry):
    day = dt.datetime.fromtimestamp(ts, IST).strftime("%Y-%m-%d")
    with db_lock, db() as con:
        last = con.execute("SELECT MAX(ts) m FROM spot WHERE symbol=?", (symbol,)).fetchone()["m"]
        if last == ts:
            return False  # NSE hasn't published a new timestamp yet
        con.execute("INSERT INTO spot VALUES(?,?,?,?)", (ts, day, symbol, spot))
        for exp, rows in rows_by_expiry.items():
            con.executemany(
                "INSERT INTO snap(ts,day,symbol,expiry,strike,ce_oi,ce_chg,ce_vol,ce_ltp,pe_oi,pe_chg,pe_vol,pe_ltp,ce_iv,pe_iv) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                [(ts, day, symbol, exp, r["strike"], r["ce_oi"], r["ce_chg"], r["ce_vol"], r["ce_ltp"],
                  r["pe_oi"], r["pe_chg"], r["pe_vol"], r["pe_ltp"], r.get("ce_iv", 0), r.get("pe_iv", 0)) for r in rows])
    return True


# ----------------------------------------------------------------- NSE client
class NSEClient:
    BASE = "https://www.nseindia.com"
    HEADERS = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36",
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "en-US,en;q=0.9",
        "Referer": "https://www.nseindia.com/option-chain",
    }

    def __init__(self):
        self.s = None
        self.cookie_time = 0

    def _session(self, force=False):
        if force or self.s is None or time.time() - self.cookie_time > 240:
            self.s = requests.Session()
            self.s.headers.update(self.HEADERS)
            self.s.get(self.BASE + "/option-chain", timeout=10)  # sets the cookies NSE expects
            self.cookie_time = time.time()
        return self.s

    def get(self, path, params=None):
        for attempt in range(3):
            try:
                r = self._session(force=attempt > 0).get(self.BASE + path, params=params, timeout=12)
                if r.status_code == 200 and r.text.strip()[:1] in ("{", "["):
                    return r.json()
            except requests.RequestException:
                pass
            time.sleep(1.5)
        raise RuntimeError(f"NSE did not answer {path}")

    def expiries(self, symbol):
        try:
            d = self.get("/api/option-chain-contract-info", {"symbol": symbol})
            return d.get("expiryDates") or []
        except Exception:
            d = self.get("/api/option-chain-indices" if symbol in INDEX_SYMS else "/api/option-chain-equities", {"symbol": symbol})
            return d["records"]["expiryDates"]

    def chain(self, symbol, expiry):
        """Returns (nse_ts, spot, rows). Tries the new v3 API, falls back to the old one."""
        try:
            d = self.get("/api/option-chain-v3", {"type": "Indices" if symbol in INDEX_SYMS else "Equity", "symbol": symbol, "expiry": expiry})
        except Exception:
            d = self.get("/api/option-chain-indices" if symbol in INDEX_SYMS else "/api/option-chain-equities", {"symbol": symbol})
        rec = d.get("records", {})
        spot = rec.get("underlyingValue")
        ts_txt = rec.get("timestamp")
        rows = []
        for item in rec.get("data", []):
            item_exp = item.get("expiryDate") or item.get("expiryDates")
            if item_exp and item_exp != expiry:
                continue
            ce, pe = item.get("CE") or {}, item.get("PE") or {}
            spot = spot or ce.get("underlyingValue") or pe.get("underlyingValue")
            rows.append({
                "strike": item["strikePrice"],
                "ce_oi": ce.get("openInterest", 0) or 0, "ce_chg": ce.get("changeinOpenInterest", 0) or 0,
                "ce_vol": ce.get("totalTradedVolume", 0) or 0, "ce_ltp": ce.get("lastPrice", 0) or 0,
                "pe_oi": pe.get("openInterest", 0) or 0, "pe_chg": pe.get("changeinOpenInterest", 0) or 0,
                "pe_vol": pe.get("totalTradedVolume", 0) or 0, "pe_ltp": pe.get("lastPrice", 0) or 0,
                "ce_iv": ce.get("impliedVolatility", 0) or 0, "pe_iv": pe.get("impliedVolatility", 0) or 0,
            })
        ts = None
        if ts_txt:
            try:
                ts = int(dt.datetime.strptime(ts_txt, "%d-%b-%Y %H:%M:%S").replace(tzinfo=IST).timestamp())
            except ValueError:
                pass
        return ts, spot, rows


# ----------------------------------------------------------------- demo data
class DemoClient:
    """Generates a believable trading day so every screen can be tried offline."""

    def __init__(self, symbol):
        self.symbol = symbol
        self.step = STRIKE_STEP.get(symbol, 20)
        self.spot = {"NIFTY": 26050, "BANKNIFTY": 59200, "FINNIFTY": 27600, "MIDCPNIFTY": 13700, "NIFTYNXT50": 68000}.get(symbol, 500 + sum(map(ord, symbol)) % 2500)
        today = dt.datetime.now(IST).date()
        thu = today + dt.timedelta(days=(1 - today.weekday()) % 7)  # next Tuesday
        self.exps = [(thu + dt.timedelta(weeks=i)).strftime("%d-%b-%Y") for i in range(3)]
        self.base = {}

    def expiries(self, symbol):
        return self.exps

    def chain(self, symbol, expiry, ts=None):
        atm = round(self.spot / self.step) * self.step
        rows = []
        k = self.exps.index(expiry) + 1
        for i in range(-25, 26):
            s = atm + i * self.step
            key = (expiry, s)
            if key not in self.base:
                d = abs(s - self.spot) / (self.step * 8)
                self.base[key] = [max(2000, 90000 / k * math.exp(-d * d) * random.uniform(.6, 1.4)) * (1.6 if s > self.spot else .7),
                                  max(2000, 90000 / k * math.exp(-d * d) * random.uniform(.6, 1.4)) * (1.6 if s < self.spot else .7),
                                  0, 0]
            b = self.base[key]
            dc, dp = random.gauss(45, 900 / k), random.gauss(60, 900 / k)
            b[0] = max(0, b[0] + dc); b[1] = max(0, b[1] + dp); b[2] += dc; b[3] += dp
            iv = .13 * self.spot * math.sqrt(7 * k / 365)
            rows.append({"strike": s,
                         "ce_oi": round(b[0]), "ce_chg": round(b[2]), "ce_vol": round(abs(b[2]) * 9),
                         "ce_ltp": round(max(.5, self.spot - s) + iv * .4 * math.exp(-((s - self.spot) / iv) ** 2), 2),
                         "pe_oi": round(b[1]), "pe_chg": round(b[3]), "pe_vol": round(abs(b[3]) * 9),
                         "pe_ltp": round(max(.5, s - self.spot) + iv * .4 * math.exp(-((s - self.spot) / iv) ** 2), 2),
                         "ce_iv": round(13 + abs(s - self.spot) / self.spot * 300, 2),
                         "pe_iv": round(13.5 + abs(s - self.spot) / self.spot * 320, 2)})
        return ts, self.spot, rows

    def tick(self):
        self.spot += random.gauss(0.3, self.step * .2)


def seed_demo_day(symbol):
    """Fill today 09:15 -> now (or 15:30) with 1-minute demo snapshots."""
    c = DemoClient(symbol)
    with db_lock, db() as con:
        con.execute("INSERT OR REPLACE INTO expiries VALUES(?,?)", (symbol, ",".join(c.exps)))
        con.execute("DELETE FROM snap WHERE symbol=?", (symbol,))
        con.execute("DELETE FROM spot WHERE symbol=?", (symbol,))
    now = dt.datetime.now(IST)
    start = now.replace(hour=9, minute=15, second=0, microsecond=0)
    end = min(max(now, start + dt.timedelta(hours=3)), now.replace(hour=15, minute=29, second=0, microsecond=0))
    t = start
    while t <= end:
        c.tick()
        ts = int(t.timestamp())
        save_snapshot(symbol, ts, round(c.spot, 2), {e: c.chain(symbol, e, ts)[2] for e in c.exps})
        t += dt.timedelta(minutes=1)
    return c


# ----------------------------------------------------------------- poller
def market_open(now=None):
    now = now or dt.datetime.now(IST)
    if now.weekday() >= 5:
        return False
    return dt.time(9, 14) <= now.time() <= dt.time(15, 31)


class Poller(threading.Thread):
    def __init__(self, symbol):
        super().__init__(daemon=True)
        self.symbol = symbol
        self.status = "starting"
        self.last_ok = None
        self.client = seed_demo_day(symbol) if CONFIG["demo"] else NSEClient()

    def poll_once(self):
        exps = self.client.expiries(self.symbol)[: CONFIG["expiries_to_track"]]
        if not exps:
            raise RuntimeError("no expiries")
        with db_lock, db() as con:
            con.execute("INSERT OR REPLACE INTO expiries VALUES(?,?)", (self.symbol, ",".join(exps)))
        data, spot, nse_ts = {}, None, None
        if CONFIG["demo"]:
            self.client.tick()
        for e in exps:
            ts, sp, rows = self.client.chain(self.symbol, e)
            data[e] = rows
            spot = spot or sp
            nse_ts = nse_ts or ts
        nse_ts = nse_ts or int(time.time())
        saved = save_snapshot(self.symbol, nse_ts, spot, data)
        self.last_ok = time.time()
        self.status = "live" if saved else "waiting for NSE update"

    def run(self):
        first = True
        while True:
            try:
                if first or market_open() or CONFIG["demo"]:
                    self.poll_once()
                else:
                    self.status = "market closed"
            except Exception as e:  # keep running whatever NSE does
                self.status = f"error: {e}"
            first = False
            time.sleep(CONFIG["interval"])


def ensure_poller(symbol):
    if symbol not in pollers:
        p = Poller(symbol)
        pollers[symbol] = p
        p.start()
    return pollers[symbol]


# ----------------------------------------------------------------- analytics
def load_chain(con, symbol, day, expiry, ts):
    q = ("SELECT strike, SUM(ce_oi) ce_oi, SUM(ce_chg) ce_chg, SUM(ce_vol) ce_vol, AVG(ce_ltp) ce_ltp, "
         "SUM(pe_oi) pe_oi, SUM(pe_chg) pe_chg, SUM(pe_vol) pe_vol, AVG(pe_ltp) pe_ltp "
         "FROM snap WHERE symbol=? AND day=? AND ts=? {} GROUP BY strike ORDER BY strike")
    if expiry == "ALL":
        rows = con.execute(q.format(""), (symbol, day, ts)).fetchall()
    else:
        rows = con.execute(q.format("AND expiry=?"), (symbol, day, ts, expiry)).fetchall()
    return {r["strike"]: dict(r) for r in rows}


def max_pain(chain):
    strikes = sorted(chain)
    best, best_val = None, None
    for k in strikes:
        pain = sum(chain[s]["ce_oi"] * max(0, k - s) + chain[s]["pe_oi"] * max(0, s - k) for s in strikes)
        if best_val is None or pain < best_val:
            best, best_val = k, pain
    return best


def buildup(price_chg, oi_chg):
    if abs(oi_chg) < 1:
        return "—"
    if price_chg >= 0 and oi_chg > 0:
        return "Long Buildup"
    if price_chg < 0 and oi_chg > 0:
        return "Short Buildup"
    if price_chg >= 0 and oi_chg < 0:
        return "Short Covering"
    return "Long Unwinding"


def learn_step(con, symbol):
    if symbol in STRIKE_STEP:
        return STRIKE_STEP[symbol]
    if symbol not in _step_cache:
        ks = [r[0] for r in con.execute("SELECT DISTINCT strike FROM snap WHERE symbol=? ORDER BY strike LIMIT 60", (symbol,))]
        diffs = [b - a for a, b in zip(ks, ks[1:]) if b > a]
        if not diffs:
            return 20
        _step_cache[symbol] = min(diffs)
    return _step_cache[symbol]


def stock_list():
    if CONFIG["demo"]:
        return FALLBACK_STOCKS
    if _stock_cache["list"] and time.time() - _stock_cache["t"] < 6 * 3600:
        return _stock_cache["list"]
    try:
        d = NSEClient().get("/api/master-quote")
        lst = sorted({x for x in d if isinstance(x, str) and x not in INDEX_SYMS and x not in BSE_SYMS})
        if len(lst) > 20:
            _stock_cache.update(t=time.time(), list=lst)
            return lst
    except Exception:
        pass
    return _stock_cache["list"] or FALLBACK_STOCKS


@app.get("/api/symbols")
def api_symbols():
    return jsonify(indices=[{"s": x, "ok": True} for x in INDEX_SYMS] + [{"s": x, "ok": False} for x in BSE_SYMS],
                   stocks=stock_list())


@app.get("/api/meta")
def api_meta():
    symbol = request.args.get("symbol", "NIFTY").upper()
    p = ensure_poller(symbol)
    with db_lock, db() as con:
        days = [r["day"] for r in con.execute(
            "SELECT DISTINCT day FROM spot WHERE symbol=? ORDER BY day DESC LIMIT 60", (symbol,))]
        day = request.args.get("day") or (days[0] if days else None)
        times = [r["ts"] for r in con.execute(
            "SELECT ts FROM spot WHERE symbol=? AND day=? ORDER BY ts", (symbol, day))] if day else []
        learn_step(con, symbol)
        e = con.execute("SELECT list FROM expiries WHERE symbol=?", (symbol,)).fetchone()
        exps = [x for x in con.execute(
            "SELECT DISTINCT expiry FROM snap WHERE symbol=? AND day=?", (symbol, day))] if day else []
    exp_list = e["list"].split(",") if e else [x[0] for x in exps]
    return jsonify(symbol=symbol, days=days, day=day, times=times, expiries=exp_list,
                   status=p.status, demo=CONFIG["demo"], step=_step_cache.get(symbol) or STRIKE_STEP.get(symbol, 20))


@app.get("/api/oi")
def api_oi():
    a = request.args
    symbol, expiry, day = a.get("symbol", "NIFTY").upper(), a.get("expiry", "ALL"), a.get("day")
    t_from, t_to = a.get("from", type=int), a.get("to", type=int)
    lite = a.get("lite") == "1"  # totals only, used by the timeframe summary
    with db_lock, db() as con:
        times = [r["ts"] for r in con.execute(
            "SELECT ts FROM spot WHERE symbol=? AND day=? ORDER BY ts", (symbol, day))]
        if not times:
            return jsonify(error="No data yet for this day. Keep the app running during market hours.")
        to_ts = max([t for t in times if t <= (t_to or times[-1])] or [times[0]])
        from_ts = None
        if t_from:
            cands = [t for t in times if t <= t_from]
            from_ts = cands[-1] if cands else times[0]
            if from_ts >= to_ts:
                from_ts = None
        now = load_chain(con, symbol, day, expiry, to_ts)
        then = load_chain(con, symbol, day, expiry, from_ts) if from_ts else None
        spot = con.execute("SELECT spot FROM spot WHERE symbol=? AND ts=?", (symbol, to_ts)).fetchone()["spot"]
        spot_from = con.execute("SELECT spot FROM spot WHERE symbol=? AND ts=?", (symbol, from_ts or times[0])).fetchone()["spot"]
        trend = [] if lite else con.execute(
            "SELECT s.ts, s.spot, SUM(n.pe_oi) p, SUM(n.ce_oi) c, SUM(n.pe_chg) pc, SUM(n.ce_chg) cc "
            "FROM spot s JOIN snap n ON n.ts=s.ts AND n.symbol=s.symbol "
            "WHERE s.symbol=? AND s.day=? AND s.ts<=? {} GROUP BY s.ts ORDER BY s.ts".format(
                "" if expiry == "ALL" else "AND n.expiry=?"),
            (symbol, day, to_ts) if expiry == "ALL" else (symbol, day, to_ts, expiry)).fetchall()

    rows = []
    for k in sorted(now):
        r = now[k]
        if then is not None:
            o = then.get(k, {"ce_oi": r["ce_oi"], "pe_oi": r["pe_oi"], "ce_ltp": r["ce_ltp"], "pe_ltp": r["pe_ltp"]})
            ce_chg, pe_chg = r["ce_oi"] - o["ce_oi"], r["pe_oi"] - o["pe_oi"]
            ce_pchg, pe_pchg = r["ce_ltp"] - o["ce_ltp"], r["pe_ltp"] - o["pe_ltp"]
        else:  # from market open: use NSE's own change-in-OI
            ce_chg, pe_chg = r["ce_chg"], r["pe_chg"]
            ce_pchg = pe_pchg = 0
        rows.append({"strike": k, "ce_oi": r["ce_oi"], "pe_oi": r["pe_oi"], "ce_chg": ce_chg, "pe_chg": pe_chg,
                     "ce_vol": r["ce_vol"], "pe_vol": r["pe_vol"], "ce_ltp": r["ce_ltp"], "pe_ltp": r["pe_ltp"],
                     "ce_build": buildup(ce_pchg, ce_chg) if then is not None else ("Writing" if ce_chg > 0 else "Unwinding"),
                     "pe_build": buildup(pe_pchg, pe_chg) if then is not None else ("Writing" if pe_chg > 0 else "Unwinding")})

    tot_ce, tot_pe = sum(r["ce_oi"] for r in rows), sum(r["pe_oi"] for r in rows)
    chg_ce, chg_pe = sum(r["ce_chg"] for r in rows), sum(r["pe_chg"] for r in rows)
    score = 0 if abs(chg_ce) + abs(chg_pe) == 0 else (chg_pe - chg_ce) / (abs(chg_ce) + abs(chg_pe)) * 100
    label = "Bullish" if score > 20 else "Bearish" if score < -20 else "Neutral"
    res = max(rows, key=lambda r: r["ce_oi"])["strike"] if rows else None
    sup = max(rows, key=lambda r: r["pe_oi"])["strike"] if rows else None
    return jsonify(
        to_ts=to_ts, from_ts=from_ts, spot=spot, spot_chg=round(spot - spot_from, 2), rows=rows,
        totals={"ce_oi": tot_ce, "pe_oi": tot_pe, "ce_chg": chg_ce, "pe_chg": chg_pe},
        pcr=round(tot_pe / tot_ce, 2) if tot_ce else None,
        chg_pcr=round(chg_pe / chg_ce, 2) if chg_ce > 0 else None,
        max_pain=None if lite else max_pain(now), resistance=res, support=sup,
        sentiment={"label": label, "score": round(score, 1)},
        trend=[{"ts": t["ts"], "spot": t["spot"], "pcr": round(t["p"] / t["c"], 3) if t["c"] else None,
                "pe_chg": t["pc"], "ce_chg": t["cc"]} for t in trend])



# ----------------------------------------------------------------- more analytics
RATE = 0.07


def _ncdf(x):
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def _npdf(x):
    return math.exp(-x * x / 2) / math.sqrt(2 * math.pi)


def greeks(S, K, T, iv, call):
    """Black-Scholes Greeks from the IV that NSE publishes (iv in %)."""
    if not (iv and iv > 0 and T > 0 and S > 0):
        return {"delta": 0, "gamma": 0, "theta": 0, "vega": 0}
    s, sq = iv / 100.0, math.sqrt(T)
    d1 = (math.log(S / K) + (RATE + s * s / 2) * T) / (s * sq)
    d2, pdf = d1 - s * sq, _npdf(d1)
    gamma, vega = pdf / (S * s * sq), S * pdf * sq / 100
    if call:
        delta = _ncdf(d1)
        theta = (-S * pdf * s / (2 * sq) - RATE * K * math.exp(-RATE * T) * _ncdf(d2)) / 365
    else:
        delta = _ncdf(d1) - 1
        theta = (-S * pdf * s / (2 * sq) + RATE * K * math.exp(-RATE * T) * _ncdf(-d2)) / 365
    return {"delta": delta, "gamma": gamma, "theta": theta, "vega": vega}


def years_to(expiry, ts):
    e = dt.datetime.strptime(expiry, "%d-%b-%Y").replace(hour=15, minute=30, tzinfo=IST)
    return max((e.timestamp() - ts) / (365 * 86400), 1 / (365 * 24))


def _ctx(con):
    a = request.args
    symbol, day, expiry = a.get("symbol", "NIFTY").upper(), a.get("day"), a.get("expiry", "ALL")
    times = [r["ts"] for r in con.execute("SELECT ts FROM spot WHERE symbol=? AND day=? ORDER BY ts", (symbol, day))]
    if not times:
        return None
    to = a.get("to", type=int)
    to_ts = max([t for t in times if t <= (to or times[-1])] or [times[0]])
    spot = con.execute("SELECT spot FROM spot WHERE symbol=? AND ts=?", (symbol, to_ts)).fetchone()["spot"]
    return symbol, day, expiry, to_ts, spot, a.get("lot", 1, type=float) or 1


def _rows_at(con, symbol, day, expiry, ts):
    q = ("SELECT expiry,strike,ce_oi,ce_chg,ce_vol,ce_ltp,pe_oi,pe_chg,pe_vol,pe_ltp,ce_iv,pe_iv "
         "FROM snap WHERE symbol=? AND day=? AND ts=?")
    args = [symbol, day, ts]
    if expiry != "ALL":
        q += " AND expiry=?"
        args.append(expiry)
    return [dict(r) for r in con.execute(q, args)]


def _agg(rows):
    m = {}
    for r in rows:
        o = m.setdefault(r["strike"], dict(ce_oi=0, pe_oi=0, ce_chg=0, pe_chg=0, ce_vol=0, pe_vol=0))
        for f in o:
            o[f] += r[f] or 0
    return m


def _series(con, symbol, day, expiry, to_ts):
    q = ("SELECT ts,strike,SUM(ce_oi),SUM(pe_oi),SUM(ce_vol),SUM(pe_vol),SUM(ce_chg),SUM(pe_chg) FROM snap "
         "WHERE symbol=? AND day=? AND ts<=? {} GROUP BY ts,strike ORDER BY ts")
    args = [symbol, day, to_ts]
    if expiry != "ALL":
        args.append(expiry)
    out = {}
    for r in con.execute(q.format("" if expiry == "ALL" else "AND expiry=?"), args):
        out.setdefault(r[0], {})[r[1]] = dict(ce_oi=r[2], pe_oi=r[3], ce_vol=r[4], pe_vol=r[5], ce_chg=r[6], pe_chg=r[7])
    spots = {r["ts"]: r["spot"] for r in con.execute(
        "SELECT ts,spot FROM spot WHERE symbol=? AND day=? AND ts<=?", (symbol, day, to_ts))}
    return out, spots


def _pcr(m):
    s = lambda f: sum(r[f] for r in m.values())
    c, p, cc, pc, cv, pv = s("ce_oi"), s("pe_oi"), s("ce_chg"), s("pe_chg"), s("ce_vol"), s("pe_vol")
    return {"pcr_oi": round(p / c, 2) if c else None, "pcr_chg": round(pc / cc, 2) if cc > 0 else None,
            "pcr_vol": round(pv / cv, 2) if cv else None}


def _pain_curve(m):
    ks = sorted(m)
    return [{"strike": k, "pain": sum(m[s]["ce_oi"] * max(0, k - s) + m[s]["pe_oi"] * max(0, s - k) for s in ks)} for k in ks]


def _mp(curve):
    return min(curve, key=lambda r: r["pain"])["strike"] if curve else None


def _expiries_at(con, symbol, day, ts):
    return [r[0] for r in con.execute(
        "SELECT DISTINCT expiry FROM snap WHERE symbol=? AND day=? AND ts=?", (symbol, day, ts))]


def _sorted_exp(exps):
    return sorted(exps, key=lambda e: dt.datetime.strptime(e, "%d-%b-%Y"))


@app.get("/api/pcr")
def api_pcr():
    with db_lock, db() as con:
        c = _ctx(con)
        if not c:
            return jsonify(error="No data yet for this day.")
        symbol, day, expiry, to_ts, spot, lot = c
        ser, spots = _series(con, symbol, day, expiry, to_ts)
        trend = [{"ts": t, "spot": spots.get(t), **_pcr(m)} for t, m in ser.items()]
        by_exp = [{"expiry": e, **_pcr(_agg(_rows_at(con, symbol, day, e, to_ts)))}
                  for e in _sorted_exp(_expiries_at(con, symbol, day, to_ts))]
    return jsonify(trend=trend, now=trend[-1], by_expiry=by_exp, spot=spot)


@app.get("/api/maxpain")
def api_maxpain():
    with db_lock, db() as con:
        c = _ctx(con)
        if not c:
            return jsonify(error="No data yet for this day.")
        symbol, day, expiry, to_ts, spot, lot = c
        ser, spots = _series(con, symbol, day, expiry, to_ts)
        trend = [{"ts": t, "spot": spots.get(t), "mp": _mp(_pain_curve(m))} for t, m in ser.items()]
        curve = _pain_curve(ser[to_ts]) if to_ts in ser else []
        by_exp = []
        for e in _sorted_exp(_expiries_at(con, symbol, day, to_ts)):
            by_exp.append({"expiry": e, "mp": _mp(_pain_curve(_agg(_rows_at(con, symbol, day, e, to_ts))))})
    return jsonify(trend=trend, mp=_mp(curve), spot=spot, by_expiry=by_exp,
                   curve=[{"strike": r["strike"], "pain": r["pain"] * lot} for r in curve])


@app.get("/api/gex")
def api_gex():
    with db_lock, db() as con:
        c = _ctx(con)
        if not c:
            return jsonify(error="No data yet for this day.")
        symbol, day, expiry, to_ts, spot, lot = c
        rows = _rows_at(con, symbol, day, expiry, to_ts)
    by = {}
    for r in rows:
        T = years_to(r["expiry"], to_ts)
        gc = greeks(spot, r["strike"], T, r["ce_iv"], True)["gamma"] * (r["ce_oi"] or 0) * lot * spot * spot * 0.01
        gp = -greeks(spot, r["strike"], T, r["pe_iv"], False)["gamma"] * (r["pe_oi"] or 0) * lot * spot * spot * 0.01
        o = by.setdefault(r["strike"], {"strike": r["strike"], "call_gex": 0, "put_gex": 0})
        o["call_gex"] += gc
        o["put_gex"] += gp
    out = sorted(by.values(), key=lambda x: x["strike"])
    for o in out:
        o["net"] = o["call_gex"] + o["put_gex"]
    flip, cum = None, 0
    for o in out:
        prev, cum = cum, cum + o["net"]
        if flip is None and prev != 0 and (prev < 0) != (cum < 0):
            flip = o["strike"]
    return jsonify(rows=out, spot=spot, total=sum(o["net"] for o in out), flip=flip,
                   call_wall=max(out, key=lambda o: o["call_gex"])["strike"] if out else None,
                   put_wall=min(out, key=lambda o: o["put_gex"])["strike"] if out else None)


@app.get("/api/chain")
def api_chain():
    with db_lock, db() as con:
        c = _ctx(con)
        if not c:
            return jsonify(error="No data yet for this day.")
        symbol, day, expiry, to_ts, spot, lot = c
        if expiry == "ALL":
            exps = _sorted_exp(_expiries_at(con, symbol, day, to_ts))
            expiry = exps[0] if exps else "ALL"
        rows = _rows_at(con, symbol, day, expiry, to_ts)
    T = years_to(expiry, to_ts) if expiry != "ALL" else 0.01
    out = []
    for r in sorted(rows, key=lambda x: x["strike"]):
        gc, gp = greeks(spot, r["strike"], T, r["ce_iv"], True), greeks(spot, r["strike"], T, r["pe_iv"], False)
        out.append({**r, **{"ce_" + k: v for k, v in gc.items()}, **{"pe_" + k: v for k, v in gp.items()}})
    return jsonify(expiry=expiry, spot=spot, rows=out, pcr=_pcr(_agg(rows))["pcr_oi"])


@app.get("/api/multi")
def api_multi():
    with db_lock, db() as con:
        c = _ctx(con)
        if not c:
            return jsonify(error="No data yet for this day.")
        symbol, day, expiry, to_ts, spot, lot = c
        ser, _ = _series(con, symbol, day, expiry, to_ts)
    step = _step_cache.get(symbol) or STRIKE_STEP.get(symbol, 20)
    atm = round(spot / step) * step
    last = ser[to_ts] if to_ts in ser else {}
    available = [k for k in sorted(last) if abs(k - atm) <= 12 * step]
    asked = [float(x) for x in request.args.get("strikes", "").split(",") if x.strip()]
    chosen = [k for k in asked if k in last][:6] or [k for k in (atm - step, atm, atm + step) if k in last]
    times = list(ser)
    series = {str(int(k)): {f: [ser[t].get(k, {}).get(f, 0) for t in times]
                            for f in ("ce_oi", "pe_oi", "ce_vol", "pe_vol", "ce_chg", "pe_chg")} for k in chosen}
    return jsonify(times=times, strikes=[int(k) for k in chosen], available=[int(k) for k in available], series=series)


@app.get("/")
def index():
    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "dashboard.html"), encoding="utf-8") as f:
        return Response(f.read(), mimetype="text/html")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--demo", action="store_true", help="use generated data instead of NSE")
    ap.add_argument("--interval", type=int, default=30, help="seconds between NSE fetches (min 30)")
    ap.add_argument("--expiries", type=int, default=3, help="how many nearest expiries to track")
    ap.add_argument("--port", type=int, default=5000)
    args = ap.parse_args()
    CONFIG.update(demo=args.demo, interval=max(30, args.interval), expiries_to_track=args.expiries)
    if args.demo:
        DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "oi_demo.db")
    _t = socket.socket()
    if _t.connect_ex(("127.0.0.1", args.port)) == 0:
        print(f"\n  STOP: another copy of this app is already running on port {args.port}.")
        print("  Close ALL other black windows (or end 'python' in Task Manager), then start again.\n")
        sys.exit(1)
    _t.close()
    init_db()
    ensure_poller("NIFTY")
    print(f"\n  Open http://127.0.0.1:{args.port} in your browser  ({'DEMO' if args.demo else 'LIVE NSE'} mode)\n")
    app.run(host="127.0.0.1", port=args.port, debug=False, threaded=True)

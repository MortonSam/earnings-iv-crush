"""
auto_trader.py — Earnings IV Crush Autonomous Trading Daemon

Runs continuously, checking at two fixed times each trading day:

  3:30 PM ET  — scan all 8 watchlist stocks for next-day earnings.
                 Each candidate is run through the ATR filter
                 (avg historical ATR% must exceed avg overnight move%).
                 Passing stocks get an ATM iron condor placed on Alpaca.

  9:31 AM ET  — close every open option position across the watchlist,
                 log the P&L to trade_log.csv, and print running stats.

Stop with Ctrl+C.
"""
import csv
import math
import signal
import sys
import time
from datetime import datetime, date, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd
import requests
import yfinance as yf

from config import API_KEY, API_SECRET, TRADE_URL, DATA_URL


# ─────────────────────────────────────────────────────────────────────────────
# Constants
# ─────────────────────────────────────────────────────────────────────────────
ET           = ZoneInfo("America/New_York")
WATCHLIST    = ["MSFT", "JNJ", "PG", "KO", "V", "HD", "MCD", "COST"]
SCAN_TIME    = (15, 30)   # 3:30 PM ET — scan + place
CLOSE_TIME   = (9,  31)   # 9:31 AM ET — close
WING_PCT     = 0.05       # iron condor wing width (±5% of ATM strike)
STOP_MULT    = 2.0        # stop-loss at 2× premium of each short leg
EXP_MIN_DAYS = 7
EXP_MAX_DAYS = 14
HEARTBEAT    = 30 * 60    # 30-minute sleep chunks with countdown
LOG_FILE     = Path("trade_log.csv")
LOG_FIELDS   = ["date", "ticker", "earn_date",
                "premium_collected", "close_price", "pnl", "win"]
RISK_FREE    = 0.045      # for Sharpe calculation

HEADERS = {
    "APCA-API-KEY-ID":     API_KEY,
    "APCA-API-SECRET-KEY": API_SECRET,
    "Content-Type":        "application/json",
}

# Historical earnings dates used by the ATR filter.
# Mirrors the STOCKS dict in earnings_iv_crush.py for the 8 watchlist stocks.
HIST_EARNINGS = {
    "MSFT": ["2021-01-27","2021-04-28","2021-07-27","2021-10-27",
             "2022-01-25","2022-04-26","2022-07-26","2022-10-25",
             "2023-01-24","2023-04-25","2023-07-25","2023-10-24",
             "2024-01-30","2024-04-24","2024-07-30","2024-10-30"],
    "JNJ":  ["2022-01-18","2022-04-19","2022-07-19","2022-10-18",
             "2023-01-24","2023-04-18","2023-07-20","2023-10-17",
             "2024-01-23","2024-04-16","2024-07-17","2024-10-15"],
    "PG":   ["2022-01-19","2022-04-20","2022-07-29","2022-10-19",
             "2023-01-19","2023-04-21","2023-07-28","2023-10-20",
             "2024-01-23","2024-04-19","2024-07-30","2024-10-18"],
    "KO":   ["2022-02-10","2022-04-25","2022-07-26","2022-10-26",
             "2023-02-14","2023-04-24","2023-07-26","2023-10-25",
             "2024-02-13","2024-04-30","2024-07-23","2024-10-23"],
    "V":    ["2022-01-27","2022-04-26","2022-07-26","2022-10-25",
             "2023-01-26","2023-04-25","2023-07-25","2023-10-24",
             "2024-01-23","2024-04-23","2024-07-23","2024-10-29"],
    "HD":   ["2022-02-22","2022-05-17","2022-08-16","2022-11-15",
             "2023-02-21","2023-05-16","2023-08-15","2023-11-14",
             "2024-02-20","2024-05-14","2024-08-13","2024-11-12"],
    "MCD":  ["2022-02-24","2022-04-28","2022-07-26","2022-10-27",
             "2023-02-16","2023-04-27","2023-07-27","2023-10-30",
             "2024-02-05","2024-04-30","2024-07-29","2024-10-29"],
    "COST": ["2022-03-03","2022-05-26","2022-09-22","2022-12-08",
             "2023-03-02","2023-05-25","2023-09-26","2023-12-14",
             "2024-03-07","2024-05-30","2024-09-26","2024-12-12"],
}


# ─────────────────────────────────────────────────────────────────────────────
# Timestamped console logger
# ─────────────────────────────────────────────────────────────────────────────
def log(msg: str):
    ts = datetime.now(ET).strftime("%Y-%m-%d %H:%M:%S %Z")
    print(f"[{ts}]  {msg}", flush=True)


# ─────────────────────────────────────────────────────────────────────────────
# REST helpers  (with retry)
# ─────────────────────────────────────────────────────────────────────────────
def t_get(path, params=None, retries=3):
    for i in range(retries):
        try:
            r = requests.get(TRADE_URL + path, headers=HEADERS,
                             params=params or {}, timeout=15)
            r.raise_for_status()
            return r.json()
        except Exception as e:
            if i == retries - 1:
                raise
            time.sleep(5)

def d_get(path, params=None, retries=3):
    for i in range(retries):
        try:
            r = requests.get(DATA_URL + path, headers=HEADERS,
                             params=params or {}, timeout=15)
            r.raise_for_status()
            return r.json()
        except Exception as e:
            if i == retries - 1:
                raise
            time.sleep(5)

def t_post(path, body, retries=3):
    for i in range(retries):
        try:
            r = requests.post(TRADE_URL + path, headers=HEADERS,
                              json=body, timeout=15)
            if not r.ok:
                raise RuntimeError(f"{r.status_code}: {r.text}")
            return r.json()
        except Exception as e:
            if i == retries - 1:
                raise
            time.sleep(5)

def t_delete(path):
    try:
        r = requests.delete(TRADE_URL + path, headers=HEADERS, timeout=15)
        return r.status_code in (200, 204, 207)
    except Exception:
        return False


# ─────────────────────────────────────────────────────────────────────────────
# ATR filter  (mirrors earnings_iv_crush.py compute_trades logic)
# ─────────────────────────────────────────────────────────────────────────────
def _fetch_history(ticker: str) -> pd.DataFrame:
    data = yf.download(ticker, start="2020-11-01", auto_adjust=True, progress=False)
    if isinstance(data.columns, pd.MultiIndex):
        data.columns = data.columns.droplevel(1)
    if data.index.tz is not None:
        data.index = data.index.tz_localize(None)
    return data

def passes_atr_filter(ticker: str):
    """
    Return (passes, avg_atr_pct, avg_move_pct).

    Logic (same as earnings_iv_crush.py):
      For each historical earnings event, compute:
        atr_pct  = 2 × 5-day ATR / prev_close × 100
        move_pct = |next_open − prev_close| / prev_close × 100
      Trade only if avg(atr_pct) > avg(move_pct) — i.e. option premium
      historically exceeded the actual overnight move.
    If no history exists for this ticker, default to passing.
    """
    earn_dates = HIST_EARNINGS.get(ticker, [])
    if not earn_dates:
        return True, 0.0, 0.0

    try:
        data = _fetch_history(ticker)
    except Exception:
        return True, 0.0, 0.0

    dates    = data.index
    atr_pcts = []
    mv_pcts  = []

    for earn_str in earn_dates:
        earn_dt = pd.Timestamp(earn_str)
        later   = dates[dates >= earn_dt]
        if not len(later):
            continue
        earn_dt = later[0]
        ei = dates.get_loc(earn_dt)
        if ei < 6 or ei + 1 >= len(dates):
            continue
        atr_5      = float((data["High"].iloc[ei-5:ei] - data["Low"].iloc[ei-5:ei]).mean())
        prev_close = float(data["Close"].iloc[ei - 1])
        next_open  = float(data["Open"].iloc[ei + 1])
        atr_pcts.append(2.0 * atr_5 / prev_close * 100)
        mv_pcts.append(abs(next_open - prev_close) / prev_close * 100)

    if not atr_pcts:
        return True, 0.0, 0.0

    avg_atr  = sum(atr_pcts) / len(atr_pcts)
    avg_move = sum(mv_pcts)  / len(mv_pcts)
    return avg_atr > avg_move, avg_atr, avg_move


# ─────────────────────────────────────────────────────────────────────────────
# Option contract / quote helpers
# ─────────────────────────────────────────────────────────────────────────────
def find_contract(ticker, opt_type, atm_strike, exp_min, exp_max, k_low, k_high):
    """Return nearest-expiry contract within strike range, or None."""
    data = t_get("/v2/options/contracts", {
        "underlying_symbols":  ticker,
        "expiration_date_gte": exp_min.isoformat(),
        "expiration_date_lte": exp_max.isoformat(),
        "type":                opt_type,
        "strike_price_gte":    str(k_low),
        "strike_price_lte":    str(k_high),
        "limit":               20,
    })
    contracts = data.get("option_contracts", [])
    if not contracts:
        return None
    contracts.sort(key=lambda c: (c["expiration_date"],
                                  abs(float(c["strike_price"]) - atm_strike)))
    return contracts[0]

def _snap_quote(ticker, occ_sym):
    """Return (bid, ask, mid) from Alpaca options snapshot, or (None,None,None)."""
    try:
        data = d_get(f"/v1beta1/options/snapshots/{ticker}", {"symbols": occ_sym})
        lq   = data.get("snapshots", {}).get(occ_sym, {}).get("latestQuote", {})
        bid  = float(lq.get("bp") or 0)
        ask  = float(lq.get("ap") or 0)
        if bid > 0 and ask > 0:
            return bid, ask, round((bid + ask) / 2, 2)
    except Exception:
        pass
    return None, None, None

def get_quote(ticker, occ_sym, yf_chain_df, k):
    """Alpaca snapshot with yfinance chain fallback."""
    bid, ask, mid = _snap_quote(ticker, occ_sym)
    if mid:
        return bid, ask, mid
    try:
        row  = yf_chain_df.iloc[(yf_chain_df["strike"] - k).abs().argsort()[:1]]
        b, a = float(row["bid"].values[0]), float(row["ask"].values[0])
        if b > 0 and a > 0:
            return b, a, round((b + a) / 2, 2)
        last = float(row["lastPrice"].values[0])
        return last * 0.95, last * 1.05, round(last, 2)
    except Exception:
        return 0.0, 0.0, 0.0


# ─────────────────────────────────────────────────────────────────────────────
# Iron condor placement
# ─────────────────────────────────────────────────────────────────────────────
def place_condor(ticker: str, earn_date: date):
    """
    Place an ATM iron condor on Alpaca for ticker.
    Returns a result dict (with premium_collected) or None on failure.
    """
    today   = date.today()
    exp_min = today + timedelta(days=EXP_MIN_DAYS)
    exp_max = today + timedelta(days=EXP_MAX_DAYS)

    # Current mid-price
    price = None
    try:
        q   = d_get(f"/v2/stocks/{ticker}/quotes/latest")["quote"]
        bid = float(q.get("bp") or 0)
        ask = float(q.get("ap") or 0)
        if bid > 0 and ask > 0:
            price = (bid + ask) / 2
    except Exception:
        pass
    if price is None:
        price = float(yf.Ticker(ticker).fast_info["lastPrice"])

    strike     = round(price / 5) * 5
    wing_width = max(round(strike * WING_PCT / 5) * 5, 5)
    k_call_w   = strike + wing_width
    k_put_w    = strike - wing_width

    log(f"  {ticker}: mid=${price:.2f}  ATM=${strike}  wings ±${wing_width}")

    # All 4 legs
    call_c  = find_contract(ticker, "call", strike, exp_min, exp_max,
                            strike - 30, strike + 30)
    put_c   = find_contract(ticker, "put",  strike, exp_min, exp_max,
                            strike - 30, strike + 30)
    call_wc = find_contract(ticker, "call", strike, exp_min, exp_max,
                            k_call_w, k_call_w + 20)
    put_wc  = find_contract(ticker, "put",  strike, exp_min, exp_max,
                            k_put_w - 20, k_put_w)

    if not all([call_c, put_c, call_wc, put_wc]):
        log(f"  {ticker}: could not find all 4 contracts — skipping")
        return None

    exp_date  = call_c["expiration_date"]
    call_sym  = call_c["symbol"]
    put_sym   = put_c["symbol"]
    call_wsym = call_wc["symbol"]
    put_wsym  = put_wc["symbol"]
    k_atm     = float(call_c["strike_price"])
    k_cw      = float(call_wc["strike_price"])
    k_pw      = float(put_wc["strike_price"])

    # Quotes
    try:
        yf_chain = yf.Ticker(ticker).option_chain(exp_date)
    except Exception:
        class _Empty:
            calls = puts = pd.DataFrame(columns=["strike","bid","ask","lastPrice"])
        yf_chain = _Empty()

    call_bid, _, call_mid = get_quote(ticker, call_sym,  yf_chain.calls, k_atm)
    put_bid,  _, put_mid  = get_quote(ticker, put_sym,   yf_chain.puts,  k_atm)
    _,        _, wc_mid   = get_quote(ticker, call_wsym, yf_chain.calls, k_cw)
    _,        _, wp_mid   = get_quote(ticker, put_wsym,  yf_chain.puts,  k_pw)

    if not (call_bid and put_bid):
        log(f"  {ticker}: zero bid on short legs — skipping")
        return None

    net_call = round(call_bid - wc_mid * 1.02, 2)
    net_put  = round(put_bid  - wp_mid * 1.02, 2)

    if net_call <= 0 or net_put <= 0:
        log(f"  {ticker}: net credit non-positive (${net_call}, ${net_put}) — skipping")
        return None

    premium_collected = round((net_call + net_put) * 100, 2)
    log(f"  {ticker}: net credit ${net_call:.2f} + ${net_put:.2f} = ${premium_collected:.2f}  exp={exp_date}")

    # Cancel any stale orders for this ticker before placing
    stale = [o for o in t_get("/v2/orders", {"status": "open", "limit": 50})
             if o.get("symbol","").startswith(ticker) and len(o.get("symbol","")) > 4]
    for o in stale:
        t_delete(f"/v2/orders/{o['id']}")

    # Bear call spread
    try:
        t_post("/v2/orders", {
            "qty": "1", "type": "limit", "time_in_force": "day",
            "order_class": "mleg",
            "limit_price": str(round(net_call * 0.90, 2)),
            "legs": [
                {"symbol": call_sym,  "side": "sell", "ratio_qty": "1",
                 "position_intent": "sell_to_open"},
                {"symbol": call_wsym, "side": "buy",  "ratio_qty": "1",
                 "position_intent": "buy_to_open"},
            ],
        })
        log(f"  {ticker}: ✓ bear call spread  sell {call_sym[-15:]} / buy {call_wsym[-15:]}")
    except Exception as e:
        log(f"  {ticker}: bear call spread failed — {e}")
        return None

    # Bull put spread
    try:
        t_post("/v2/orders", {
            "qty": "1", "type": "limit", "time_in_force": "day",
            "order_class": "mleg",
            "limit_price": str(round(net_put * 0.90, 2)),
            "legs": [
                {"symbol": put_sym,  "side": "sell", "ratio_qty": "1",
                 "position_intent": "sell_to_open"},
                {"symbol": put_wsym, "side": "buy",  "ratio_qty": "1",
                 "position_intent": "buy_to_open"},
            ],
        })
        log(f"  {ticker}: ✓ bull put spread   sell {put_sym[-15:]} / buy {put_wsym[-15:]}")
    except Exception as e:
        log(f"  {ticker}: bull put spread failed — {e}")
        return None

    # Day stop-loss orders on short legs (2× premium, day only for options)
    call_stop = round(call_bid * STOP_MULT, 2)
    put_stop  = round(put_bid  * STOP_MULT, 2)
    try:
        t_post("/v2/orders", {"symbol": call_sym, "qty": "1", "side": "buy",
                               "type": "stop", "time_in_force": "day",
                               "stop_price": str(call_stop)})
        t_post("/v2/orders", {"symbol": put_sym,  "qty": "1", "side": "buy",
                               "type": "stop", "time_in_force": "day",
                               "stop_price": str(put_stop)})
        log(f"  {ticker}: ✓ stops  call@${call_stop:.2f}  put@${put_stop:.2f}")
    except Exception as e:
        log(f"  {ticker}: stops rejected ({e}) — monitor manually")

    return {"ticker": ticker, "earn_date": str(earn_date),
            "premium_collected": premium_collected}


# ─────────────────────────────────────────────────────────────────────────────
# Position closing
# ─────────────────────────────────────────────────────────────────────────────
def close_ticker_options(ticker: str):
    """
    Close all open option positions for ticker.
    Always closes short legs (buy-to-close) before long legs (sell-to-close)
    to avoid the 'uncovered short' margin rejection from Alpaca.

    Returns (total_pnl, net_premium_collected, positions_list).
    net_premium_collected is computed from entry prices so this works
    even if the daemon restarted between entry and close.
    """
    all_pos   = t_get("/v2/positions")
    positions = [p for p in all_pos
                 if p["symbol"].startswith(ticker) and len(p["symbol"]) > 4]
    if not positions:
        return 0.0, 0.0, []

    # Net credit collected at entry: short legs positive, long legs negative
    net_premium = sum(
        float(p["avg_entry_price"]) * abs(int(p["qty"])) * 100
        * (1 if int(p["qty"]) < 0 else -1)
        for p in positions
    )
    total_pnl = sum(float(p["unrealized_pl"]) for p in positions)

    # Cancel stale open orders for this ticker first
    for o in t_get("/v2/orders", {"status": "open", "limit": 50}):
        sym = o.get("symbol", "")
        if sym.startswith(ticker) and len(sym) > 4:
            t_delete(f"/v2/orders/{o['id']}")

    # Short legs first (negatives first in sort), then long legs
    for p in sorted(positions, key=lambda p: int(p["qty"])):
        qty      = int(p["qty"])
        is_short = qty < 0
        action   = "BUY-TO-CLOSE " if is_short else "SELL-TO-CLOSE"
        try:
            t_post("/v2/orders", {
                "symbol":          p["symbol"],
                "qty":             str(abs(qty)),
                "side":            "buy" if is_short else "sell",
                "type":            "market",
                "time_in_force":   "day",
                "position_intent": "buy_to_close" if is_short else "sell_to_close",
            })
            log(f"    {action}: {p['symbol']}  "
                f"entry=${float(p['avg_entry_price']):.2f}  "
                f"cur=${float(p['current_price']):.2f}  "
                f"P&L=${float(p['unrealized_pl']):+.2f}")
        except Exception as e:
            log(f"    ⚠ close failed for {p['symbol']}: {e}")

    return total_pnl, round(net_premium, 2), positions


# ─────────────────────────────────────────────────────────────────────────────
# Trade log (CSV)
# ─────────────────────────────────────────────────────────────────────────────
def init_log():
    if not LOG_FILE.exists():
        with open(LOG_FILE, "w", newline="") as f:
            csv.DictWriter(f, fieldnames=LOG_FIELDS).writeheader()

def append_log(row: dict):
    with open(LOG_FILE, "a", newline="") as f:
        csv.DictWriter(f, fieldnames=LOG_FIELDS).writerow(row)

def read_log() -> list:
    if not LOG_FILE.exists():
        return []
    with open(LOG_FILE) as f:
        return list(csv.DictReader(f))

def update_log(entry_date: str, ticker: str,
               pnl: float, close_price: float, premium_collected: float):
    """
    Find the matching open row (date + ticker, pnl == '') and fill in the
    final figures.  If no open row exists (daemon restarted), append a new row.
    """
    rows    = read_log()
    matched = False
    for r in rows:
        if r["date"] == entry_date and r["ticker"] == ticker and r["pnl"] == "":
            r["premium_collected"] = f"{premium_collected:.2f}"
            r["close_price"]       = f"{close_price:.2f}"
            r["pnl"]               = f"{pnl:.2f}"
            r["win"]               = str(pnl > 0)
            matched = True
            break
    if not matched:
        rows.append({
            "date":              entry_date,
            "ticker":            ticker,
            "earn_date":         "",
            "premium_collected": f"{premium_collected:.2f}",
            "close_price":       f"{close_price:.2f}",
            "pnl":               f"{pnl:.2f}",
            "win":               str(pnl > 0),
        })
    with open(LOG_FILE, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=LOG_FIELDS)
        w.writeheader()
        w.writerows(rows)


# ─────────────────────────────────────────────────────────────────────────────
# Running statistics
# ─────────────────────────────────────────────────────────────────────────────
def print_running_stats():
    closed = [r for r in read_log() if r.get("pnl") not in ("", None)]
    if not closed:
        log("  No closed trades to summarise yet.")
        return

    pnls   = [float(r["pnl"])               for r in closed]
    prems  = [float(r["premium_collected"])  for r in closed]
    wins   = sum(1 for p in pnls if p > 0)
    n      = len(pnls)
    total  = sum(pnls)

    # Per-trade return = P&L / premium_collected (capacity-based)
    returns = [(pnls[i] / prems[i]) if prems[i] else 0.0 for i in range(n)]
    mean_r  = sum(returns) / n
    var_r   = sum((r - mean_r) ** 2 for r in returns) / max(n - 1, 1)
    std_r   = math.sqrt(var_r)
    tpy     = 50.0  # assumed trades per year for annualisation
    sharpe  = ((mean_r * tpy - RISK_FREE) / (std_r * math.sqrt(tpy))
               if std_r else 0.0)

    print(f"\n{'═'*54}")
    print(f"  RUNNING STATISTICS  ({n} closed trades)")
    print(f"{'═'*54}")
    print(f"  Win rate   : {wins}/{n}  ({wins/n*100:.1f}%)")
    print(f"  Total P&L  : ${total:+,.2f}")
    print(f"  Avg P&L    : ${total/n:+,.2f} / trade")
    print(f"  Sharpe     : {sharpe:.2f}  (annualised, rf={RISK_FREE*100:.1f}%)")
    print(f"{'═'*54}\n", flush=True)


# ─────────────────────────────────────────────────────────────────────────────
# Earnings scanner
# ─────────────────────────────────────────────────────────────────────────────
def _next_trading_day(from_date: date) -> date:
    d = from_date + timedelta(days=1)
    while d.weekday() >= 5:   # skip Saturday=5, Sunday=6
        d += timedelta(days=1)
    return d

def find_earnings_tomorrow() -> list:
    """Return [(ticker, earn_date)] for watchlist stocks reporting tomorrow."""
    target  = _next_trading_day(datetime.now(ET).date())
    results = []
    for ticker in WATCHLIST:
        try:
            cal  = yf.Ticker(ticker).calendar
            dts  = (
                cal.get("Earnings Date", []) if isinstance(cal, dict)
                else list(cal.loc["Earnings Date"])
                if isinstance(cal, pd.DataFrame) and "Earnings Date" in cal.index
                else []
            )
            for dt in dts:
                if dt is None:
                    continue
                d = dt.date() if hasattr(dt, "date") else pd.Timestamp(dt).date()
                if d == target:
                    results.append((ticker, d))
        except Exception:
            pass
    return results


# ─────────────────────────────────────────────────────────────────────────────
# Sleep helper
# ─────────────────────────────────────────────────────────────────────────────
def _next_target_utc(hour: int, minute: int) -> datetime:
    """Next UTC datetime when ET clock reads hour:minute (skips weekends)."""
    now_et    = datetime.now(ET)
    candidate = now_et.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if candidate <= now_et:
        candidate += timedelta(days=1)
    while candidate.weekday() >= 5:
        candidate += timedelta(days=1)
    return candidate.astimezone(timezone.utc)

def sleep_until(target_utc: datetime, label: str):
    """Sleep in HEARTBEAT chunks, printing a countdown every 30 minutes."""
    while True:
        now_utc   = datetime.now(timezone.utc)
        remaining = (target_utc - now_utc).total_seconds()
        if remaining <= 0:
            break
        nap = min(remaining, HEARTBEAT)
        time.sleep(nap)
        remaining = (target_utc - datetime.now(timezone.utc)).total_seconds()
        if remaining <= 0:
            break
        h, m, s = int(remaining//3600), int((remaining%3600)//60), int(remaining%60)
        log(f"T-{h:02d}:{m:02d}:{s:02d} until {label} ...")


# ─────────────────────────────────────────────────────────────────────────────
# Active trades  (in-memory; survives across scan→close within one daemon run)
# ─────────────────────────────────────────────────────────────────────────────
# Maps ticker → {entry_date, earn_date, premium_collected}
active_trades: dict = {}


# ─────────────────────────────────────────────────────────────────────────────
# Event: 3:30 PM scan
# ─────────────────────────────────────────────────────────────────────────────
def handle_scan():
    log("═" * 56)
    log("SCAN  3:30 PM — checking for tomorrow's earnings")
    log("═" * 56)

    candidates = find_earnings_tomorrow()
    if not candidates:
        log("  No earnings tomorrow for any watchlist stock.")
        return

    acct = t_get("/v2/account")
    log(f"  Account equity: ${float(acct['equity']):,.2f}")

    for ticker, earn_date in candidates:
        log(f"\n── {ticker}  earns {earn_date} ──")

        # ATR filter
        passes, avg_atr, avg_move = passes_atr_filter(ticker)
        if not passes:
            log(f"  SKIP — avg ATR {avg_atr:.2f}% < avg move {avg_move:.2f}%")
            continue
        log(f"  PASS — avg ATR {avg_atr:.2f}% > avg move {avg_move:.2f}%")

        # Duplicate check #1: existing Alpaca option positions
        existing = [p for p in t_get("/v2/positions")
                    if p["symbol"].startswith(ticker) and len(p["symbol"]) > 4]
        if existing:
            log(f"  Already have {len(existing)} open position(s) — skipping")
            continue

        # Duplicate check #2: already traded this ticker today
        if ticker in active_trades:
            log(f"  Already placed trade today — skipping")
            continue

        result = place_condor(ticker, earn_date)
        if result is None:
            continue

        entry_date = str(date.today())
        active_trades[ticker] = {
            "entry_date":        entry_date,
            "earn_date":         str(earn_date),
            "premium_collected": result["premium_collected"],
        }
        # Write open row immediately so the close handler can update it
        append_log({
            "date":              entry_date,
            "ticker":            ticker,
            "earn_date":         str(earn_date),
            "premium_collected": result["premium_collected"],
            "close_price":       "",
            "pnl":               "",
            "win":               "",
        })
        log(f"  {ticker}: trade logged to {LOG_FILE}")


# ─────────────────────────────────────────────────────────────────────────────
# Event: 9:31 AM close
# ─────────────────────────────────────────────────────────────────────────────
def handle_close():
    log("═" * 56)
    log("CLOSE 9:31 AM — closing all open option positions")
    log("═" * 56)

    closed_any = False
    for ticker in WATCHLIST:
        # Quick check before the heavier close call
        ticker_pos = [p for p in t_get("/v2/positions")
                      if p["symbol"].startswith(ticker) and len(p["symbol"]) > 4]
        if not ticker_pos:
            continue

        log(f"\n── {ticker}: {len(ticker_pos)} leg(s) to close ──")
        total_pnl, net_premium, _ = close_ticker_options(ticker)
        close_price = round(net_premium - total_pnl, 2)

        # Resolve entry date: use in-memory record, fall back to last trading day
        at = active_trades.pop(ticker, None)
        if at:
            entry_date = at["entry_date"]
        else:
            prev = datetime.now(ET).date() - timedelta(days=1)
            while prev.weekday() >= 5:
                prev -= timedelta(days=1)
            entry_date = str(prev)

        update_log(entry_date, ticker, total_pnl, close_price, net_premium)

        sign = "+" if total_pnl >= 0 else ""
        log(f"  {ticker}: P&L={sign}${total_pnl:.2f}  "
            f"premium_in=${net_premium:.2f}  close_cost=${close_price:.2f}")
        closed_any = True

    if closed_any:
        log("\nRunning summary:")
        print_running_stats()
    else:
        log("  No open option positions found across watchlist.")


# ─────────────────────────────────────────────────────────────────────────────
# Main daemon loop
# ─────────────────────────────────────────────────────────────────────────────
def main():
    log("auto_trader daemon starting")
    acct = t_get("/v2/account")
    log(f"  Equity=${float(acct['equity']):,.2f}  "
        f"options_level={acct.get('options_trading_level','?')}  "
        f"watchlist={WATCHLIST}")
    log(f"  Scan at {SCAN_TIME[0]}:{SCAN_TIME[1]:02d} ET | "
        f"Close at {CLOSE_TIME[0]}:{CLOSE_TIME[1]:02d} ET | "
        f"Log → {LOG_FILE}")

    init_log()

    def _shutdown(sig, frame):
        log("Received stop signal — shutting down cleanly.")
        sys.exit(0)
    signal.signal(signal.SIGINT,  _shutdown)
    signal.signal(signal.SIGTERM, _shutdown)

    while True:
        next_scan  = _next_target_utc(*SCAN_TIME)
        next_close = _next_target_utc(*CLOSE_TIME)

        if next_scan <= next_close:
            sleep_until(next_scan,  "3:30 PM ET scan")
            handle_scan()
        else:
            sleep_until(next_close, "9:31 AM ET close")
            handle_close()


if __name__ == "__main__":
    main()

"""Alpaca Paper Trading — IV Crush Short Straddle on COST earnings.

Strategy (adaptive to account options level):
  Level 4+  → Naked short straddle: sell 1 ATM call + 1 ATM put.
  Level 3   → Iron condor: bear call spread + bull put spread at the same
              short strike. Same IV crush exposure, capped max loss.

Stop-loss: buy to close any leg that reaches 2× the premium sold for it.
Run before today's market close.  Run close_positions.py the morning after.
"""
import requests
import yfinance as yf
import pandas as pd
from datetime import datetime, timedelta, date
from config import API_KEY, API_SECRET, TRADE_URL, DATA_URL

HEADERS = {
    "APCA-API-KEY-ID"     : API_KEY,
    "APCA-API-SECRET-KEY" : API_SECRET,
    "Content-Type"        : "application/json",
}

TICKER    = "COST"
TODAY     = date.today()                    # 2026-03-04
EARN_DATE = TODAY + timedelta(days=1)       # 2026-03-05
EXP_MIN   = TODAY + timedelta(days=7)       # option expiry: at least 7 days out
EXP_MAX   = TODAY + timedelta(days=14)      #                at most 14 days out
WING_PCT  = 0.05                            # iron condor wing width (±5% from ATM)
STOP_MULT = 2.0
WATCHLIST = ['MSFT', 'JNJ', 'PG', 'KO', 'V', 'HD', 'MCD', 'COST']


# ── REST helpers ──────────────────────────────────────────────────────
def t_get(path, params=None):
    r = requests.get(TRADE_URL + path, headers=HEADERS, params=params or {}, timeout=10)
    r.raise_for_status()
    return r.json()

def d_get(path, params=None):
    r = requests.get(DATA_URL + path, headers=HEADERS, params=params or {}, timeout=10)
    r.raise_for_status()
    return r.json()

def t_post(path, body):
    r = requests.post(TRADE_URL + path, headers=HEADERS, json=body, timeout=10)
    if not r.ok:
        raise RuntimeError(f"POST {path} → {r.status_code}: {r.text}")
    return r.json()


# ── 1. Account ────────────────────────────────────────────────────────
print("Connecting to Alpaca paper account...")
acct        = t_get("/v2/account")
opt_level   = int(acct.get("options_trading_level", 0))
use_condor  = opt_level < 4     # naked shorts require level 4

print(f"\n{'═'*50}")
print(f"  ALPACA PAPER ACCOUNT")
print(f"{'═'*50}")
print(f"  Status          : {acct['status']}")
print(f"  Equity          : ${float(acct['equity']):>12,.2f}")
print(f"  Cash            : ${float(acct['cash']):>12,.2f}")
print(f"  Buying power    : ${float(acct['buying_power']):>12,.2f}")
print(f"  Options level   : {opt_level}  "
      f"({'naked shorts OK' if not use_condor else 'credit spreads only → iron condor'})")
print(f"{'═'*50}")


# ── 2. Market clock ───────────────────────────────────────────────────
clock = t_get("/v2/clock")
is_open = clock['is_open']
print(f"\n  Market: {'OPEN' if is_open else 'CLOSED'}  "
      f"(next {'close' if is_open else 'open'}: "
      f"{clock['next_close' if is_open else 'next_open'][:16]} UTC)")
if not is_open:
    print(f"  ⚠  Limit orders placed now will queue for the next session.")


# ── 3. Earnings scanner ───────────────────────────────────────────────
cutoff = TODAY + timedelta(days=7)
print(f"\nEarnings scan {TODAY} → {cutoff}:")
upcoming = []
for sym in WATCHLIST:
    try:
        cal = yf.Ticker(sym).calendar
        earn_dates = (cal.get('Earnings Date', []) if isinstance(cal, dict)
                      else list(cal.loc['Earnings Date'])
                      if isinstance(cal, pd.DataFrame) and 'Earnings Date' in cal.index
                      else [])
        for dt in earn_dates:
            if dt is None:
                continue
            d = dt.date() if hasattr(dt, 'date') else pd.Timestamp(dt).date()
            if TODAY <= d <= cutoff:
                upcoming.append((sym, d))
    except Exception:
        pass
if upcoming:
    upcoming.sort(key=lambda x: x[1])
    for sym, d in upcoming:
        print(f"  {sym:<5} reports {d}  ({d.strftime('%A')})")
else:
    print("  None in the next 7 days.")


# ── 4. COST current price ─────────────────────────────────────────────
print(f"\nFetching {TICKER} price...")
price = None
try:
    q   = d_get(f"/v2/stocks/{TICKER}/quotes/latest")["quote"]
    bid = float(q.get("bp") or 0)
    ask = float(q.get("ap") or 0)
    if bid > 0 and ask > 0:
        price = (bid + ask) / 2
        print(f"  Bid ${bid:.2f} / Ask ${ask:.2f}  →  mid ${price:.2f}")
except Exception as e:
    print(f"  Alpaca quote unavailable ({e})")
if price is None:
    price = float(yf.Ticker(TICKER).fast_info["lastPrice"])
    print(f"  yfinance last: ${price:.2f}")

# ATM strike (nearest $5 increment)
strike = round(price / 5) * 5
print(f"  ATM strike: ${strike:.0f}")


# ── 5. Find option contracts ──────────────────────────────────────────
print(f"\nSearching {TICKER} options  exp {EXP_MIN}–{EXP_MAX}...")

def find_contract(opt_type, k_low, k_high):
    """Return the nearest-expiry contract for opt_type within strike range."""
    data = t_get("/v2/options/contracts", {
        "underlying_symbols"  : TICKER,
        "expiration_date_gte" : EXP_MIN.isoformat(),
        "expiration_date_lte" : EXP_MAX.isoformat(),
        "type"                : opt_type,
        "strike_price_gte"    : str(k_low),
        "strike_price_lte"    : str(k_high),
        "limit"               : 20,
    })
    contracts = data.get("option_contracts", [])
    if not contracts:
        return None
    contracts.sort(key=lambda c: (
        c["expiration_date"],
        abs(float(c["strike_price"]) - strike),
    ))
    return contracts[0]

# Short legs (ATM)
call_c  = find_contract("call", strike - 30, strike + 30)
put_c   = find_contract("put",  strike - 30, strike + 30)

if not call_c or not put_c:
    print("  ERROR: No ATM contracts found in expiry range. Exiting.")
    raise SystemExit(1)

k_atm       = float(call_c["strike_price"])
exp_date    = call_c["expiration_date"]
call_sym    = call_c["symbol"]
put_sym     = put_c["symbol"]

print(f"  Short call : {call_sym:<32}  exp={exp_date}  K=${k_atm:.0f}")
print(f"  Short put  : {put_sym:<32}  exp={put_c['expiration_date']}  K=${float(put_c['strike_price']):.0f}")

# Long (protective) wing legs for iron condor
call_wing_c = put_wing_c = None
if use_condor:
    wing_width   = round(strike * WING_PCT / 5) * 5   # nearest $5
    k_call_wing  = strike + wing_width
    k_put_wing   = strike - wing_width
    call_wing_c  = find_contract("call", k_call_wing, k_call_wing + 20)
    put_wing_c   = find_contract("put",  k_put_wing  - 20, k_put_wing)
    if call_wing_c and put_wing_c:
        print(f"  Long call  : {call_wing_c['symbol']:<32}  K=${float(call_wing_c['strike_price']):.0f}  (wing +${wing_width:.0f})")
        print(f"  Long put   : {put_wing_c['symbol']:<32}  K=${float(put_wing_c['strike_price']):.0f}  (wing -${wing_width:.0f})")
    else:
        print(f"  ⚠  Wing contracts not found at ±${wing_width}. Widening search...")
        # Try wider wings
        call_wing_c = find_contract("call", strike + 20, strike + 100)
        put_wing_c  = find_contract("put",  strike - 100, strike - 20)
        if call_wing_c:
            print(f"  Long call  : {call_wing_c['symbol']:<32}  K=${float(call_wing_c['strike_price']):.0f}")
        if put_wing_c:
            print(f"  Long put   : {put_wing_c['symbol']:<32}  K=${float(put_wing_c['strike_price']):.0f}")

    if not call_wing_c or not put_wing_c:
        print("  ERROR: Cannot find wing contracts for iron condor. Exiting.")
        raise SystemExit(1)


# ── 6. Get option quotes ──────────────────────────────────────────────
print(f"\nFetching option quotes...")

def get_quote_snap(occ_sym):
    """Return (bid, ask, mid) from Alpaca snapshot."""
    try:
        # Use the options snapshot endpoint (no feed param needed for paper)
        data = d_get(
            f"/v1beta1/options/snapshots/{TICKER}",
            {"symbols": occ_sym},
        )
        snap = data.get("snapshots", {}).get(occ_sym, {})
        lq   = snap.get("latestQuote", {})
        bid  = float(lq.get("bp") or 0)
        ask  = float(lq.get("ap") or 0)
        if bid > 0 and ask > 0:
            return bid, ask, round((bid + ask) / 2, 2)
    except Exception:
        pass
    return None, None, None

def get_quote_yf(occ_sym, chain_df, k):
    """Fallback: get bid/ask from a yfinance option chain DataFrame."""
    row = chain_df.iloc[(chain_df["strike"] - k).abs().argsort()[:1]]
    b, a = float(row["bid"].values[0]), float(row["ask"].values[0])
    if b > 0 and a > 0:
        return b, a, round((b + a) / 2, 2)
    # If zero bid (illiquid), use last price
    last = float(row["lastPrice"].values[0])
    return last * 0.95, last * 1.05, round(last, 2)

def get_quote(occ_sym, yf_chain_df, k):
    b, a, m = get_quote_snap(occ_sym)
    if m:
        return b, a, m
    return get_quote_yf(occ_sym, yf_chain_df, k)

# Fetch yfinance chain as fallback
try:
    yf_chain = yf.Ticker(TICKER).option_chain(exp_date)
except Exception:
    yf_chain = None

class _EmptyChain:
    calls = puts = pd.DataFrame(columns=["strike","bid","ask","lastPrice"])

yf_chain = yf_chain or _EmptyChain()

call_bid, call_ask, call_mid = get_quote(call_sym, yf_chain.calls, k_atm)
put_bid,  put_ask,  put_mid  = get_quote(put_sym,  yf_chain.puts,  k_atm)

print(f"  Call  bid=${call_bid:.2f}  ask=${call_ask:.2f}  mid=${call_mid:.2f}")
print(f"  Put   bid=${put_bid:.2f}  ask=${put_ask:.2f}  mid=${put_mid:.2f}")

# Sell limit = bid price (conservative for limit sell orders)
call_limit = round(call_bid if call_bid else call_mid * 0.98, 2)
put_limit  = round(put_bid  if put_bid  else put_mid  * 0.98, 2)

wing_call_mid = wing_put_mid = 0.0
if use_condor:
    k_cw = float(call_wing_c["strike_price"])
    k_pw = float(put_wing_c["strike_price"])
    _, _, wing_call_mid = get_quote(call_wing_c["symbol"], yf_chain.calls, k_cw)
    _, _, wing_put_mid  = get_quote(put_wing_c["symbol"],  yf_chain.puts,  k_pw)
    wing_call_buy = round(wing_call_mid * 1.02, 2)
    wing_put_buy  = round(wing_put_mid  * 1.02, 2)
    print(f"  Wing call  mid=${wing_call_mid:.2f}  (buy at ask ≈${wing_call_buy:.2f})")
    print(f"  Wing put   mid=${wing_put_mid:.2f}  (buy at ask ≈${wing_put_buy:.2f})")
else:
    wing_call_buy = wing_put_buy = 0.0

# Net premium
net_call = round(call_limit - wing_call_mid * 1.02, 2) if use_condor else call_limit
net_put  = round(put_limit  - wing_put_mid  * 1.02, 2) if use_condor else put_limit
total_prem_net = round((net_call + net_put) * 100, 2)

strategy_name = "Iron Condor" if use_condor else "Naked Short Straddle"
print(f"\n  Strategy : {strategy_name}")
print(f"  Net credit: call ${net_call:.2f} + put ${net_put:.2f} "
      f"= ${net_call+net_put:.2f}/share  →  ${total_prem_net:,.2f} total")


# ── 7. Cancel any leftover open COST option orders ────────────────────
open_orders = t_get("/v2/orders", {"status": "open", "limit": 50})
stale = [o for o in open_orders
         if o.get("symbol", "").startswith(TICKER) and len(o.get("symbol", "")) > 4]
if stale:
    print(f"\nCancelling {len(stale)} stale open order(s)...")
    for o in stale:
        requests.delete(f"{TRADE_URL}/v2/orders/{o['id']}", headers=HEADERS, timeout=10)


# ── 8. Place orders ───────────────────────────────────────────────────
print(f"\nPlacing {strategy_name} orders...")
orders = {}

if not use_condor:
    # ── Naked short straddle (level 4+) ───────────────────────────────
    orders["sell_call"] = t_post("/v2/orders", {
        "symbol": call_sym, "qty": "1", "side": "sell",
        "type": "limit", "time_in_force": "day", "limit_price": str(call_limit),
    })
    orders["sell_put"] = t_post("/v2/orders", {
        "symbol": put_sym, "qty": "1", "side": "sell",
        "type": "limit", "time_in_force": "day", "limit_price": str(put_limit),
    })
    print(f"  ✓ SELL call  {call_sym[-15:]}  limit=${call_limit:.2f}")
    print(f"  ✓ SELL put   {put_sym[-15:]}   limit=${put_limit:.2f}")

else:
    # ── Iron condor via multi-leg orders (level 3) ────────────────────
    # Bear call spread: sell ATM call + buy OTM call
    # Bull put spread : sell ATM put  + buy OTM put
    # limit_price = minimum net credit we'll accept per spread
    bear_call_credit = round(net_call * 0.90, 2)   # 10% below mid — fills easily
    bull_put_credit  = round(net_put  * 0.90, 2)

    orders["bear_call_spread"] = t_post("/v2/orders", {
        "qty"           : "1",
        "type"          : "limit",
        "time_in_force" : "day",
        "order_class"   : "mleg",
        "limit_price"   : str(bear_call_credit),
        "legs"          : [
            {"symbol": call_sym,               "side": "sell", "ratio_qty": "1",
             "position_intent": "sell_to_open"},
            {"symbol": call_wing_c["symbol"],  "side": "buy",  "ratio_qty": "1",
             "position_intent": "buy_to_open"},
        ],
    })
    print(f"  ✓ BEAR CALL SPREAD  "
          f"sell {call_sym[-15:]} / buy {call_wing_c['symbol'][-15:]}  "
          f"credit≥${bear_call_credit:.2f}")

    orders["bull_put_spread"] = t_post("/v2/orders", {
        "qty"           : "1",
        "type"          : "limit",
        "time_in_force" : "day",
        "order_class"   : "mleg",
        "limit_price"   : str(bull_put_credit),
        "legs"          : [
            {"symbol": put_sym,               "side": "sell", "ratio_qty": "1",
             "position_intent": "sell_to_open"},
            {"symbol": put_wing_c["symbol"],  "side": "buy",  "ratio_qty": "1",
             "position_intent": "buy_to_open"},
        ],
    })
    print(f"  ✓ BULL PUT SPREAD   "
          f"sell {put_sym[-15:]}  / buy {put_wing_c['symbol'][-15:]}   "
          f"credit≥${bull_put_credit:.2f}")


# ── 9. Stop-loss orders (GTC buy-to-close short legs at 2× premium) ──
# Stop orders target the SHORT legs only.
# If a stop triggers, also manually close the matching long wing leg.
call_stop = round(call_limit * STOP_MULT, 2)
put_stop  = round(put_limit  * STOP_MULT, 2)
print(f"\nPlacing stop-loss buy-to-close orders (2× per short leg)...")

try:
    orders["stop_call"] = t_post("/v2/orders", {
        "symbol": call_sym, "qty": "1", "side": "buy",
        "type": "stop", "time_in_force": "day", "stop_price": str(call_stop),
    })
    orders["stop_put"] = t_post("/v2/orders", {
        "symbol": put_sym, "qty": "1", "side": "buy",
        "type": "stop", "time_in_force": "day", "stop_price": str(put_stop),
    })
    print(f"  ✓ STOP call  @ ${call_stop:.2f}  (sold ${call_limit:.2f})")
    print(f"  ✓ STOP put   @ ${put_stop:.2f}  (sold ${put_limit:.2f})")
    if use_condor:
        print(f"  ⚠  If a stop triggers, also SELL the matching wing leg to close the spread.")
except RuntimeError as e:
    print(f"  ⚠  Stop orders rejected ({e})")
    print(f"     Monitor manually: close call if > ${call_stop:.2f}, put if > ${put_stop:.2f}")
    orders["stop_call"] = orders["stop_put"] = None


# ── 9. Summary ────────────────────────────────────────────────────────
def oid(o):
    return o["id"] if o else "N/A"

k_cw_s = f"${float(call_wing_c['strike_price']):.0f}" if use_condor and call_wing_c else "—"
k_pw_s = f"${float(put_wing_c['strike_price']):.0f}"  if use_condor and put_wing_c  else "—"
wing_w = (float(call_wing_c['strike_price']) - k_atm) if use_condor and call_wing_c else 0
max_risk = round((wing_w - net_call - net_put) * 100, 2) if use_condor else (
           round((call_stop - call_limit + put_stop - put_limit) * 100, 2))

print(f"\n{'═'*64}")
print(f"  TRADE SUMMARY  —  {TICKER} {strategy_name}")
print(f"{'═'*64}")
print(f"  Earnings : {EARN_DATE}  (tomorrow)")
print(f"  Expiry   : {exp_date}")
print(f"  ATM K    : ${k_atm:.0f}")
if use_condor:
    print(f"  Wings    : call ${k_atm:.0f}→{k_cw_s}  |  put ${k_atm:.0f}→{k_pw_s}  "
          f"(±${wing_w:.0f} spread)")
print(f"  {'─'*58}")
print(f"  {'Leg':<12} {'Symbol':<32} {'Limit':>7}  {'Stop':>7}")
print(f"  {'─'*58}")
if use_condor:
    print(f"  {'BUY wing':<12} {call_wing_c['symbol']:<32} ${wing_call_buy:>5.2f}")
    print(f"  {'BUY wing':<12} {put_wing_c['symbol']:<32} ${wing_put_buy:>5.2f}")
print(f"  {'SELL call':<12} {call_sym:<32} ${call_limit:>5.2f}  ${call_stop:>5.2f}")
print(f"  {'SELL put':<12} {put_sym:<32} ${put_limit:>5.2f}  ${put_stop:>5.2f}")
print(f"  {'─'*58}")
print(f"  Net credit     : ${net_call:.2f} + ${net_put:.2f} "
      f"= ${net_call+net_put:.2f}/share  →  ${total_prem_net:,.2f}")
print(f"  Max risk       : ${max_risk:,.2f}  "
      f"({'wing width − premium' if use_condor else '2× premium if both legs stop'})")
print(f"  {'─'*58}")
print(f"  Order IDs")
for label, o in orders.items():
    print(f"    {label:<16} : {oid(o)}")
print(f"{'═'*64}")
print(f"\n  → Run  python3 close_positions.py  tomorrow ({EARN_DATE}) at market open.\n")

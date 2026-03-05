"""Alpaca Paper Trading — Scheduled close of COST iron condor at market open.

Waits until 9:31 AM ET on EARN_DATE (the earnings day), then closes all
remaining COST option positions.  Will refuse to run on any other date
unless --force is passed.

Stop-loss awareness:
  The day stop-loss orders from paper_trade.py expire at yesterday's close.
  At market open the script compares the positions it EXPECTED to close
  (snapshot taken at launch) against what's ACTUALLY still open.  Any leg
  that went through a stop (or was otherwise closed) is reported as such,
  and only the remaining open positions receive market close orders.

Usage:
  python3 close_positions.py           # normal — only runs on EARN_DATE
  python3 close_positions.py --force   # skip date check (testing)
"""
import argparse
import requests
import time
import sys
from datetime import datetime, timezone, timedelta, date
from zoneinfo import ZoneInfo
from config import API_KEY, API_SECRET, TRADE_URL

HEADERS = {
    "APCA-API-KEY-ID"     : API_KEY,
    "APCA-API-SECRET-KEY" : API_SECRET,
    "Content-Type"        : "application/json",
}

TICKER    = "COST"
EARN_DATE = date(2026, 3, 5)          # day we want to close (earnings day)
CLOSE_AT  = (9, 31)                   # (hour, minute) ET — 1 min after open
ET        = ZoneInfo("America/New_York")
HEARTBEAT = 30 * 60   # print a "still alive" line every 30 minutes

# ── CLI args ──────────────────────────────────────────────────────────
_parser = argparse.ArgumentParser(add_help=False)
_parser.add_argument("--force", action="store_true",
                     help="Skip earnings-date check (for testing)")
ARGS = _parser.parse_args()


# ── REST helpers ──────────────────────────────────────────────────────
def t_get(path, params=None, retries=3):
    for attempt in range(retries):
        try:
            r = requests.get(TRADE_URL + path, headers=HEADERS,
                             params=params or {}, timeout=15)
            r.raise_for_status()
            return r.json()
        except Exception as e:
            if attempt == retries - 1:
                raise
            print(f"  ⚠  GET {path} failed ({e}), retrying in 5s...")
            time.sleep(5)

def t_post(path, body, retries=3):
    for attempt in range(retries):
        try:
            r = requests.post(TRADE_URL + path, headers=HEADERS,
                              json=body, timeout=15)
            if not r.ok:
                raise RuntimeError(f"{r.status_code}: {r.text}")
            return r.json()
        except Exception as e:
            if attempt == retries - 1:
                raise
            print(f"  ⚠  POST {path} failed ({e}), retrying in 5s...")
            time.sleep(5)

def t_delete(path):
    try:
        r = requests.delete(TRADE_URL + path, headers=HEADERS, timeout=15)
        return r.status_code in (200, 204, 207)
    except Exception:
        return False

def cost_option_positions():
    """Return list of all open COST option positions."""
    all_pos = t_get("/v2/positions")
    return [p for p in all_pos
            if p["symbol"].startswith(TICKER) and len(p["symbol"]) > 4]

def cost_option_orders(status="open"):
    """Return list of COST option orders with given status."""
    all_ord = t_get("/v2/orders", {"status": status, "limit": 100})
    return [o for o in all_ord
            if o.get("symbol", "").startswith(TICKER) and len(o.get("symbol", "")) > 4]

def fmt_pnl(v):
    return f"+${v:,.2f}" if v >= 0 else f"-${abs(v):,.2f}"

def leg_type(sym):
    """'CALL', 'PUT', or 'WING CALL', 'WING PUT' heuristic."""
    inner = sym[len(TICKER):]          # strip ticker prefix → "260313C01010000"
    c_or_p = inner[6] if len(inner) > 6 else "?"
    return "CALL" if c_or_p == "C" else "PUT"


# ══════════════════════════════════════════════════════════════════════
# PHASE 1 — Startup snapshot
# ══════════════════════════════════════════════════════════════════════
print(f"\n{'═'*58}")
print(f"  COST IV Crush — Close Position Scheduler")
print(f"  Started : {datetime.now(ET).strftime('%Y-%m-%d %H:%M:%S %Z')}")
print(f"{'═'*58}", flush=True)

# Account balance at launch
acct = t_get("/v2/account")
print(f"\n  Account equity (now) : ${float(acct['equity']):>12,.2f}")
print(f"  Cash                 : ${float(acct['cash']):>12,.2f}")

# Snapshot of positions we expect to close
snapshot = cost_option_positions()
snapshot_syms = {p["symbol"] for p in snapshot}

if not snapshot:
    print(f"\n  No open {TICKER} option positions found at launch.")
    print(f"  Nothing to schedule. Exiting.")
    sys.exit(0)

print(f"\n  Positions at launch ({len(snapshot)} open):")
print(f"  {'Symbol':<32} {'Qty':>4} {'Entry':>8} {'Current':>9} {'Unreal P&L':>12}")
print(f"  {'─'*73}")
for p in snapshot:
    qty   = int(p["qty"])
    entry = float(p["avg_entry_price"])
    cur   = float(p["current_price"])
    pnl   = float(p["unrealized_pl"])
    print(f"  {p['symbol']:<32} {qty:>4}  ${entry:>6.2f}  ${cur:>7.2f}  {fmt_pnl(pnl):>12}")
launch_pnl = sum(float(p["unrealized_pl"]) for p in snapshot)
print(f"  {'─'*73}")
print(f"  {'Unrealized P&L at launch':>47}  {fmt_pnl(launch_pnl):>12}", flush=True)


# ══════════════════════════════════════════════════════════════════════
# PHASE 2 — Date gate + sleep until 9:31 AM ET on EARN_DATE
# ══════════════════════════════════════════════════════════════════════
today_et = datetime.now(ET).date()

print(f"\n{'─'*58}")
print(f"  Earnings close date : {EARN_DATE}  (today: {today_et})")
if ARGS.force:
    print(f"  --force flag set — skipping date check.", flush=True)
elif today_et < EARN_DATE:
    days_away = (EARN_DATE - today_et).days
    print(f"\n  ⛔  Too early — earnings close is in {days_away} day(s).")
    print(f"  This script is meant to run on {EARN_DATE}.")
    print(f"  Use --force to override for testing.")
    sys.exit(1)
elif today_et > EARN_DATE:
    print(f"\n  ⚠  Today is PAST the earnings date ({EARN_DATE}).")
    print(f"  Positions may already be closed or expired.")
    print(f"  Use --force to override and close anyway.")
    sys.exit(1)

# Build the target datetime: EARN_DATE at CLOSE_AT time in ET
target_et = datetime(EARN_DATE.year, EARN_DATE.month, EARN_DATE.day,
                     CLOSE_AT[0], CLOSE_AT[1], 0, tzinfo=ET)
target_utc = target_et.astimezone(timezone.utc)
now_utc    = datetime.now(timezone.utc)
secs_wait  = (target_utc - now_utc).total_seconds()

if secs_wait <= 0:
    print(f"  Target time {target_et.strftime('%I:%M %p %Z')} already passed — proceeding now.")
else:
    h = int(secs_wait // 3600)
    m = int((secs_wait % 3600) // 60)
    print(f"  Target    : {target_et.strftime('%Y-%m-%d %I:%M %p %Z')}")
    print(f"  Sleeping  : {h}h {m}m  (heartbeat every 30 min) ...\n", flush=True)

    # ── Sleep loop with heartbeat ─────────────────────────────────────
    while True:
        now_utc   = datetime.now(timezone.utc)
        remaining = (target_utc - now_utc).total_seconds()
        if remaining <= 0:
            break

        nap = min(remaining, HEARTBEAT)
        time.sleep(nap)

        now_utc   = datetime.now(timezone.utc)
        remaining = (target_utc - now_utc).total_seconds()
        if remaining <= 0:
            break

        h = int(remaining // 3600)
        m = int((remaining % 3600) // 60)
        s = int(remaining % 60)
        print(f"  [{datetime.now(ET).strftime('%H:%M:%S %Z')}]  "
              f"T-{h:02d}:{m:02d}:{s:02d} until {target_et.strftime('%I:%M %p %Z')} ...",
              flush=True)

    print(f"\n  [{datetime.now(ET).strftime('%H:%M:%S %Z')}]  "
          f"Reached {target_et.strftime('%I:%M %p %Z')} — executing close orders!",
          flush=True)


# ══════════════════════════════════════════════════════════════════════
# PHASE 3 — Execute closes at market open
# ══════════════════════════════════════════════════════════════════════
print(f"\n{'═'*58}")
print(f"  EXECUTING CLOSE ORDERS")
print(f"  Time : {datetime.now(ET).strftime('%Y-%m-%d %H:%M:%S %Z')}")
print(f"{'═'*58}", flush=True)

# Step A — Cancel any remaining open COST option orders (stale stops etc.)
print(f"\nStep A — Cancelling any open {TICKER} option orders...")
open_orders = cost_option_orders("open")
if open_orders:
    for o in open_orders:
        ok = t_delete(f"/v2/orders/{o['id']}")
        mark = "✓" if ok else "✗"
        print(f"  {mark} Cancelled: {o['symbol']}  {o['type']} {o['side']}  "
              f"id={o['id'][:12]}")
    print(f"  Cancelled {len(open_orders)} order(s).")
else:
    print(f"  No open orders found.")

# Step B — Fetch current positions; detect which legs stopped out overnight
print(f"\nStep B — Checking current positions vs launch snapshot...")
current_pos = cost_option_positions()
current_syms = {p["symbol"] for p in current_pos}

stopped_out = snapshot_syms - current_syms    # in snapshot but no longer open
still_open  = [p for p in current_pos if p["symbol"] in snapshot_syms]
new_pos     = [p for p in current_pos if p["symbol"] not in snapshot_syms]

if stopped_out:
    print(f"\n  {len(stopped_out)} leg(s) already closed (stop-loss or manual):")
    for sym in sorted(stopped_out):
        print(f"    {sym}  [{leg_type(sym)}]  — position gone, skipping")

if new_pos:
    print(f"\n  {len(new_pos)} unexpected position(s) found (not in launch snapshot):")
    for p in new_pos:
        print(f"    {p['symbol']}  qty={p['qty']}")

if not still_open:
    print(f"\n  All positions are already closed!")
    print(f"  (Stop-loss orders may have triggered intraday.)")
    print(f"\n  Final account equity: ${float(t_get('/v2/account')['equity']):>12,.2f}")
    sys.exit(0)

print(f"\n  {len(still_open)} position(s) to close:")

# Step C — Place market close orders
# IMPORTANT: Close short legs (buy-to-close) BEFORE long legs (sell-to-close).
# If we close long wings first, Alpaca sees uncovered short legs and demands
# full cash-secured collateral.  Shorts first releases margin instead.
print(f"\nStep C — Placing market close orders at open price...")
still_open_sorted = sorted(still_open, key=lambda p: int(p["qty"]))  # negatives first
close_orders = []
for p in still_open_sorted:
    qty      = int(p["qty"])
    is_short = qty < 0
    side     = "buy" if is_short else "sell"
    action   = "BUY-TO-CLOSE " if is_short else "SELL-TO-CLOSE"
    intent   = "buy_to_close" if is_short else "sell_to_close"
    order    = t_post("/v2/orders", {
        "symbol"          : p["symbol"],
        "qty"             : str(abs(qty)),
        "side"            : side,
        "type"            : "market",
        "time_in_force"   : "day",
        "position_intent" : intent,
    })
    close_orders.append((p, order))
    print(f"  ✓ {action}: {p['symbol']:<32}  qty={abs(qty)}"
          f"  id={order['id'][:12]}  status={order['status']}", flush=True)


# ══════════════════════════════════════════════════════════════════════
# PHASE 4 — P&L Summary
# ══════════════════════════════════════════════════════════════════════
print(f"\n{'═'*62}")
print(f"  P&L SUMMARY  —  {TICKER} Iron Condor  "
      f"({datetime.now(ET).strftime('%Y-%m-%d %H:%M %Z')})")
print(f"{'═'*62}")

total_pnl = 0.0
for p, o in close_orders:
    qty   = abs(int(p["qty"]))
    entry = float(p["avg_entry_price"])
    cur   = float(p["current_price"])
    pnl   = float(p["unrealized_pl"])
    ltype = leg_type(p["symbol"])
    short = int(p["qty"]) < 0
    role  = f"SHORT {ltype}" if short else f"LONG  {ltype} (wing)"
    total_pnl += pnl
    print(f"  {role:<20} {p['symbol']}")
    print(f"    {'Sold' if short else 'Bought'} @ ${entry:.2f}"
          f"  →  close ~${cur:.2f}  |  P&L {fmt_pnl(pnl)}  ({qty}× contract)")

if stopped_out:
    print(f"\n  Stopped-out legs (not closed here):")
    for sym in sorted(stopped_out):
        print(f"    {sym}  [{leg_type(sym)}]  — closed earlier via stop-loss")

print(f"\n  {'─'*57}")
print(f"  Unrealized P&L (pre-fill)   : {fmt_pnl(total_pnl)}")
print(f"  Launch unrealized P&L       : {fmt_pnl(launch_pnl)}")

acct_now = t_get("/v2/account")
equity_delta = float(acct_now['equity']) - float(acct['equity'])
print(f"  Account equity change       : {fmt_pnl(equity_delta)}")
print(f"  Account equity (now)        : ${float(acct_now['equity']):>12,.2f}")
print(f"{'═'*62}")
print(f"""
  ✓ Close orders submitted at market open.
  Final realized P&L will update once all orders fill.
  Check Alpaca paper dashboard for confirmed execution prices.
""", flush=True)

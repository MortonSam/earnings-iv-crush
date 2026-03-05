"""Multi-Stock Earnings IV Crush — Real Options Prices via Polygon.io + ATR Fallback
Sell ATM straddle at close before earnings, buy back at open after.
Sell price: Polygon.io historical options close price (call_close + put_close) × 100.
            Falls back to 2× 5-day ATR proxy when options data unavailable.
Stop-loss : cap loss at 2× premium → max net loss = 1× premium/contract.
Filter    : only trade stocks where avg ATR proxy % > avg actual earnings move %.
Sizing    : risk 5% of current portfolio per trade.

Options pricing approach:
  1. Query Polygon /v3/reference/options/contracts with as_of=trade_date to find
     the ATM call and put (strike nearest to that day's close) with the shortest
     expiry that covers the earnings event.
  2. Fetch the daily bar for each leg via /v2/aggs/ticker/.../range/1/day.
  3. Use the daily close price as a proxy for the premium collected at the close.
  Falls back to ATR proxy and flags the trade if any step returns no data.
"""
import yfinance as yf
import pandas as pd
import math
import requests
import time as _time

PORTFOLIO_INIT     = 50_000.0
RISK_PCT           = 0.05
STOP_LOSS_MULT     = 2.0
CONTRACT_MULT      = 100
RISK_FREE_RATE     = 0.045
POLYGON_API_KEY    = "HSRWoPrH2bAnCvaUiMBfW3zKImOlvg0Y"
POLYGON_BASE       = "https://api.polygon.io"
POLY_LOOKBACK_DAYS = 720   # free tier: ~2 yrs of historical market data
POLY_MIN_INTERVAL  = 12.5  # seconds between calls (5 req/min free tier)

_POLY_LAST_CALL    = 0.0   # module-level rate-limit state

STOCKS = {
    'MSFT': [
        '2021-01-27', '2021-04-28', '2021-07-27', '2021-10-27',
        '2022-01-25', '2022-04-26', '2022-07-26', '2022-10-25',
        '2023-01-24', '2023-04-25', '2023-07-25', '2023-10-24',
        '2024-01-30', '2024-04-24', '2024-07-30', '2024-10-30',
    ],
    'JNJ': [
        '2022-01-18', '2022-04-19', '2022-07-19', '2022-10-18',
        '2023-01-24', '2023-04-18', '2023-07-20', '2023-10-17',
        '2024-01-23', '2024-04-16', '2024-07-17', '2024-10-15',
    ],
    'PG': [
        '2022-01-19', '2022-04-20', '2022-07-29', '2022-10-19',
        '2023-01-19', '2023-04-21', '2023-07-28', '2023-10-20',
        '2024-01-23', '2024-04-19', '2024-07-30', '2024-10-18',
    ],
    'KO': [
        '2022-02-10', '2022-04-25', '2022-07-26', '2022-10-26',
        '2023-02-14', '2023-04-24', '2023-07-26', '2023-10-25',
        '2024-02-13', '2024-04-30', '2024-07-23', '2024-10-23',
    ],
    'WMT': [
        '2022-02-17', '2022-05-17', '2022-08-16', '2022-11-15',
        '2023-02-21', '2023-05-18', '2023-08-17', '2023-11-16',
        '2024-02-20', '2024-05-16', '2024-08-15', '2024-10-15',
    ],
    'JPM': [
        '2022-01-14', '2022-04-13', '2022-07-14', '2022-10-14',
        '2023-01-13', '2023-04-14', '2023-07-14', '2023-10-13',
        '2024-01-12', '2024-04-12', '2024-07-12', '2024-10-11',
    ],
    'V': [
        '2022-01-27', '2022-04-26', '2022-07-26', '2022-10-25',
        '2023-01-26', '2023-04-25', '2023-07-25', '2023-10-24',
        '2024-01-23', '2024-04-23', '2024-07-23', '2024-10-29',
    ],
    'UNH': [
        '2022-01-19', '2022-04-14', '2022-07-15', '2022-10-14',
        '2023-01-13', '2023-04-14', '2023-07-14', '2023-10-13',
        '2024-01-12', '2024-04-16', '2024-07-16', '2024-10-15',
    ],
    'HD': [
        '2022-02-22', '2022-05-17', '2022-08-16', '2022-11-15',
        '2023-02-21', '2023-05-16', '2023-08-15', '2023-11-14',
        '2024-02-20', '2024-05-14', '2024-08-13', '2024-11-12',
    ],
    'MCD': [
        '2022-02-24', '2022-04-28', '2022-07-26', '2022-10-27',
        '2023-02-16', '2023-04-27', '2023-07-27', '2023-10-30',
        '2024-02-05', '2024-04-30', '2024-07-29', '2024-10-29',
    ],
    'COST': [
        '2022-03-03', '2022-05-26', '2022-09-22', '2022-12-08',
        '2023-03-02', '2023-05-25', '2023-09-26', '2023-12-14',
        '2024-03-07', '2024-05-30', '2024-09-26', '2024-12-12',
    ],
}


# ── Data helpers ──────────────────────────────────────────────
def fetch_data(ticker):
    data = yf.download(ticker, start='2020-11-01', auto_adjust=True, progress=False)
    if isinstance(data.columns, pd.MultiIndex):
        data.columns = data.columns.droplevel(1)
    if data.index.tz is not None:
        data.index = data.index.tz_localize(None)
    return data


def _poly_get(endpoint, params=None):
    """GET a Polygon.io endpoint; return parsed JSON or None on any error.
    Rate-limited to POLY_MIN_INTERVAL seconds between calls (free-tier: 5/min).
    """
    global _POLY_LAST_CALL
    wait = POLY_MIN_INTERVAL - (_time.time() - _POLY_LAST_CALL)
    if wait > 0:
        _time.sleep(wait)
    _POLY_LAST_CALL = _time.time()
    try:
        resp = requests.get(
            POLYGON_BASE + endpoint,
            headers={"Authorization": f"Bearer {POLYGON_API_KEY}"},
            params=params or {},
            timeout=15,
        )
        if resp.status_code == 200:
            return resp.json()
        # 403 = beyond free-tier history window; 404 = no data; 429 = rate-limited
        return None
    except Exception:
        return None


def fetch_real_straddle(ticker, trade_date, stock_close):
    """
    Fetch historical ATM straddle close price from Polygon.io.

    trade_date  : pd.Timestamp — the trading day BEFORE earnings
    stock_close : float        — underlying closing price (ATM strike anchor)

    Workflow:
      1. /v3/reference/options/contracts  — find call contracts near ATM,
         expiring on or after earnings day, as they existed on trade_date.
      2. Pick nearest expiry, then strike closest to stock_close.
      3. Find matching put at that exact strike + expiry.
      4. /v2/aggs/ticker/.../range/1/day  — fetch daily bar for each leg;
         use closing price as proxy for premium collected at day's close.

    Returns (straddle_price, strike, expiry, call_close, put_close)
         or None (triggers ATR fallback) if any step yields no data.
    """
    # Free tier covers ~POLY_LOOKBACK_DAYS of historical market data.
    # Dates beyond that return HTTP 403; skip them immediately.
    cutoff = pd.Timestamp.now().normalize() - pd.Timedelta(days=POLY_LOOKBACK_DAYS)
    if trade_date < cutoff:
        return None

    date_str = trade_date.strftime('%Y-%m-%d')
    # Options must expire on or after the earnings date (day after trade_date)
    earn_str = (trade_date + pd.Timedelta(days=1)).strftime('%Y-%m-%d')
    exp_to   = (trade_date + pd.Timedelta(days=60)).strftime('%Y-%m-%d')

    try:
        # ── Step 1: find ATM call contracts ────────────────────────────
        ref = _poly_get("/v3/reference/options/contracts", {
            "underlying_ticker"  : ticker,
            "contract_type"      : "call",
            "expiration_date.gte": earn_str,
            "expiration_date.lte": exp_to,
            "strike_price.gte"   : round(stock_close * 0.95, 2),
            "strike_price.lte"   : round(stock_close * 1.05, 2),
            "as_of"              : date_str,
            "order"              : "asc",
            "sort"               : "expiration_date",
            "limit"              : 50,
        })
        if not ref or not ref.get("results"):
            return None

        calls = ref["results"]

        # ── Step 2: nearest expiry → ATM strike ────────────────────────
        nearest_exp = min(set(c["expiration_date"] for c in calls))
        exp_calls   = [c for c in calls if c["expiration_date"] == nearest_exp]
        atm_call    = min(exp_calls, key=lambda c: abs(c["strike_price"] - stock_close))
        atm_strike  = atm_call["strike_price"]
        call_sym    = atm_call["ticker"]

        # ── Step 3: matching put ────────────────────────────────────────
        put_ref = _poly_get("/v3/reference/options/contracts", {
            "underlying_ticker": ticker,
            "contract_type"    : "put",
            "expiration_date"  : nearest_exp,
            "strike_price.gte" : round(atm_strike - 0.01, 2),
            "strike_price.lte" : round(atm_strike + 0.01, 2),
            "as_of"            : date_str,
            "limit"            : 5,
        })
        if not put_ref or not put_ref.get("results"):
            return None

        put_sym = put_ref["results"][0]["ticker"]

        # ── Step 4: daily bars (close = last traded price that session) ─
        c_agg = _poly_get(f"/v2/aggs/ticker/{call_sym}/range/1/day/{date_str}/{date_str}")
        p_agg = _poly_get(f"/v2/aggs/ticker/{put_sym}/range/1/day/{date_str}/{date_str}")

        if not c_agg or not c_agg.get("results"):
            return None
        if not p_agg or not p_agg.get("results"):
            return None

        call_close = float(c_agg["results"][0]["c"])
        put_close  = float(p_agg["results"][0]["c"])

        if call_close <= 0 or put_close <= 0:
            return None

        return ((call_close + put_close) * CONTRACT_MULT,
                atm_strike, nearest_exp, call_close, put_close)

    except Exception:
        return None


def apply_stoploss(sell_1, raw_buy_1):
    """Return (capped_buy_price, was_stopped_out)."""
    limit   = STOP_LOSS_MULT * sell_1
    stopped = raw_buy_1 > limit
    return (limit if stopped else raw_buy_1), stopped


def compute_trades(ticker, earn_dates, data):
    """
    Compute per-trade stats with parallel ATR-proxy and real-options paths.
    Both paths share the same raw_buy_1 (actual overnight move); only the
    sell price (and therefore the stop-loss threshold) differs.
    """
    dates, trades = data.index, []

    for earn_str in earn_dates:
        earn_dt = pd.Timestamp(earn_str)
        later   = dates[dates >= earn_dt]
        if not len(later):
            continue
        earn_dt = later[0]
        ei      = dates.get_loc(earn_dt)
        if ei < 6 or ei + 1 >= len(dates):
            continue

        atr_5      = float((data['High'].iloc[ei-5:ei] - data['Low'].iloc[ei-5:ei]).mean())
        prev_close = float(data['Close'].iloc[ei - 1])
        next_open  = float(data['Open'].iloc[ei + 1])
        prev_date  = dates[ei - 1]                          # date we sell the straddle

        raw_buy_1  = abs(next_open - prev_close) * CONTRACT_MULT

        # ── ATR proxy path ──────────────────────────────────────
        sell_atr             = 2.0 * atr_5 * CONTRACT_MULT
        buy_atr, stopped_atr = apply_stoploss(sell_atr, raw_buy_1)

        # ── Real options path ───────────────────────────────────
        opt = fetch_real_straddle(ticker, prev_date, prev_close)
        if opt is not None:
            sell_opt, opt_strike, opt_exp, c_mid, p_mid = opt
            source = 'real'
        else:
            sell_opt   = sell_atr          # fall back to ATR proxy
            opt_strike = opt_exp = c_mid = p_mid = None
            source     = 'atr'
        buy_opt, stopped_opt = apply_stoploss(sell_opt, raw_buy_1)

        trades.append({
            'ticker'     : ticker,
            'date'       : earn_str,
            'earn_dt'    : earn_dt,
            'prev_date'  : prev_date,
            'prev_close' : prev_close,
            'atr_pct'    : 2.0 * atr_5 / prev_close * 100,
            'move_pct'   : abs(next_open - prev_close) / prev_close * 100,
            'signed_move': (next_open - prev_close) / prev_close * 100,
            # ATR path
            'sell_atr'   : sell_atr,
            'buy_atr'    : buy_atr,
            'stopped_atr': stopped_atr,
            # Real / fallback path
            'sell_opt'   : sell_opt,
            'buy_opt'    : buy_opt,
            'stopped_opt': stopped_opt,
            'source'     : source,
            'opt_strike' : opt_strike,
            'c_mid'      : c_mid,
            'p_mid'      : p_mid,
        })
    return trades


def run_portfolio(trade_seq, use_opt=False):
    """
    Sequential portfolio simulation.
    use_opt=False → ATR proxy prices.
    use_opt=True  → real options prices (falls back to ATR where unavailable).
    """
    portfolio   = PORTFOLIO_INIT
    port_values = [PORTFOLIO_INIT]
    pct_returns = []
    pnl_list    = []
    for t in trade_seq:
        sell_1 = t['sell_opt'] if use_opt else t['sell_atr']
        buy_1  = t['buy_opt']  if use_opt else t['buy_atr']
        n_c    = max(1, int((portfolio * RISK_PCT) / sell_1))
        pnl    = (sell_1 - buy_1) * n_c
        pct_returns.append(pnl / portfolio)
        portfolio  += pnl
        port_values.append(portfolio)
        pnl_list.append(pnl)
    return portfolio, pct_returns, port_values, pnl_list


def summary_metrics(pnl_list, pct_returns, port_values, first_dt, last_dt):
    n       = len(pnl_list)
    wins    = sum(1 for p in pnl_list if p > 0)
    n_years = (last_dt - first_dt).days / 365.25
    final_v = port_values[-1]
    cagr    = (final_v / PORTFOLIO_INIT) ** (1.0 / n_years) - 1.0
    peak, max_dd = PORTFOLIO_INIT, 0.0
    for v in port_values[1:]:
        if v > peak:
            peak = v
        dd = (v - peak) / peak
        if dd < max_dd:
            max_dd = dd
    tpy    = n / n_years
    mean_r = sum(pct_returns) / n
    var_r  = sum((r - mean_r) ** 2 for r in pct_returns) / max(n - 1, 1)
    std_r  = math.sqrt(var_r)
    sharpe = ((mean_r * tpy - RISK_FREE_RATE) / (std_r * math.sqrt(tpy))
              if std_r else 0.0)
    return dict(n=n, wins=wins, final_v=final_v,
                tot_pnl=sum(pnl_list), avg_pnl=sum(pnl_list) / n,
                best=max(pnl_list), worst=min(pnl_list),
                cagr=cagr, max_dd=max_dd, sharpe=sharpe,
                n_years=n_years, tpy=tpy)


# ── Step 1: fetch + compute ───────────────────────────────────
cutoff_check = pd.Timestamp.now().normalize() - pd.Timedelta(days=POLY_LOOKBACK_DAYS)
print("\nFetching price data and querying Polygon.io for recent earnings...")
print(f"  (Polygon free tier: ~{POLY_LOOKBACK_DAYS}-day window, "
      f"{POLY_MIN_INTERVAL:.0f}s between calls — older dates use ATR fallback)\n")
all_trades = {}
all_data   = {}
for ticker, earn_dates in STOCKS.items():
    in_range = sum(1 for d in earn_dates
                   if pd.Timestamp(d) - pd.Timedelta(days=1) >= cutoff_check)
    est_min  = in_range * 4 * POLY_MIN_INTERVAL / 60
    if in_range:
        print(f"  {ticker}  ({in_range} dates in Polygon window, "
              f"est {est_min:.1f} min)...", flush=True)
    else:
        print(f"  {ticker}  (all dates beyond window — ATR fallback)...",
              end=' ', flush=True)
    data              = fetch_data(ticker)
    all_data[ticker]  = data
    trades            = compute_trades(ticker, earn_dates, data)
    all_trades[ticker] = trades
    n_real = sum(1 for t in trades if t['source'] == 'real')
    print(f"    → {len(trades)} trades  ({n_real} live options, "
          f"{len(trades)-n_real} ATR fallback)")

# ── Step 2: filter table ──────────────────────────────────────
filter_results = {}
for ticker, trades in all_trades.items():
    if not trades:
        filter_results[ticker] = dict(avg_atr=0, avg_move=0, passes=False)
        continue
    avg_atr  = sum(t['atr_pct']  for t in trades) / len(trades)
    avg_move = sum(t['move_pct'] for t in trades) / len(trades)
    filter_results[ticker] = dict(avg_atr=avg_atr, avg_move=avg_move,
                                  passes=avg_atr > avg_move)

print(f"\n{'═'*62}")
print(f"  ENTRY FILTER — avg ATR proxy % vs avg actual earnings move %")
print(f"{'═'*62}")
print(f"  {'Ticker':<6} {'Trades':>7} {'Avg ATR%':>9} {'Avg Move%':>10} "
      f"{'Edge':>7}  {'Decision':>9}")
print(f"  {'─'*6}  {'─'*6}  {'─'*8}  {'─'*9}  {'─'*6}  {'─'*9}")
for ticker, fr in filter_results.items():
    n_t  = len(all_trades[ticker])
    edge = fr['avg_atr'] - fr['avg_move']
    badge = "PASS ✓" if fr['passes'] else "SKIP ✗"
    print(f"  {ticker:<6} {n_t:>7} {fr['avg_atr']:>8.2f}%  "
          f"{fr['avg_move']:>8.2f}%  {edge:>+6.2f}%  {badge}")
print(f"{'═'*62}")

# ── Step 3: per-stock detail (passing stocks) ─────────────────
passing_trades = []

HDR = (f"  {'Date':<12} {'Strike':>7} {'ATR%':>5} "
       f"{'ATR $':>7} {'Opt $':>8} {'Src':>4} "
       f"{'Buy/c':>7} {'Move%':>7} {'SL':>2} {'P&L(opt)':>10}")
DIV = "  " + "─" * 74

for ticker, fr in filter_results.items():
    trades = all_trades[ticker]
    n_t    = len(trades)

    if not fr['passes']:
        print(f"\n  {ticker}  [SKIP ✗]  avg ATR {fr['avg_atr']:.2f}% "
              f"< avg move {fr['avg_move']:.2f}%  — {n_t} trades excluded")
        continue

    iso_port = PORTFOLIO_INIT
    rows, opt_pnls = [], []
    n_real_t = 0
    for t in trades:
        n_c   = max(1, int((iso_port * RISK_PCT) / t['sell_opt']))
        pnl   = (t['sell_opt'] - t['buy_opt']) * n_c
        iso_port += pnl
        opt_pnls.append(pnl)
        if t['source'] == 'real':
            n_real_t += 1
        rows.append((t, n_c, pnl))
        passing_trades.append(t)

    wins_t   = sum(1 for p in opt_pnls if p > 0)
    tot_t    = sum(opt_pnls)
    src_note = (f"{n_real_t} live" if n_real_t else "all ATR fallback")

    print(f"\n{'═'*78}")
    print(f"  {ticker}  [PASS ✓]  avg ATR {fr['avg_atr']:.2f}%  vs  "
          f"avg move {fr['avg_move']:.2f}%  |  {src_note}")
    print(f"  {n_t} trades  |  {wins_t/n_t*100:.0f}% win  |  "
          f"avg ${tot_t/n_t:,.0f}  |  total ${tot_t:,.0f}  (isolated $50k)")
    print(f"{'═'*78}")
    print(HDR)
    print(DIV)
    for t, n_c, pnl in rows:
        sl   = "SL" if t['stopped_opt'] else "  "
        sgn  = '+' if pnl >= 0 else '-'
        # show opt price; mark with * if it differs from ATR
        opt_s = f"{t['sell_opt']:>8.0f}" if t['source'] == 'real' else \
                f"{t['sell_opt']:>7.0f}*"
        src_s = "opt" if t['source'] == 'real' else "atr"
        print(f"  {t['date']:<12} {t['prev_close']:>7.2f} {t['atr_pct']:>4.1f}% "
              f"{t['sell_atr']:>7.0f} {opt_s} {src_s:>4} "
              f"{t['buy_opt']:>7.0f} {t['signed_move']:>+7.1f}% {sl:>2}  "
              f"{sgn}${abs(pnl):>7.0f}")
    print(DIV)

# ── Step 4: combined portfolio — run BOTH paths ───────────────
passing_trades.sort(key=lambda t: t['earn_dt'])
n_pass_tickers = sum(1 for fr in filter_results.values() if fr['passes'])
n_real_total   = sum(1 for t in passing_trades if t['source'] == 'real')
n_atr_total    = len(passing_trades) - n_real_total

print(f"\n{'═'*78}")
print(f"  COMBINED PORTFOLIO — {n_pass_tickers} passing stocks, "
      f"{len(passing_trades)} trades")
print(f"  Options source: {n_real_total} live  |  {n_atr_total} ATR fallback")
print(f"{'═'*78}")

if passing_trades:
    first_dt = passing_trades[0]['earn_dt']
    last_dt  = passing_trades[-1]['earn_dt']

    # Run both portfolio simulations
    fv_atr, pr_atr, pv_atr, pl_atr = run_portfolio(passing_trades, use_opt=False)
    fv_opt, pr_opt, pv_opt, pl_opt = run_portfolio(passing_trades, use_opt=True)

    m_atr = summary_metrics(pl_atr, pr_atr, pv_atr, first_dt, last_dt)
    m_opt = summary_metrics(pl_opt, pr_opt, pv_opt, first_dt, last_dt)

    # Per-stock contribution (opt path)
    print(f"\n  {'Ticker':<6} {'Trades':>7} {'Win%':>6} {'Avg P&L':>9} "
          f"{'Total P&L':>11} {'Live opts':>10}  {'Filter'}")
    print(f"  {'─'*6}  {'─'*6}  {'─'*5}  {'─'*9}  {'─'*10}  {'─'*9}  {'─'*7}")
    for ticker, fr in filter_results.items():
        trades = all_trades[ticker]
        if not trades:
            continue
        badge  = "PASS ✓" if fr['passes'] else "SKIP ✗"
        t_pnls = [(t['sell_opt'] - t['buy_opt']) for t in trades]
        wins_t = sum(1 for p in t_pnls if p > 0)
        n_real_t = sum(1 for t in trades if t['source'] == 'real')
        print(f"  {ticker:<6} {len(trades):>7} {wins_t/len(trades)*100:>5.0f}%  "
              f"{'${:,.0f}'.format(sum(t_pnls)/len(trades)):>9}  "
              f"{'${:,.0f}'.format(sum(t_pnls)):>10}  "
              f"{n_real_t:>4}/{len(trades):<4}  {badge}")

    # ── Side-by-side comparison ───────────────────────────────
    W   = 22
    rf  = RISK_FREE_RATE * 100
    pct = len(passing_trades)

    # Pre-format every value that would need escaped quotes inside an f-string
    live_atr_s  = "0 (0%)"
    live_opt_s  = f"{n_real_total} ({n_real_total/pct*100:.0f}%)"
    fall_atr_s  = f"{pct} (100%)"
    fall_opt_s  = f"{n_atr_total} ({n_atr_total/pct*100:.0f}%)"
    wr_atr_s    = f"{m_atr['wins']/m_atr['n']*100:.0f}%"
    wr_opt_s    = f"{m_opt['wins']/m_opt['n']*100:.0f}%"
    avg_atr_s   = "${:,.0f}".format(m_atr['avg_pnl'])
    avg_opt_s   = "${:,.0f}".format(m_opt['avg_pnl'])
    best_atr_s  = "${:,.0f}".format(m_atr['best'])
    best_opt_s  = "${:,.0f}".format(m_opt['best'])
    worst_atr_s = "${:,.0f}".format(m_atr['worst'])
    worst_opt_s = "${:,.0f}".format(m_opt['worst'])
    start_s     = "${:,.0f}".format(PORTFOLIO_INIT)
    fv_atr_s    = "${:,.0f}".format(m_atr['final_v'])
    fv_opt_s    = "${:,.0f}".format(m_opt['final_v'])
    tp_atr_s    = "${:,.0f} ({:+.1f}%)".format(m_atr['tot_pnl'], m_atr['tot_pnl']/PORTFOLIO_INIT*100)
    tp_opt_s    = "${:,.0f} ({:+.1f}%)".format(m_opt['tot_pnl'], m_opt['tot_pnl']/PORTFOLIO_INIT*100)
    cagr_atr_s  = f"{m_atr['cagr']*100:+.1f}%"
    cagr_opt_s  = f"{m_opt['cagr']*100:+.1f}%"
    dd_atr_s    = f"{m_atr['max_dd']*100:.1f}%"
    dd_opt_s    = f"{m_opt['max_dd']*100:.1f}%"
    sh_atr_s    = f"{m_atr['sharpe']:.2f}  (rf={rf:.1f}%)"
    sh_opt_s    = f"{m_opt['sharpe']:.2f}  (rf={rf:.1f}%)"

    print(f"\n{'═'*68}")
    print(f"  COMPARISON: ATR Proxy vs Real Options (+ ATR fallback)")
    print(f"  Period: {first_dt.date()} to {last_dt.date()} "
          f"({m_atr['n_years']:.1f} yrs, ~{m_atr['tpy']:.1f} trades/yr)")
    print(f"{'═'*68}")
    print(f"  {'Metric':<26} {'ATR Proxy':>{W}}  {'Real Options':>{W}}")
    print(f"  {'─'*26}  {'─'*W}  {'─'*W}")
    print(f"  {'Trades':<26} {m_atr['n']:>{W}}  {m_opt['n']:>{W}}")
    print(f"  {'Live options used':<26} {live_atr_s:>{W}}  {live_opt_s:>{W}}")
    print(f"  {'ATR fallback used':<26} {fall_atr_s:>{W}}  {fall_opt_s:>{W}}")
    print(f"  {'Win rate':<26} {wr_atr_s:>{W}}  {wr_opt_s:>{W}}")
    print(f"  {'Avg P&L / trade':<26} {avg_atr_s:>{W}}  {avg_opt_s:>{W}}")
    print(f"  {'Best trade':<26} {best_atr_s:>{W}}  {best_opt_s:>{W}}")
    print(f"  {'Worst trade':<26} {worst_atr_s:>{W}}  {worst_opt_s:>{W}}")
    print(f"  {'─'*26}  {'─'*W}  {'─'*W}")
    print(f"  {'Starting capital':<26} {start_s:>{W}}  {start_s:>{W}}")
    print(f"  {'Final portfolio':<26} {fv_atr_s:>{W}}  {fv_opt_s:>{W}}")
    print(f"  {'Total P&L':<26} {tp_atr_s:>{W}}  {tp_opt_s:>{W}}")
    print(f"  {'─'*26}  {'─'*W}  {'─'*W}")
    print(f"  {'CAGR':<26} {cagr_atr_s:>{W}}  {cagr_opt_s:>{W}}")
    print(f"  {'Max drawdown':<26} {dd_atr_s:>{W}}  {dd_opt_s:>{W}}")
    print(f"  {'Sharpe ratio':<26} {sh_atr_s:>{W}}  {sh_opt_s:>{W}}")
    print(f"{'═'*68}")

    if n_real_total == 0:
        print(f"""
  NOTE: All {len(passing_trades)} trades fell back to ATR proxy.
  Polygon free tier covers ~{POLY_LOOKBACK_DAYS} days of historical data; earlier
  earnings dates return HTTP 403.  To get real options data for older
  dates, upgrade your Polygon plan (Starter $29/mo adds 5 yrs stock
  history; Options add-on or Advanced plan required for options OHLCV).
""")
    else:
        n_atr_f = len(passing_trades) - n_real_total
        print(f"""
  {n_real_total}/{len(passing_trades)} trades used live Polygon options data
  ({n_atr_f} older trades fell back to ATR proxy).
  Difference in metrics reflects real vs proxy pricing for recent trades.
""")

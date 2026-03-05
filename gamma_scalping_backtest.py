"""
Delta-Neutral Gamma Scalping Backtest
Minimum Viable Version
-------------------------------
Strategy:
  - Buy 1 ATM straddle (1 call + 1 put) at t=0
  - Each call controls 100 shares (1 contract)
  - Re-hedge when |net delta| > 20 shares
  - Track option value, stock P&L, total P&L
"""

import random
import math
import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt
import numpy as np
import yfinance as yf
import pandas as pd

# ─────────────────────────────────────────
# CONFIG
# ─────────────────────────────────────────
STARTING_PRICE   = 500.0     # SPY starting price
NUM_DAYS         = 60        # simulation length in days
DAILY_VOLATILITY = 0.01      # ~1% daily realized vol (realistic SPY)
IMPLIED_VOL      = 0.16      # annualized implied vol (~1% daily × √252 ≈ 15.9%)
CONTRACT_MULT    = 100       # 1 contract = 100 shares
HEDGE_THRESHOLD  = 20        # re-hedge if |net delta| > this many shares
TRANSACTION_COST = 0.01      # $0.01 per share per hedge trade
VIX_LEVEL        = 15        # default VIX threshold; IV = VIX / 100 (annualized)
RANDOM_SEED          = 42
NUM_SIMULATIONS      = 1000
VIX_ENTRY_THRESHOLD  = 16    # only enter straddle when VIX < this level
WINDOW_STEP_DAYS     = 21    # advance entry check by this many trading days (≈ monthly)
REALIZED_VOL_DAYS    = 20    # look-back window for realized vol calculation
STOP_LOSS_MULTIPLE   = 2.0   # short straddle: exit if loss > this × premium collected


# ─────────────────────────────────────────
# SIMULATE SPY PRICE PATH
# ─────────────────────────────────────────
def simulate_prices(start, num_days, daily_vol):
    """Generate a simple random walk price series."""
    prices = [start]
    for _ in range(num_days):
        change = prices[-1] * random.gauss(0, daily_vol)
        prices.append(round(prices[-1] + change, 4))
    return prices


# ─────────────────────────────────────────
# APPROXIMATE OPTION DELTA
# ─────────────────────────────────────────
def get_call_delta(price, strike):
    """
    Simple linear delta approximation around ATM.
    Call delta shifts ±0.05 for every 1% move away from strike.
    Clamped between 0.2 and 0.8.
    """
    pct_move = (price - strike) / strike
    delta = 0.5 + (pct_move * 5)        # 1% move = 0.05 delta shift
    return max(0.2, min(0.8, delta))


# ─────────────────────────────────────────
# APPROXIMATE STRADDLE (OPTION) VALUE
# ─────────────────────────────────────────
def straddle_value(price, strike, initial_cost, day, num_days):
    """
    Approximate straddle value as intrinsic + time value.
    Time value decays proportionally to sqrt(days_remaining / total_days),
    mirroring how options decay faster as expiration approaches.
    """
    intrinsic = abs(price - strike) * CONTRACT_MULT
    days_remaining = max(num_days - day, 0)
    time_value_fraction = math.sqrt(days_remaining / num_days)
    time_value = initial_cost * time_value_fraction
    return intrinsic + time_value


# ─────────────────────────────────────────
# DYNAMIC STRADDLE PRICING (Black-Scholes approx)
# ─────────────────────────────────────────
def compute_straddle_cost(spot, iv_annual, num_days):
    """
    ATM straddle price ≈ 0.8 × S × IV × √(T/252), scaled by contract multiplier.
    This is the standard Black-Scholes approximation for an ATM straddle.
    IV is what the market charges; realized vol is what actually happens.
    """
    return 0.8 * spot * iv_annual * math.sqrt(num_days / 252) * CONTRACT_MULT


# ─────────────────────────────────────────
# SINGLE BACKTEST RUN
# ─────────────────────────────────────────
def run_single(seed=None, verbose=False, vol=None, implied_vol=None, prices=None):
    """Run one backtest. Returns (total_pnl, stock_pnl, option_pnl, transaction_costs, hedge_count).

    If prices is provided (list of real SPY closes, length NUM_DAYS+1), simulation is
    skipped and those prices are used directly. straddle_cost is anchored to prices[0]
    so it scales correctly at any SPY level, not just STARTING_PRICE.
    """
    if seed is not None:
        random.seed(seed)

    daily_vol = vol         if vol         is not None else DAILY_VOLATILITY
    iv        = implied_vol if implied_vol is not None else IMPLIED_VOL

    if prices is None:
        prices = simulate_prices(STARTING_PRICE, NUM_DAYS, daily_vol)

    straddle_cost = compute_straddle_cost(prices[0], iv, NUM_DAYS)
    strike        = prices[0]

    stock_position    = 0.0
    stock_cost_basis  = 0.0
    hedge_count       = 0
    transaction_costs = 0.0

    if verbose:
        print("=" * 55)
        print("  DELTA-NEUTRAL GAMMA SCALPING BACKTEST")
        print("=" * 55)
        print(f"  Start Price   : ${prices[0]:.2f}")
        print(f"  Strike        : ${strike:.2f}")
        print(f"  Implied Vol   : {iv*100:.1f}% annualized")
        print(f"  Realized Vol  : {daily_vol*100:.2f}% daily ({daily_vol*math.sqrt(252)*100:.1f}% ann.)")
        print(f"  Straddle Cost : ${straddle_cost:.2f}")
        print(f"  Days          : {NUM_DAYS}")
        print(f"  Hedge Trigger : |delta| > {HEDGE_THRESHOLD} shares")
        print("=" * 55)

    for i, price in enumerate(prices):
        call_delta          = get_call_delta(price, strike)
        put_delta           = call_delta - 1.0
        option_delta_shares = (call_delta + put_delta) * CONTRACT_MULT
        net_delta           = option_delta_shares + stock_position

        if abs(net_delta) > HEDGE_THRESHOLD:
            shares_to_trade    = -net_delta
            stock_cost_basis  += shares_to_trade * price
            stock_position    += shares_to_trade
            transaction_costs += abs(shares_to_trade) * TRANSACTION_COST
            hedge_count       += 1

            if verbose and i > 0:
                direction = "BUY" if shares_to_trade > 0 else "SELL"
                print(f"  Day {i:>3} | Price ${price:.2f} | {direction} {abs(shares_to_trade):.1f} shares | "
                      f"Net Δ before: {net_delta:.1f}")

    final_price      = prices[-1]
    stock_pnl        = (stock_position * final_price) - stock_cost_basis
    option_value_now = straddle_value(final_price, strike, straddle_cost, NUM_DAYS, NUM_DAYS)
    option_pnl       = option_value_now - straddle_cost
    total_pnl        = stock_pnl + option_pnl - transaction_costs

    if verbose:
        print()
        print("=" * 55)
        print("  RESULTS")
        print("=" * 55)
        print(f"  Start Price       : ${prices[0]:.2f}")
        print(f"  End Price         : ${final_price:.2f}")
        print(f"  Price Move        : {((final_price/prices[0])-1)*100:.2f}%")
        print(f"  Hedges Executed   : {hedge_count}")
        print(f"  Stock P&L         : ${stock_pnl:>10.2f}")
        print(f"  Option P&L        : ${option_pnl:>10.2f}")
        print(f"  Transaction Costs : ${-transaction_costs:>10.2f}")
        print(f"  ─────────────────────────────────────")
        print(f"  TOTAL P&L         : ${total_pnl:>10.2f}")
        print("=" * 55)

    return total_pnl, stock_pnl, option_pnl, transaction_costs, hedge_count


# ─────────────────────────────────────────
# SHORT STRADDLE BACKTEST (single window)
# ─────────────────────────────────────────
def run_short(prices, implied_vol, stop_loss_multiple=STOP_LOSS_MULTIPLE):
    """
    Sell one ATM straddle and delta-hedge daily, collecting premium upfront.

    P&L mechanics (mirror image of long):
      - Theta now earns money: the straddle decays toward zero each day → profit.
      - Gamma now costs money: large moves force delta hedges that buy high / sell
        low, generating losses. For the short seller, option_delta = -(long_delta),
        so we BUY stock when price rises and SELL when it falls — the opposite of
        the profitable gamma-scalping direction.
      - Stop-loss: if total unrealized loss exceeds stop_loss_multiple × premium
        collected, close everything immediately at that day's prices.

    Returns:
        (total_pnl, option_pnl, stock_pnl, txn_costs, hedge_count,
         stopped_out: bool, stop_day: int | None)
    """
    num_days      = len(prices) - 1
    iv            = implied_vol
    straddle_cost = compute_straddle_cost(prices[0], iv, num_days)
    strike        = prices[0]

    stock_position    = 0.0
    stock_cost_basis  = 0.0
    transaction_costs = 0.0
    hedge_count       = 0

    for i, price in enumerate(prices):
        # SHORT option delta = negative of long option delta
        call_delta          = get_call_delta(price, strike)
        put_delta           = call_delta - 1.0
        option_delta_shares = -(call_delta + put_delta) * CONTRACT_MULT  # sign flipped
        net_delta           = option_delta_shares + stock_position

        if abs(net_delta) > HEDGE_THRESHOLD:
            shares_to_trade    = -net_delta
            stock_cost_basis  += shares_to_trade * price
            stock_position    += shares_to_trade
            transaction_costs += abs(shares_to_trade) * TRANSACTION_COST
            hedge_count       += 1

        # Check stop-loss after the first day
        if i > 0:
            current_val          = straddle_value(price, strike, straddle_cost, i, num_days)
            unreal_option_pnl    = straddle_cost - current_val          # positive = decaying
            unreal_stock_pnl     = stock_position * price - stock_cost_basis
            unreal_total         = unreal_option_pnl + unreal_stock_pnl - transaction_costs

            if unreal_total < -stop_loss_multiple * straddle_cost:
                return (unreal_total,
                        unreal_option_pnl, unreal_stock_pnl,
                        transaction_costs, hedge_count,
                        True, i)

    # Normal expiration
    final_price  = prices[-1]
    final_val    = straddle_value(final_price, strike, straddle_cost, num_days, num_days)
    option_pnl   = straddle_cost - final_val
    stock_pnl    = stock_position * final_price - stock_cost_basis
    total_pnl    = option_pnl + stock_pnl - transaction_costs
    return total_pnl, option_pnl, stock_pnl, transaction_costs, hedge_count, False, None


# ─────────────────────────────────────────
# FETCH REAL SPY + VIX DATA
# ─────────────────────────────────────────
def fetch_spy_vix(period='2y'):
    """Download SPY and ^VIX from yfinance, align on common dates, return two Series."""
    spy_raw = yf.download('SPY',  period=period, auto_adjust=True,  progress=False)
    vix_raw = yf.download('^VIX', period=period, auto_adjust=False, progress=False)

    spy_close = spy_raw['Close'].squeeze()
    vix_close = vix_raw['Close'].squeeze()

    # Strip timezone info if present so the two indexes can intersect cleanly
    if spy_close.index.tz is not None:
        spy_close.index = spy_close.index.tz_localize(None)
    if vix_close.index.tz is not None:
        vix_close.index = vix_close.index.tz_localize(None)

    common = spy_close.index.intersection(vix_close.index)
    spy_close = spy_close.loc[common].sort_index()
    vix_close = vix_close.loc[common].sort_index()

    print(f"  Data: {len(common)} aligned trading days "
          f"({common[0].date()} → {common[-1].date()})")
    return spy_close, vix_close


# ─────────────────────────────────────────
# REALIZED VOLATILITY CALCULATOR
# ─────────────────────────────────────────
def calc_realized_vol(prices):
    """
    Annualized realized vol from a price series using log returns.
    Requires at least 2 prices; uses sample std (ddof=1).
    Returns decimal (e.g., 0.182 = 18.2% annualized).
    """
    arr         = np.array(prices)
    log_returns = np.log(arr[1:] / arr[:-1])
    return float(log_returns.std(ddof=1) * math.sqrt(252))


# ─────────────────────────────────────────
# REAL-DATA BACKTEST (SPY + VIX): LONG vs SHORT
# ─────────────────────────────────────────
def run_real_backtest(vix_threshold=VIX_ENTRY_THRESHOLD):
    """
    Run both long AND short straddle on each qualifying SPY window.

    Entry filter: VIX < vix_threshold (same for both strategies).

    Long straddle:
      Buy the straddle; delta-hedge daily.
      Theta hurts (straddle decays against you); gamma helps (each hedge locks
      in a buy-low / sell-high profit when SPY moves).

    Short straddle:
      Sell the straddle; collect premium; delta-hedge daily.
      Theta helps (straddle decays in your favour); gamma hurts (forced to buy
      high / sell low on each rebalance).
      Stop-loss: if total unrealized loss exceeds STOP_LOSS_MULTIPLE x premium,
      close the position immediately at that day's prices.

    The 20-day realized vol is shown at each entry for context.
    """
    print("=" * 70)
    print("  REAL-DATA BACKTEST: LONG vs SHORT STRADDLE  (SPY + ^VIX)")
    print(f"  Entry filter : VIX < {vix_threshold}")
    print(f"  Stop-loss    : {STOP_LOSS_MULTIPLE:.0f}x premium collected  (short straddle only)")
    print(f"  Window: {NUM_DAYS} days  |  Step: {WINDOW_STEP_DAYS} days")
    print("=" * 70)

    spy, vix   = fetch_spy_vix()
    prices_arr = spy.values
    dates_arr  = spy.index
    n          = len(prices_arr)

    log_ret   = np.log(spy / spy.shift(1))
    rv_series = log_ret.rolling(REALIZED_VOL_DAYS).std() * math.sqrt(252) * 100

    long_results   = []
    short_results  = []
    regime_results = []   # picks long or short per-window based on carry signal
    skipped_vix    = 0

    i = 0
    while i + NUM_DAYS < n:
        if i < REALIZED_VOL_DAYS:
            i += WINDOW_STEP_DAYS
            continue

        vix_now = float(vix.iloc[i])
        rv_now  = float(rv_series.iloc[i])

        if vix_now >= vix_threshold:
            skipped_vix += 1
            i += WINDOW_STEP_DAYS
            continue

        window = prices_arr[i : i + NUM_DAYS + 1].tolist()
        iv     = vix_now / 100.0
        meta   = {
            'entry_date' : dates_arr[i],
            'exit_date'  : dates_arr[i + NUM_DAYS],
            'vix'        : vix_now,
            'rv_pct'     : rv_now,
        }

        # ── Long straddle ──────────────────────────────
        lpnl, _, _, _, lhedges = run_single(prices=window, implied_vol=iv)
        long_results.append({**meta,
            'total_pnl': lpnl, 'win': lpnl > 0,
            'hedges': lhedges, 'stopped_out': False, 'stop_day': None,
        })

        # ── Short straddle ─────────────────────────────
        spnl, _, _, _, shedges, stopped, stop_day = run_short(
            prices=window, implied_vol=iv
        )
        short_results.append({**meta,
            'total_pnl': spnl, 'win': spnl > 0,
            'hedges': shedges, 'stopped_out': stopped, 'stop_day': stop_day,
        })

        # ── Regime-switching straddle ───────────────────
        # Rule: VIX < realized vol → IV is cheap → BUY (positive carry)
        #       VIX ≥ realized vol → IV is rich  → SELL (collect expensive premium)
        if vix_now < rv_now:
            choice = 'LONG'
            rpnl, rhedges, rstopped, rstop_day = lpnl, lhedges, False, None
        else:
            choice = 'SHORT'
            rpnl, rhedges, rstopped, rstop_day = spnl, shedges, stopped, stop_day
        regime_results.append({**meta,
            'total_pnl': rpnl, 'win': rpnl > 0,
            'hedges': rhedges, 'stopped_out': rstopped, 'stop_day': rstop_day,
            'choice': choice,
        })

        i += WINDOW_STEP_DAYS

    n_trades = len(long_results)
    if n_trades == 0:
        print("  No trades taken — VIX never crossed below threshold in dataset.")
        return

    # ── Per-trade table ────────────────────────────────────────────
    print(f"\n  {'Entry':<12} {'Exit':<12} {'VIX':>5}  {'RealVol':>8}"
          f"  {'Long P&L':>10}  {'Short P&L':>10}  {'Regime':>6}  {'Regime P&L':>10}  {'Stop?':>8}")
    print("  " + "─" * 93)
    for l, s, r in zip(long_results, short_results, regime_results):
        l_sign   = "+" if l['win'] else "-"
        s_sign   = "+" if s['win'] else "-"
        r_sign   = "+" if r['win'] else "-"
        stop_str = f"Day {s['stop_day']:>2}" if s['stopped_out'] else "No"
        print(f"  {str(l['entry_date'].date()):<12} {str(l['exit_date'].date()):<12}"
              f" {l['vix']:>5.1f}  {l['rv_pct']:>7.1f}%"
              f"  {l_sign}${abs(l['total_pnl']):>8.0f}"
              f"  {s_sign}${abs(s['total_pnl']):>8.0f}"
              f"  {r['choice']:>6}"
              f"  {r_sign}${abs(r['total_pnl']):>8.0f}"
              f"  {stop_str:>8}")

    # ── Side-by-side summary ───────────────────────────────────────
    def stats(results):
        pnls  = [t['total_pnl'] for t in results]
        wins  = sum(1 for t in results if t['win'])
        stops = sum(1 for t in results if t['stopped_out'])
        return (len(results), wins / len(results) * 100,
                sum(pnls) / len(results), sum(pnls),
                max(pnls), min(pnls), stops)

    n1, wr1, avg1, tot1, best1, worst1, so1 = stats(long_results)
    n2, wr2, avg2, tot2, best2, worst2, so2 = stats(short_results)
    n3, wr3, avg3, tot3, best3, worst3, so3 = stats(regime_results)
    n_long_chose  = sum(1 for r in regime_results if r['choice'] == 'LONG')
    n_short_chose = sum(1 for r in regime_results if r['choice'] == 'SHORT')

    W = 18
    print(f"\n  {'─'*86}")
    print(f"  {'Metric':<26} {'Long Straddle':>{W}}  {'Short Straddle':>{W}}  {'Regime-Switch':>{W}}")
    print(f"  {'─'*26}  {'─'*W}  {'─'*W}  {'─'*W}")
    print(f"  {'Trades':<26} {n1:>{W}}  {n2:>{W}}  {n3:>{W}}")
    print(f"  {'Win rate':<26} {wr1:>{W-1}.1f}%  {wr2:>{W-1}.1f}%  {wr3:>{W-1}.1f}%")
    print(f"  {'Avg P&L per trade':<26} {'${:,.0f}'.format(avg1):>{W}}  {'${:,.0f}'.format(avg2):>{W}}  {'${:,.0f}'.format(avg3):>{W}}")
    print(f"  {'Best trade':<26} {'${:,.0f}'.format(best1):>{W}}  {'${:,.0f}'.format(best2):>{W}}  {'${:,.0f}'.format(best3):>{W}}")
    print(f"  {'Worst trade':<26} {'${:,.0f}'.format(worst1):>{W}}  {'${:,.0f}'.format(worst2):>{W}}  {'${:,.0f}'.format(worst3):>{W}}")
    print(f"  {'Stop-outs':<26} {so1:>{W}}  {so2:>{W}}  {so3:>{W}}")
    print(f"  {'─'*26}  {'─'*W}  {'─'*W}  {'─'*W}")
    print(f"  {'TOTAL P&L':<26} {'${:,.0f}'.format(tot1):>{W}}  {'${:,.0f}'.format(tot2):>{W}}  {'${:,.0f}'.format(tot3):>{W}}")
    print(f"  {'─'*86}")
    print(f"  Regime chose LONG: {n_long_chose} trades | Regime chose SHORT: {n_short_chose} trades")
    print(f"  Trades skipped (VIX >= {vix_threshold}): {skipped_vix}")
    print("=" * 70)

    # ── Plot ──────────────────────────────────────────────────────
    entry_dates  = [t['entry_date'] for t in long_results]
    stop_dates   = [t['entry_date'] for t in short_results if t['stopped_out']]
    stop_prices  = [float(spy.loc[d]) for d in stop_dates]
    cum_long     = list(pd.Series([t['total_pnl'] for t in long_results]).cumsum())
    cum_short    = list(pd.Series([t['total_pnl'] for t in short_results]).cumsum())
    cum_regime   = list(pd.Series([t['total_pnl'] for t in regime_results]).cumsum())
    rv_aligned   = rv_series.reindex(vix.index)
    tnums        = list(range(1, n_trades + 1))

    # Separate entry dates by regime choice for color-coded markers
    long_entry_dates   = [r['entry_date'] for r in regime_results if r['choice'] == 'LONG']
    short_entry_dates  = [r['entry_date'] for r in regime_results if r['choice'] == 'SHORT']
    long_entry_prices  = [float(spy.loc[d]) for d in long_entry_dates]
    short_entry_prices = [float(spy.loc[d]) for d in short_entry_dates]

    fig, (ax1, ax2, ax3) = plt.subplots(3, 1, figsize=(14, 12),
                                         gridspec_kw={'height_ratios': [2, 1.5, 1.5]})
    fig.suptitle(
        f'Real SPY: Long vs Short vs Regime-Switch  |  VIX < {vix_threshold} entry filter\n'
        f'Long: {n1}T {wr1:.0f}% win P&L={tot1:,.0f}  |  '
        f'Short: {n2}T {wr2:.0f}% win P&L={tot2:,.0f} ({so2} stops)  |  '
        f'Regime: {n3}T {wr3:.0f}% win P&L={tot3:,.0f} ({n_long_chose}L/{n_short_chose}S)',
        fontsize=11
    )

    # Panel 1 — SPY price with color-coded entry markers by regime choice
    ax1.plot(spy.index, spy.values, color='steelblue', linewidth=1.0, label='SPY Close')
    if long_entry_dates:
        ax1.scatter(long_entry_dates, long_entry_prices, color='#2ecc71', s=80, zorder=5,
                    marker='^', label='Regime: went LONG')
    if short_entry_dates:
        ax1.scatter(short_entry_dates, short_entry_prices, color='darkorange', s=80, zorder=5,
                    marker='v', label='Regime: went SHORT')
    if stop_dates:
        ax1.scatter(stop_dates, stop_prices, color='#e74c3c', s=110, zorder=6,
                    marker='x', linewidths=2.5, label='Short stop-out triggered')
    ax1.set_ylabel('SPY Price ($)', fontsize=10)
    ax1.set_title('SPY Price — Entry Markers Colored by Regime Choice (^ Long / v Short)', fontsize=11)
    ax1.legend(fontsize=9)
    ax1.grid(alpha=0.3)

    # Panel 2 — VIX vs 20-day realized vol
    ax2.plot(vix.index, vix.values, color='darkorange', linewidth=1.3,
             label='^VIX (implied vol)')
    ax2.plot(rv_aligned.index, rv_aligned.values, color='steelblue',
             linewidth=1.0, linestyle='--', alpha=0.85,
             label=f'{REALIZED_VOL_DAYS}-day realized vol (ann.)')
    ax2.axhline(vix_threshold, color='crimson', linewidth=1.0, linestyle=':',
                label=f'VIX entry threshold ({vix_threshold})')
    ax2.fill_between(vix.index, vix.values, rv_aligned,
                     where=(~rv_aligned.isna()) & (vix.values < rv_aligned.values),
                     alpha=0.15, color='#2ecc71', label='RealVol > VIX (long favoured)')
    ax2.fill_between(vix.index, vix.values, rv_aligned,
                     where=(~rv_aligned.isna()) & (vix.values >= rv_aligned.values),
                     alpha=0.10, color='#e74c3c', label='RealVol < VIX (short favoured)')
    ax2.set_ylabel('Volatility (%)', fontsize=10)
    ax2.set_title(f'VIX vs {REALIZED_VOL_DAYS}-Day Realized Vol', fontsize=11)
    ax2.legend(fontsize=8, ncol=2)
    ax2.grid(alpha=0.3)

    # Panel 3 — Cumulative P&L: all three strategies
    ax3.step(tnums, cum_long,   color='steelblue',   linewidth=2.2,
             where='post', label=f'Long straddle    (P&L={tot1:,.0f})')
    ax3.step(tnums, cum_short,  color='darkorange',  linewidth=2.2,
             where='post', label=f'Short straddle   (P&L={tot2:,.0f})')
    ax3.step(tnums, cum_regime, color='#9b59b6',     linewidth=2.5, linestyle='-.',
             where='post', label=f'Regime-switching (P&L={tot3:,.0f})')
    ax3.axhline(0, color='black', linewidth=0.8, linestyle='--')
    ax3.set_xlabel('Trade #', fontsize=10)
    ax3.set_ylabel('Cumulative P&L', fontsize=10)
    ax3.set_title('Cumulative P&L: Long vs Short vs Regime-Switch', fontsize=11)
    ax3.legend(fontsize=9)
    ax3.grid(alpha=0.3)

    plt.tight_layout()
    plt.savefig('/Users/sammorton/gamma_scalping_real_backtest.png', dpi=150)
    print("  Chart saved → gamma_scalping_real_backtest.png")


# ─────────────────────────────────────────
# MONTE CARLO
# ─────────────────────────────────────────
def run_monte_carlo(realized_vol=None, implied_vol=None, label=None):
    rv  = realized_vol if realized_vol is not None else DAILY_VOLATILITY
    iv  = implied_vol  if implied_vol  is not None else IMPLIED_VOL
    results      = [run_single(seed=i, vol=rv, implied_vol=iv) for i in range(NUM_SIMULATIONS)]
    pnls         = [r[0] for r in results]
    txn_costs    = [r[3] for r in results]
    gross_pnls   = [r[0] + r[3] for r in results]  # P&L before transaction costs

    win_rate     = sum(1 for p in pnls if p > 0) / NUM_SIMULATIONS * 100
    avg_pnl      = sum(pnls) / NUM_SIMULATIONS
    avg_gross    = sum(gross_pnls) / NUM_SIMULATIONS
    avg_txn      = sum(txn_costs) / NUM_SIMULATIONS
    best         = max(pnls)
    worst        = min(pnls)
    median       = sorted(pnls)[NUM_SIMULATIONS // 2]
    pct_5        = np.percentile(pnls, 5)
    pct_95       = np.percentile(pnls, 95)
    straddle_cost = compute_straddle_cost(STARTING_PRICE, iv, NUM_DAYS)

    title = label or f"Realized {rv*100:.2f}%/day | IV {iv*100:.1f}% ann."
    print("=" * 58)
    print(f"  MONTE CARLO  —  {title}")
    print(f"  {NUM_SIMULATIONS:,} simulations | Straddle cost: ${straddle_cost:.0f} | Txn: ${TRANSACTION_COST}/sh")
    print("=" * 58)
    print(f"  Win Rate          : {win_rate:.1f}%")
    print(f"  Average P&L       : ${avg_pnl:>10.2f}")
    print(f"  Median P&L        : ${median:>10.2f}")
    print(f"  Best Case         : ${best:>10.2f}")
    print(f"  Worst Case        : ${worst:>10.2f}")
    print(f"  5th Percentile    : ${pct_5:>10.2f}")
    print(f"  95th Percentile   : ${pct_95:>10.2f}")
    print(f"  ─────────────────────────────────────────")
    print(f"  Avg Gross P&L     : ${avg_gross:>10.2f}")
    print(f"  Avg Txn Costs     : ${-avg_txn:>10.2f}")
    print(f"  Txn Cost Drag     : {(avg_txn/avg_gross*100) if avg_gross else 0:>9.1f}%")
    print("=" * 55)

    # ── Plot ──────────────────────────────
    fig, ax = plt.subplots(figsize=(10, 6))

    n, bins, patches = ax.hist(pnls, bins=60, edgecolor='black', linewidth=0.4, color='steelblue', alpha=0.85)

    # Color wins/losses
    for patch, left in zip(patches, bins[:-1]):
        patch.set_facecolor('#2ecc71' if left >= 0 else '#e74c3c')
        patch.set_alpha(0.8)

    ax.axvline(0,       color='black',  linewidth=1.2, linestyle='--', label='Break-even')
    ax.axvline(avg_pnl, color='navy',   linewidth=1.5, linestyle='-',  label=f'Mean ${avg_pnl:,.0f}')
    ax.axvline(pct_5,   color='orange', linewidth=1.2, linestyle=':',  label=f'5th pct ${pct_5:,.0f}')
    ax.axvline(pct_95,  color='purple', linewidth=1.2, linestyle=':',  label=f'95th pct ${pct_95:,.0f}')

    ax.set_title(f'Delta-Neutral Gamma Scalping — P&L Distribution\n'
                 f'{NUM_SIMULATIONS:,} Simulations | {NUM_DAYS}-day | '
                 f'Realized {rv*100:.2f}%/day | IV {iv*100:.1f}% ann. | Win Rate: {win_rate:.1f}%',
                 fontsize=13)
    ax.set_xlabel('Total P&L ($)', fontsize=11)
    ax.set_ylabel('Frequency',     fontsize=11)
    ax.legend(fontsize=10)
    ax.grid(axis='y', alpha=0.3)

    plt.tight_layout()
    plt.savefig('/Users/sammorton/gamma_scalping_distribution.png', dpi=150)
    print("  Chart saved → gamma_scalping_distribution.png")


# ─────────────────────────────────────────
# BREAKEVEN VOL SWEEP
# ─────────────────────────────────────────
def find_breakeven_vol(implied_vol=None):
    iv         = implied_vol if implied_vol is not None else IMPLIED_VOL
    daily_iv   = iv / math.sqrt(252)
    vol_levels = [round(v, 4) for v in np.arange(0.005, 0.026, 0.0025)]
    avg_pnls   = []

    print("=" * 58)
    print(f"  REALIZED VS IMPLIED VOL SWEEP")
    print(f"  Fixed IV: {iv*100:.1f}% ann. (~{daily_iv*100:.2f}%/day) | "
          f"Straddle: ${compute_straddle_cost(STARTING_PRICE, iv, NUM_DAYS):.0f}")
    print(f"  {NUM_SIMULATIONS:,} simulations per level")
    print("=" * 58)
    print(f"  {'Realized':>10}  {'vs IV':>8}  {'Avg P&L':>10}  {'Win Rate':>9}")
    print(f"  {'─'*10}  {'─'*8}  {'─'*10}  {'─'*9}")

    for vol in vol_levels:
        results  = [run_single(seed=i, vol=vol, implied_vol=iv) for i in range(NUM_SIMULATIONS)]
        pnls     = [r[0] for r in results]
        avg_pnl  = sum(pnls) / NUM_SIMULATIONS
        win_rate = sum(1 for p in pnls if p > 0) / NUM_SIMULATIONS * 100
        avg_pnls.append(avg_pnl)
        ratio    = (vol / daily_iv - 1) * 100
        marker   = " ← IV" if abs(vol - daily_iv) < 0.0001 else ""
        print(f"  {vol*100:>9.2f}%  {ratio:>+7.0f}%  ${avg_pnl:>9.2f}  {win_rate:>8.1f}%{marker}")

    # Linear interpolation to find exact breakeven crossing
    breakeven_vol = None
    for i in range(len(avg_pnls) - 1):
        if avg_pnls[i] <= 0 <= avg_pnls[i + 1] or avg_pnls[i] >= 0 >= avg_pnls[i + 1]:
            v0, v1 = vol_levels[i], vol_levels[i + 1]
            p0, p1 = avg_pnls[i], avg_pnls[i + 1]
            breakeven_vol = v0 + (v1 - v0) * (-p0 / (p1 - p0))
            break

    print("=" * 58)
    if breakeven_vol is not None:
        print(f"  Breakeven: ~{breakeven_vol*100:.2f}%/day  "
              f"(~{breakeven_vol*math.sqrt(252)*100:.1f}% ann.)  |  "
              f"IV: {iv*100:.1f}% ann. (~{daily_iv*100:.2f}%/day)")
    else:
        print(f"  No zero-crossing found in sweep range.")
        print(f"  IV reference: {iv*100:.1f}% ann. (~{daily_iv*100:.2f}%/day)")
    print("=" * 58)

    # ── Plot ──────────────────────────────
    vol_pcts = [v * 100 for v in vol_levels]

    fig, ax = plt.subplots(figsize=(11, 6))
    ax.plot(vol_pcts, avg_pnls, color='steelblue', linewidth=2.5, marker='o',
            markersize=6, label='Avg P&L (realized vol sweep)')
    ax.axhline(0, color='black', linewidth=1.2, linestyle='--', label='Break-even ($0)')

    # Mark the implied vol level on x-axis
    ax.axvline(daily_iv * 100, color='darkorange', linewidth=1.8, linestyle='-.',
               label=f'Implied vol ({daily_iv*100:.2f}%/day = {iv*100:.1f}% ann.)')

    if breakeven_vol is not None:
        ax.axvline(breakeven_vol * 100, color='crimson', linewidth=1.5, linestyle=':',
                   label=f'Breakeven realized vol: {breakeven_vol*100:.2f}%/day')
        ax.plot(breakeven_vol * 100, 0, marker='*', markersize=16,
                color='crimson', zorder=5)

    # Shade profit / loss regions
    ax.fill_between(vol_pcts, avg_pnls, 0,
                    where=[p >= 0 for p in avg_pnls],
                    alpha=0.15, color='#2ecc71', label='Profitable (realized > IV)')
    ax.fill_between(vol_pcts, avg_pnls, 0,
                    where=[p < 0 for p in avg_pnls],
                    alpha=0.15, color='#e74c3c', label='Loss (realized < IV)')

    ax.set_title(f'Gamma Scalping — Avg P&L vs Realized Vol  (IV fixed at {iv*100:.1f}% ann.)\n'
                 f'{NUM_SIMULATIONS:,} simulations per level | ${TRANSACTION_COST}/share txn cost | '
                 f'{NUM_DAYS}-day expiry',
                 fontsize=13)
    ax.set_xlabel('Realized Daily Volatility (%)', fontsize=11)
    ax.set_ylabel('Average P&L ($)',               fontsize=11)
    ax.legend(fontsize=10)
    ax.grid(alpha=0.3)

    plt.tight_layout()
    plt.savefig('/Users/sammorton/gamma_scalping_breakeven.png', dpi=150)
    print("  Chart saved → gamma_scalping_breakeven.png")


# ─────────────────────────────────────────
# VIX-BASED ENTRY FILTER ANALYSIS
# ─────────────────────────────────────────
#
# VIX is the market's 30-day implied volatility forecast, annualized.
# We use it directly as our straddle's implied vol: IV = VIX / 100.
#
# The core entry logic:
#   Lower VIX  →  cheaper straddle  →  better edge for the buyer.
#
# Why? Gamma scalping profit comes from the GAP between realized vol and
# implied vol. If SPY keeps moving at ~1% daily (~16% ann.) but the straddle
# was priced at VIX=12 (12% IV), the buyer is getting positive vol carry:
# they paid for less vol than they'll collect through hedging.
#
# Conversely, at VIX=22 the straddle is expensive — the buyer needs SPY to
# move more than 22% annualized just to break even, which at 1% daily (~16%)
# it won't. High VIX = the market is already pricing in fear; buying then
# means overpaying for vol that has already peaked.
#
# Rule of thumb: enter when VIX < realized vol estimate; avoid when VIX > it.
#
def vix_scenario_analysis():
    realized_vol = DAILY_VOLATILITY  # fixed at 1% daily (~15.9% ann.) across all scenarios

    scenarios = [
        (12, "VIX=12  — cheap IV, strong buy signal"),
        (16, "VIX=16  — neutral, near fair value"),
        (22, "VIX=22  — expensive IV, avoid"),
    ]

    print("=" * 62)
    print("  VIX-BASED ENTRY FILTER — THREE REGIME ANALYSIS")
    print(f"  Realized vol fixed at {realized_vol*100:.1f}%/day "
          f"({realized_vol*math.sqrt(252)*100:.1f}% ann.) across all scenarios")
    print(f"  {'─'*58}")
    print(f"  {'VIX':>5}  {'IV (ann)':>9}  {'Straddle':>9}  "
          f"{'Avg P&L':>9}  {'Win Rate':>9}  {'5th Pct':>9}  {'95th Pct':>9}")
    print(f"  {'─'*5}  {'─'*9}  {'─'*9}  {'─'*9}  {'─'*9}  {'─'*9}  {'─'*9}")

    results_by_vix = []

    for vix, label in scenarios:
        iv            = vix / 100.0
        straddle_cost = compute_straddle_cost(STARTING_PRICE, iv, NUM_DAYS)
        runs          = [run_single(seed=i, vol=realized_vol, implied_vol=iv)
                         for i in range(NUM_SIMULATIONS)]
        pnls          = [r[0] for r in runs]
        avg_pnl       = sum(pnls) / NUM_SIMULATIONS
        win_rate      = sum(1 for p in pnls if p > 0) / NUM_SIMULATIONS * 100
        pct_5         = float(np.percentile(pnls, 5))
        pct_95        = float(np.percentile(pnls, 95))
        signal        = "BUY ✓" if iv < realized_vol * math.sqrt(252) else "PASS ✗"

        results_by_vix.append((vix, iv, straddle_cost, avg_pnl, win_rate, pct_5, pct_95, pnls, label))
        print(f"  {vix:>5}  {iv*100:>8.0f}%  ${straddle_cost:>8.0f}  "
              f"${avg_pnl:>8.0f}  {win_rate:>8.1f}%  ${pct_5:>8.0f}  ${pct_95:>8.0f}  [{signal}]")

    print("=" * 62)
    print(f"  [BUY ✓] = VIX-implied IV < realized vol → positive vol carry")
    print(f"  [PASS ✗] = VIX-implied IV > realized vol → negative vol carry")
    print("=" * 62)

    # ── Plot: two subplots side by side ──
    vix_labels  = [f"VIX={r[0]}" for r in results_by_vix]
    avg_pnls    = [r[3] for r in results_by_vix]
    win_rates   = [r[4] for r in results_by_vix]
    pct5s       = [r[5] for r in results_by_vix]
    pct95s      = [r[6] for r in results_by_vix]
    bar_colors  = ['#2ecc71' if p >= 0 else '#e74c3c' for p in avg_pnls]

    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(13, 6))
    fig.suptitle(
        f'VIX-Based Entry Filter — Gamma Scalping P&L by Regime\n'
        f'Realized vol fixed at {realized_vol*100:.1f}%/day '
        f'({realized_vol*math.sqrt(252)*100:.1f}% ann.) | '
        f'{NUM_SIMULATIONS:,} simulations per scenario | {NUM_DAYS}-day expiry',
        fontsize=13
    )

    # Left: Avg P&L bars with 5th/95th error bars
    x      = range(len(vix_labels))
    yerr_lo = [avg - lo for avg, lo in zip(avg_pnls, pct5s)]
    yerr_hi = [hi - avg for avg, hi in zip(avg_pnls, pct95s)]
    bars = ax1.bar(x, avg_pnls, color=bar_colors, edgecolor='black',
                   linewidth=0.8, alpha=0.85, width=0.5)
    ax1.errorbar(x, avg_pnls, yerr=[yerr_lo, yerr_hi],
                 fmt='none', color='black', capsize=8, linewidth=1.5,
                 label='5th–95th pct range')
    ax1.axhline(0, color='black', linewidth=1.0, linestyle='--')
    ax1.set_xticks(x)
    ax1.set_xticklabels(vix_labels, fontsize=11)
    ax1.set_ylabel('Average P&L ($)', fontsize=11)
    ax1.set_title('Average P&L by VIX Regime\n(error bars = 5th–95th percentile)', fontsize=11)
    ax1.legend(fontsize=9)
    ax1.grid(axis='y', alpha=0.3)
    for bar, val in zip(bars, avg_pnls):
        ax1.text(bar.get_x() + bar.get_width() / 2, val + (50 if val >= 0 else -150),
                 f'${val:,.0f}', ha='center', va='bottom', fontsize=10, fontweight='bold')

    # Right: Win rate bars
    wr_colors = ['#2ecc71' if w >= 50 else '#e74c3c' for w in win_rates]
    bars2 = ax2.bar(x, win_rates, color=wr_colors, edgecolor='black',
                    linewidth=0.8, alpha=0.85, width=0.5)
    ax2.axhline(50, color='black', linewidth=1.0, linestyle='--', label='50% (coin flip)')
    ax2.set_xticks(x)
    ax2.set_xticklabels(vix_labels, fontsize=11)
    ax2.set_ylabel('Win Rate (%)', fontsize=11)
    ax2.set_ylim(0, 105)
    ax2.set_title('Win Rate by VIX Regime', fontsize=11)
    ax2.legend(fontsize=9)
    ax2.grid(axis='y', alpha=0.3)
    for bar, val in zip(bars2, win_rates):
        ax2.text(bar.get_x() + bar.get_width() / 2, val + 1.5,
                 f'{val:.1f}%', ha='center', va='bottom', fontsize=10, fontweight='bold')

    plt.tight_layout()
    plt.savefig('/Users/sammorton/gamma_scalping_vix_regimes.png', dpi=150)
    print("  Chart saved → gamma_scalping_vix_regimes.png")


if __name__ == "__main__":
    # ── Real-data backtest ──
    run_real_backtest()
    print()

    # ── VIX regime analysis ──
    vix_scenario_analysis()
    print()

    iv       = IMPLIED_VOL
    daily_iv = iv / math.sqrt(252)

    # ── Scenario comparison: realized vs implied ──
    scenarios = [
        ("Realized << IV  (vol crush)",      daily_iv * 0.5,  iv),
        ("Realized = IV   (fair value)",      daily_iv,        iv),
        ("Realized >> IV  (vol expansion)",   daily_iv * 1.5,  iv),
    ]

    print("\n" + "=" * 58)
    print("  REALIZED vs IMPLIED VOL — SCENARIO COMPARISON")
    print(f"  Fixed IV: {iv*100:.1f}% ann. | Straddle: "
          f"${compute_straddle_cost(STARTING_PRICE, iv, NUM_DAYS):.0f}")
    print("=" * 58)
    print(f"  {'Scenario':<36} {'Avg P&L':>9}  {'Win Rate':>9}")
    print(f"  {'─'*36}  {'─'*9}  {'─'*9}")

    for label, rv, imp_v in scenarios:
        results  = [run_single(seed=i, vol=rv, implied_vol=imp_v) for i in range(NUM_SIMULATIONS)]
        pnls     = [r[0] for r in results]
        avg_pnl  = sum(pnls) / NUM_SIMULATIONS
        win_rate = sum(1 for p in pnls if p > 0) / NUM_SIMULATIONS * 100
        print(f"  {label:<36} ${avg_pnl:>8.0f}  {win_rate:>8.1f}%")

    print("=" * 58)
    print()

    # ── Full distribution at fair-value (realized = IV) ──
    run_monte_carlo(
        realized_vol=daily_iv,
        implied_vol=iv,
        label=f"Realized = IV  ({daily_iv*100:.2f}%/day = {iv*100:.1f}% ann.)"
    )
    print()

    # ── Breakeven sweep ──
    find_breakeven_vol(implied_vol=iv)

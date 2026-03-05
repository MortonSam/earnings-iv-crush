# Earnings IV Crush

Sell implied volatility before earnings announcements and close the position the next morning after the volatility crush. Implemented as an iron condor on Alpaca paper trading.

---

## Strategy Overview

Earnings announcements cause a sharp spike in implied volatility (IV) in the days leading up to the event. Once the announcement passes, IV collapses regardless of the stock's direction. This strategy captures that collapse by selling an ATM iron condor the afternoon before earnings and closing it at the next morning's open.

**Entry:** Sell an at-the-money iron condor the day before earnings.
- Bear call spread: sell ATM call + buy 5% OTM call (wing)
- Bull put spread: sell ATM put + buy 5% OTM put (wing)

**Exit:** Close all legs at market open the morning after earnings (9:31 AM ET).

**Stop-loss:** Buy-to-close any short leg that reaches 2× the premium collected for it.

The iron condor structure (vs. a naked straddle) keeps the position within Alpaca Level 3 options approval and caps the maximum loss to the wing width minus the net credit.

---

## Backtest Results

Tested on 100 earnings events across 8 large-cap stocks (MSFT, JNJ, PG, KO, V, HD, MCD, COST), 2019–2024.

| Metric | ATR Proxy | Real Options (Polygon) |
|---|---|---|
| Win rate | 75% | 79% |
| CAGR | +43.2% | +52.1% |
| Sharpe ratio | 2.59 | 3.21 |
| Final equity | $201k | $253k |
| Starting equity | $50k | $50k |

Real-options results use live historical premiums from Polygon.io for trades within the 2-year free-tier window (~22 of 100 trades). The ATR proxy estimates option premium as `1.25 × ATR(14) × 0.85` for the remainder.

---

## How It Works

### ATR Filter
Before entering, the script checks that the 14-day ATR is above a minimum threshold, confirming that there is enough volatility in the premium to make the trade worth the risk.

### Position Sizing
One iron condor (1 contract per spread leg) per earnings event. Wing width is 5% of the current stock price, rounded to the nearest $5 strike.

### Stop-Loss
Day stop orders are placed at 2× the bid price of each short leg at entry. Because options stops are `time_in_force: day`, they expire at the close. The close script checks the following morning whether each leg is still open or was already stopped out, and skips closed legs accordingly.

---

## Files

| File | Purpose |
|---|---|
| `earnings_iv_crush.py` | Backtest engine. Runs 100 trades across 8 stocks, outputs a full performance report. Uses Polygon.io for real option prices where available, ATR proxy otherwise. |
| `paper_trade.py` | Live paper trading. Fetches the current stock price, finds the ATM strike and nearest expiry, and places the iron condor via the Alpaca paper API. |
| `close_positions.py` | Scheduled close script. Sleeps until 9:31 AM ET on the earnings date, then closes all open legs in the correct order (short legs first to avoid margin issues). |
| `gamma_scalping_backtest.py` | Separate backtest for a delta-hedged gamma scalping strategy (exploratory). |
| `config.py` | API credentials. **Not committed — create this file locally.** |

---

## Setup

### 1. Install dependencies

```bash
pip install requests pandas yfinance
```

### 2. Create config.py

```python
# config.py  — DO NOT COMMIT
API_KEY    = "your_alpaca_key_id"
API_SECRET = "your_alpaca_secret_key"
TRADE_URL  = "https://paper-api.alpaca.markets"
DATA_URL   = "https://data.alpaca.markets"
```

Alpaca paper trading credentials are free at [alpaca.markets](https://alpaca.markets).
Optional: set `POLYGON_API_KEY` in `earnings_iv_crush.py` for real historical option prices.

### 3. Run the backtest

```bash
python3 earnings_iv_crush.py
```

### 4. Place a live paper trade

Run this the afternoon before earnings (after 3 PM ET, before market close):

```bash
python3 paper_trade.py
```

### 5. Schedule the close

Run this immediately after placing the trade. It will sleep until 9:31 AM ET on the earnings date and then close all legs automatically:

```bash
nohup python3 close_positions.py > close_log.txt 2>&1 &
tail -f close_log.txt   # monitor progress
```

To force a close at any time (skip the date check):

```bash
python3 close_positions.py --force
```

---

## Notes

- This is a paper trading project. Do not use with real money without additional risk controls.
- The stop-loss orders are `time_in_force: day` — they expire at the close. The close script handles legs that were already stopped out.
- When closing spread legs individually, always close short legs (buy-to-close) before long wings (sell-to-close). Closing a wing first leaves the short leg temporarily uncovered and Alpaca will reject it for insufficient margin.

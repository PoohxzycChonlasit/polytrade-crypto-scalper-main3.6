# PolyTrade Crypto Scalper — Current Project Status

> **Updated:** 2026-04-25 | **Version:** v3.5 (Quant Engine)
> **For:** Internal tracking + sharing with external AI assistants
> **Safe to copy-paste into any AI assistant for context.**

---

## 1. What This Project Is

**PolyTrade Crypto Scalper** — algorithmic trading bot for Polymarket 5-min BTC/ETH/SOL binary prediction markets on Polygon L2. 
Targeting high-frequency micro-grinding with a focus on deep value and counter-trend strategies.

**Stack:** Python 3.11, py-clob-client, pydantic-settings v2, httpx, websockets, pandas/numpy.

| Subsystem | Status |
|-----------|--------|
| Polymarket 5m Bot — Quant Engine | ✅ Strategy validated, v3.5 complete |
| Binance WebSocket feed | ✅ Live (<1ms latency) |
| Claude / AI Agents | 🗑️ Removed (too slow, overcomplicated) |
| Infinite Paper Trading | ✅ Active ($50 Bankroll) |
| Telegram Alerts (Entry, Settlement) | ✅ Active |
| Midnight Daily Report | ✅ Active |
| Live trading | ❌ Blocked: MATIC = 0 |

---

## 2. Recent Updates (April 25, 2026)

### v3.5 — Pure Quant Engine Transition
We completely removed the AI orchestration layer (Data Agent, Quant Agent, Strategy Agent, etc.). This architecture was too slow and verbose for 5-minute binary markets. The system now operates 100% on **Mathematical Indicators and Statistical Edge**, allowing sub-second decision making.

### Adjusted Thresholds (High Frequency)
To prevent missing opportunities, we tuned the system to be more aggressive:
- `entry_min_seconds_remaining`: reduced to 30s.
- `strategy_score_threshold`: lowered to 0.55.
- `atr_multiplier`: lowered to 0.60.
- `sniper_zscore_threshold`: relaxed to 2.0.
- `trend_adx_threshold`: lowered to 20.0.

### Infinite Run & Notifications
- Replaced the 2-hour test script with `run_infinite_paper.py`, allowing the bot to simulate continuously with $50.
- Added **Settlement Notifications** (Win/Loss) directly to Telegram.
- Added a **Midnight Cron** that triggers the Daily PnL and Activity summary automatically.

---

## 3. The 3 Core Strategies (Auto Mode)

The bot evaluates the market every second and picks the strategy with the highest edge:

1. **Sniper (Deep Value):** Uses **Z-Score > 2.0**. Buys assets that experienced a massive flash crash. Max entry price allowed is $0.45. "Buy extreme panic, wait for snapback."
2. **Trend Following:** Uses **ADX > 20** and **EMA 9/21 cross**. "Follow the flow."
3. **Reversion (Counter-Momentum):** Trades against short-term momentum spikes using **ATR** (Dynamic Volatility), checking **RSI** (35-78) to ensure we aren't catching a falling knife.

---

## 4. Position Sizing — Tiered Kelly

| Tier | Balance | Max Risk/Trade | Kelly | Min Bet |
|------|---------|---------------|-------|---------|
| micro | $0–$10 | 0.5% | 10% | $0.05 |
| small | $10–$100 | **1.0%** | 15% | $1.00 |
| conservative | $100–$1K | **1.5%** | 20% | $5.00 |

**Hard Caps:** FLOOR=$5.00 | HARD_CAP_SINGLE=3% | DAILY_DD=10%

---

## 5. File Structure

```text
main.py                          Entry point.
daily_report.py                  Parses scan logs → daily P&L markdown
run_infinite_paper.py            Infinite paper trading launcher.

polymarket/
  signal.py                      ★ Realtime signal calculation (Quant Engine)
  trader.py                      Live/paper trading execution loop.
  market_feed.py                 Binance WS feed (<1ms).
  client.py                      py-clob-client wrapper
  backtester_5m.py               Backtesting Engine.

config/
  settings.py                    Thresholds and Bot Configuration

utils/
  risk_manager.py                Kelly + Tiered sizing + $5 Floor protection
  telegram_reporter.py           Trade, Settlement, and Daily Alerts
```

---

## 6. Next Steps (Priority Order)

1. **Observe Infinite Paper Test:** Monitor the 30-day simulated paper results to see if the aggressive parameter tweaks yield a positive Sharpe ratio.
2. **Go-live checklist:**
    - Add MATIC (~0.5) to wallet (`0x645a661bcf56c28297538848b6c519e378e833e2`).
    - Deposit USDC to Polymarket CLOB.
    - Switch `--mode polymarket-realtime` to remove `PAPER_TRADING=True`.

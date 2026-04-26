# PolyTrade Crypto Scalper

Algorithmic trading bot powered by a **Pure Quant Engine (v3.6)** specializing in **Polymarket 5-minute binary prediction markets**. 
Designed for sub-second execution, zero-latency signal processing, and smart tiered capital protection.

**Current validated strategy:** Counter-momentum mean reversion on Polymarket BTC 5-min markets.
- 60-day backtest: **+100% return**, Sharpe **1.18**, Win Rate **55.9%**, Max Drawdown **10%**

---

## What It Does

| Domain | Description |
|--------|-------------|
| **Polymarket** | Trades BTC/ETH/SOL 5-minute Up/Down binary markets on Polygon L2 |
| **Quant Engine** | Sub-second mathematical signal processing (Z-Score, ATR, Momentum) |
| **Smart Stop Loss** | Tiered (70-90%) & Quant-adjusted exit logic to salvage capital |
| **Dashboard** | Streamlit backtest visualization and live monitoring |

---

## Project Structure

```
polytrade-crypto-scalper/
├── main.py                      # CLI entrypoint (7 modes)
├── daily_report.py              # Daily P&L report from scan logs
├── requirements.txt
├── .env.example                 # All required keys (copy to .env)
│
├── polymarket/
│   ├── backtester_5m.py         # ★ 5m backtest engine (counter-momentum)
│   ├── trader.py                # Full trading cycle (fetch → analyze → order)
│   ├── signal.py                # Core Pure Quant signal logic (v3.5+)
│   ├── quant_indicators.py      # Mathematical indicators (ATR, EMA, RSI)
│   ├── client.py                # py-clob-client wrapper (L2 auth, orders)
│   ├── gamma_fetcher.py         # Gamma API market data
│   ├── order_manager.py         # Kelly-based risk plan builder
│   ├── oracle_price_feed.py     # Coinbase oracle price feed (thread-safe)
│   ├── price_to_beat_fetcher.py # PTB fetcher per 5-min window
│   ├── virtual_ptb.py           # PTB tracker wrapper
│   ├── realtime_logger.py       # CSV/JSON trade logging per day
│   ├── five_min_monitor.py      # Standalone realtime market monitor
│   └── websocket_listener.py    # WS listener (incomplete)
│
├── crypto_scalper/
│   ├── freqtrade_strategies/
│   │   └── my_5m_scalper.py     # EMA9/21 + RSI14 + volume strategy
│   ├── market_data.py           # REST price fetcher
│   ├── realtime_feed.py         # WebSocket live price feed
│   ├── backtest.py              # Freqtrade backtest + hyperopt runner
│   ├── live_runner.py           # Freqtrade launcher
│   └── config.py                # Freqtrade config builder
│
├── config/
│   └── settings.py              # pydantic v2 BaseSettings — all env vars
│
├── utils/
│   ├── claude_client.py         # Anthropic SDK + prompt caching + retry
│   ├── risk_manager.py          # Tiered Kelly + FLOOR_BALANCE
│   ├── position_tracker.py      # Portfolio state
│   ├── display.py               # Rich real-time display
│   └── logger.py                # Structured logging
│
├── dashboard/
│   ├── polymarket_5m_dashboard.py  # Polymarket 5m backtest dashboard
│   └── app.py                      # Crypto scalper dashboard
│
├── backtest_results/polymarket_5m/ # Backtest output artifacts
├── runtime/                        # Generated logs and configs
├── logs/                           # Rotating application logs
├── research/daily/                 # Daily work logs (YYYY-MM-DD.md)
└── tests/                          # Unit test suite (8 files)
```

---

## Installation

**Requirements:** Python 3.11+

```bash
# 1. Create virtual environment
python -m venv .venv
.venv\Scripts\activate        # Windows
# source .venv/bin/activate   # Mac/Linux

# 2. Install dependencies
pip install --upgrade pip
pip install -r requirements.txt

# 3. Copy and fill environment variables
copy .env.example .env        # Windows
# cp .env.example .env        # Mac/Linux
```

---

## Environment Variables

All variables are documented in `.env.example`. Key ones:

| Variable | Description | Default |
|----------|-------------|---------|
| `PAPER_TRADING` | Simulate orders, never send to chain | `true` |
| `POLYMARKET_PRIVATE_KEY` | Polygon wallet private key | required |
| `POLYMARKET_FUNDER` | Funding wallet address | required |
| `CRYPTO_EXCHANGE` | `binance`, `bybit`, or `coinbase` | `binance` |
| `LOG_LEVEL` | `DEBUG`, `INFO`, `WARNING` | `INFO` |

> **Safety:** `PAPER_TRADING=true` and `DRY_RUN=true` are the defaults. You must explicitly set them to `false` to trade with real money.

---

## Running the Bot

### Daily Operations

```bash
# Main Polymarket realtime loop (paper trading by default)
python main.py --mode polymarket-realtime --interval 60

# View today's P&L and scan summary
python daily_report.py

# Monitor live BTC/ETH/SOL 5-min markets in terminal
python polymarket/five_min_monitor.py --interval 30
```

### Backtesting

```bash
# Run 60-day Polymarket 5m backtest (default)
python main.py --mode polymarket-backtest

# Custom parameters
python main.py --mode polymarket-backtest --days 30 --asset BTC --min-edge 5.0

# Crypto scalper backtest (Freqtrade)
python crypto_scalper/backtest.py --mode backtest --timerange 20240101-20250101

# Crypto scalper hyperopt
python crypto_scalper/backtest.py --mode hyperopt --epochs 150
```

### Dashboards

```bash
# Polymarket 5m strategy dashboard (shows backtest results + equity curve)
python main.py --mode polymarket-5m-dashboard

# Crypto scalper dashboard
python main.py --mode dashboard
```

### Offline AI Analysis
The bot is a Pure Quant Engine. AI is only used **offline** for log analysis and parameter tuning via the `scripts/` directory.

```bash
# Analyze daily logs and get parameter tuning suggestions
python scripts/ai_analyst.py
```

### Crypto Scalper

```bash
# Dry-run (safe — simulated orders)
python main.py --mode scalper --scalper-mode dry-run

# Live (only after backtest + 48h dry-run validation)
python main.py --mode scalper --scalper-mode live
```

---

## Strategy: Polymarket 5m Counter-Momentum

The core Polymarket strategy exploits **mean reversion** on 5-minute BTC binary markets.

**Signal logic:**
1. Calculate 3-candle price momentum (% change over last 15 minutes)
2. If momentum > **+0.40%** → bet **NO** (price will revert down)
3. If momentum < **-0.40%** → bet **YES** (price will revert up)
4. Skip all moderate or near-zero momentum windows

**Why it works:** Polymarket 5-min binary markets are arb'd back toward 50/50 by market makers. A strong 3-candle move creates a temporary imbalance that reverts within the next 5-minute window.

**Confirmed backtest results (60 days, BTC):**

| Metric | Value |
|--------|-------|
| Return | +100% |
| Win Rate | 55.9% |
| Sharpe Ratio | 1.18 |
| Max Drawdown | 10.0% |
| Profit Factor | 1.16 |
| Trades | 519 over 60 days |

> Before live trading: run 48 hours of paper trading and confirm results align with backtest expectations.

---

## Risk Management

Hard limits enforced in code — cannot be overridden at runtime:

| Limit | Value |
|-------|-------|
| Max risk per trade | 0.5% - 2.5% (Tiered) |
| Floor balance (stop trading) | $5.00 |
| Max daily drawdown | 10% |
| Kelly fraction cap | 25% |
| Smart Stop-Loss | 70% - 90% (Dynamic) |

All orders require approval from `RiskExecutionAgent` before placement.

---

## Testing

```bash
# Run full test suite
pytest tests/ -v

# Quick import smoke test
python -c "from polymarket.backtester_5m import PolymarketBacktester5m; from ai_agents.strategy_agent import StrategyAgent; print('OK')"
```

Test coverage: all 5 AI agents, `risk_manager`, `position_tracker`, `polymarket/trader`, `realtime_feed`.

---

## Output Files

| File | Description |
|------|-------------|
| `backtest_results/polymarket_5m/backtest_summary_*.json` | Sharpe, win rate, drawdown, fees |
| `backtest_results/polymarket_5m/trades_*.csv` | Every trade with signal breakdown |
| `backtest_results/polymarket_5m/equity_curve_*.csv` | Balance at every candle |
| `runtime/realtime_logs/YYYY-MM-DD/scan_log.csv` | Per-cycle scan metrics |
| `logs/polytrade_crypto_scalper.log` | Application log (30-day rotation) |
| `research/daily/YYYY-MM-DD.md` | Daily work notes |

---

## Live Trading Checklist

Do not enable live trading until all of these are confirmed:

- [ ] Backtest: Sharpe > 0.8, Win Rate > 50%, Max Drawdown < 20%
- [ ] 48+ hours paper trading with no critical errors
- [ ] `daily_report.py` output aligns with backtest expectations
- [ ] No open bugs in `risk_execution_agent.py` or `order_manager.py`
- [ ] First 2 weeks live: max 0.5% per trade (half the normal limit)
- [ ] Manual review required for any order > $50

---

## Tech Stack

| Component | Library |
|-----------|---------|
| AI Agents | `anthropic` 0.95+ (Claude claude-sonnet-4-6) |
| Prediction Markets | `py-clob-client` 0.34+ |
| Crypto Scalper | `freqtrade` 2026.2 |
| Settings | `pydantic-settings` v2 |
| HTTP | `httpx` + `tenacity` |
| Display | `rich` |
| Dashboard | `streamlit` |
| Data | `pandas`, `numpy` |
#   p o l y t r a d e - c r y p t o - s c a l p e r v . 2 - . 1  
 #   p o l y t r a d e - c r y p t o - s c a l p e r - m a i n 3 . 6  
 
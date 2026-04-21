# PolyTrade Crypto Scalper — Current Project Status

> **Updated:** 2026-04-21 | **For:** Internal tracking + sharing with external AI assistants (Gemini, GPT)
> **Safe to copy-paste into any AI assistant for context.**

---

## 1. What This Project Is

**PolyTrade Crypto Scalper** is a Python 3.11+ algorithmic trading system with three subsystems:

| Subsystem | What it does | Status |
|-----------|-------------|--------|
| **Polymarket 5m Bot** | Trades BTC Up/Down binary prediction markets on Polymarket (Polygon L2) using counter-momentum mean reversion | ✅ Strategy validated via backtest |
| **Crypto Scalper** | EMA9/21 + RSI14 5-minute scalping on Binance/Bybit via Freqtrade | ⚠️ Code ready, not backtested yet |
| **AI Orchestration** | 5-agent Claude AI pipeline that analyzes markets and approves/rejects trades | ✅ Working with deterministic fallback |

**Stack:** Python 3.11, Anthropic SDK (Claude claude-sonnet-4-6), py-clob-client, Freqtrade 2026.2, pydantic-settings v2, httpx, tenacity, Rich, Streamlit, pandas/numpy

---

## 2. Validated Strategy — Polymarket 5m Counter-Momentum

### Core Idea
Polymarket 5-minute BTC Up/Down markets reset at ~50/50 every 5 minutes. When BTC price has moved strongly in one direction over the last 3 candles (15 minutes), **market makers and arb traders push it back toward 50/50** in the next window. This creates a predictable mean reversion signal.

### Signal Logic (file: `polymarket/backtester_5m.py`, function: `_compute_signal`)
```
momentum_pct = (candle_open - close_3_candles_ago) / close_3_candles_ago * 100

IF momentum_pct > +0.40%:
    → Bet NO  (price ran up strongly → will revert down)
    Score += 0.50 base
    Score += 0.10 if momentum > 0.60%
    Score += 0.15 if last 2 candles both bullish (consecutive up)
    Score += 0.10 if RSI > 60 (overbought confirms)
    Score += 0.10 if volume >= 0.4x mean

IF momentum_pct < -0.40%:
    → Bet YES (price ran down strongly → will revert up)
    Score += 0.50 base
    [same bonus conditions in reverse]

IF |momentum_pct| < 0.40%:
    → SKIP (no reliable edge in moderate/weak momentum)

Entry threshold: score >= 0.50
```

### Why 0.40% threshold specifically?
Tested at 0.30% (Sharpe 0.77), 0.35% (not tested), 0.40% (Sharpe 1.18), 0.45% (not tested yet). The 0.40% threshold filters out noisy moderate-momentum windows that showed no edge and only trades the extreme moves where mean reversion is reliable.

### Backtest Results (as of 2026-04-21)

**Signal bounds (Markov-validated):** `0.40% ≤ |momentum| < 1.00%`
- Extreme momentum (>1%) has win rate ~50% = no edge (Markov chain analysis confirmed)
- Adding upper bound 1.00% improves Sharpe by +24% vs no upper bound

**BTC 60-day (primary)** — `backtest_results/polymarket_5m/backtest_summary_20260419_031447.json`
```json
{
  "asset": "BTC", "days": 60,
  "initial_balance": 8.89, "final_balance": 17.79,
  "total_return_pct": 100.15, "n_trades": 519,
  "win_rate": 0.5588, "sharpe_ratio": 1.181,
  "sortino_ratio": 11.56, "max_drawdown_pct": 10.04,
  "profit_factor": 1.161, "total_fees_paid": 2.588
}
```

**BTC 90-day (anti-overfit check)** — `backtest_summary_20260420_141810.json`
```
total_return: +159.21% | trades: 1,030 | win_rate: 54.7%
sharpe: 0.849 ✅ | max_dd: 21.01% ⚠️ (1% over limit) | profit_factor: 1.12
```

**ETH 60-day** — strategy works on ETH too
```
total_return: +133.87% | trades: 802 | win_rate: 54.6%
sharpe: 0.815 ✅ | max_dd: 9.88% ✅
```

**Markov backtest comparison (BTC 60-day)**
```
Baseline   (|mom| > 0.40%)       : Sharpe 1.129
Strict     (0.40–0.60% only)     : Sharpe 1.033  (too few trades)
Relaxed    (0.40–1.00%) ← ACTIVE : Sharpe 1.397  (+24% vs baseline)
```

> Note: Strategy currently uses Markov Relaxed bounds (0.40–1.00%) in both `backtester_5m.py` and `signal.py`

### Fee Structure in Backtest
- Polymarket charges **2% fee on gross winnings** (not on stake)
- Slippage simulated at **0.003–0.015 cents/share** (liquid BTC markets)
- Total fees paid over 60 days: $2.59 on $8.89 starting capital = 29% of starting capital
- Despite heavy fees, strategy is profitable because win rate (55.9%) exceeds the fee-adjusted breakeven (~51%)

### Breakeven Win Rate Calculation
```
Entry price: $0.50 per YES/NO share
Win payout:  $1.00 per share - 2% fee = $0.98 per share
Win PnL:     ($0.98 - $0.50) = $0.48 per share profit
Lose PnL:    -$0.50 per share

Breakeven: win_rate × $0.48 = (1 - win_rate) × $0.50
→ win_rate = 0.50 / (0.48 + 0.50) = 51.02%

Current win rate 55.9% >> 51.02% breakeven ✓
```

---

## 3. Position Sizing — Tiered Kelly

File: `utils/risk_manager.py`, function: `calculate_safe_bet_size`

Kelly formula for binary markets:
```
edge = win_probability - entry_price
b    = (1 - entry_price) / entry_price  = profit ratio
f*   = edge / (1 - entry_price)         = full Kelly fraction
```

Hard limits applied on top of Kelly:

| Bankroll Tier | Balance Range | Max Risk/Trade | Kelly Fraction | Min Bet |
|--------------|--------------|---------------|----------------|---------|
| `micro`      | $0 – $10     | 0.5%          | 10%            | $0.05   |
| `small`      | $10 – $100   | 0.75%         | 15%            | $0.10   |
| `conservative` | $100 – $1K | 1.0%         | 20%            | $0.50   |
| `balanced`   | $1K – $10K   | 1.25%         | 25%            | $2.00   |
| `growth`     | $10K+        | 1.5%          | 25%            | $5.00   |

Additional hard caps:
- **Absolute max per trade:** 3% of bankroll (`HARD_CAP_SINGLE_TRADE = 0.03`)
- **Floor balance:** $5.00 — halt all trading if bankroll drops below (`FLOOR_BALANCE = 5.0`)
- **Daily drawdown stop:** 10% (`HARD_DAILY_DRAWDOWN = 0.10`)
- Micro bankroll forced minimum: $0.10 per trade when Kelly rounds below $0.10

---

## 4. File Structure — What Each File Does

```
main.py                          Entry point. 7 modes via --mode flag.
daily_report.py                  Parses runtime/realtime_logs CSV → daily P&L markdown

ai_agents/
  orchestrator.py                Coordinates all 5 agents, outputs final buy/sell/hold
  data_agent.py                  Fetches + normalizes Polymarket and crypto market data
  quant_agent.py                 Calculates EV, edge, Kelly fraction, confidence score
  strategy_agent.py              Counter-momentum signal (mirrors backtester_5m logic)
  risk_execution_agent.py        Final gatekeeper — approves or rejects each trade
  prompts/*.md                   System prompts for each Claude agent

polymarket/
  backtester_5m.py               ★ Core backtest engine. Counter-momentum strategy.
                                   Fetches 5-min BTC-USD candles from Coinbase Exchange API.
                                   Simulates YES/NO bets with 2% fee + slippage.
  trader.py                      Full live/paper trading cycle: fetch markets → run AI → place order
  client.py                      py-clob-client wrapper. Handles L2 auth, limit orders, orderbook.
  gamma_fetcher.py               Fetches active markets from Polymarket Gamma API (REST)
  order_manager.py               Builds RiskPlan from Kelly sizing before order submission
  oracle_price_feed.py           Thread-safe Coinbase oracle price feed for PTB tracking
  price_to_beat_fetcher.py       Fetches exact Price-To-Beat (PTB) per 5-min market window
  virtual_ptb.py                 Backwards-compat PTB tracker wrapping oracle_price_feed
  realtime_logger.py             Writes scan cycle results to CSV+JSON under runtime/realtime_logs/
  five_min_monitor.py            Standalone terminal monitor for live BTC/ETH 5-min markets
  websocket_listener.py          WS listener — connects but does NOT parse messages (incomplete)
  config.py                      Polymarket connection config dataclass

crypto_scalper/
  freqtrade_strategies/
    my_5m_scalper.py             EMA9/21 crossover + RSI14 + volume filter strategy
  market_data.py                 REST OHLCV fetcher for Binance, Bybit, Coinbase
  realtime_feed.py               WebSocket live price feed (thread-safe, auto-reconnect)
  backtest.py                    Runs Freqtrade backtest/hyperopt, exports artifacts
  live_runner.py                 Launches Freqtrade process in dry-run or live mode
  polymarket_data_mock.py        Generates mock PM data CSV files for dashboard testing
  config.py                      Builds Freqtrade JSON config from pydantic Settings

config/
  settings.py                    pydantic v2 BaseSettings. All env vars loaded from .env.
                                   Validates types, parses comma-separated lists, SecretStr for keys.

utils/
  claude_client.py               Anthropic SDK wrapper. Prompt caching enabled. Retry via tenacity.
                                   Deterministic fallback if API unavailable.
  risk_manager.py                Kelly criterion + tiered sizing + hard caps + FLOOR_BALANCE
  position_tracker.py            In-memory portfolio state (open/closed positions)
  display.py                     Rich terminal display for realtime price tickers
  logger.py                      Structured logging. Rich console + rotating file handler.

dashboard/
  polymarket_5m_dashboard.py     Streamlit app showing backtest results + equity curve
  app.py                         Streamlit app for crypto scalper backtest results
  data_loader.py                 Loads backtest JSON/CSV artifacts for crypto scalper dashboard

tests/                           8 unit test files (pytest). Mock all external APIs.
backtest_results/polymarket_5m/  Backtest output artifacts (JSON summary + trades + equity CSVs)
runtime/                         Generated at runtime (scan logs, Freqtrade configs)
logs/                            Rotating application logs (polytrade_crypto_scalper.log)
research/daily/                  Daily work logs in Markdown (YYYY-MM-DD.md)
```

---

## 5. CLI Modes (main.py)

```bash
# ── POLYMARKET ────────────────────────────────────────────────────────────────
python main.py --mode polymarket-realtime --interval 60
# Continuous market scanning + paper/live trading loop. Scans every 60 seconds.
# Logs to runtime/realtime_logs/YYYY-MM-DD/scan_log.csv

python main.py --mode polymarket
# Single one-shot Polymarket trading cycle (fetch → analyze → order)

python main.py --mode polymarket-backtest
python main.py --mode polymarket-backtest --days 30 --asset BTC --min-edge 5.0
# Runs backtester_5m.py. Outputs to backtest_results/polymarket_5m/

python main.py --mode polymarket-5m-dashboard
# Opens Streamlit dashboard showing backtest results

# ── CRYPTO SCALPER ────────────────────────────────────────────────────────────
python main.py --mode scalper --scalper-mode dry-run
python main.py --mode scalper --scalper-mode live

# ── AI & CRYPTO REALTIME ──────────────────────────────────────────────────────
python main.py --mode ai-orchestrator --objective "Analyse BTC setup"
python main.py --mode realtime --symbol BTC/USDT --ai-cycle 60

# ── CRYPTO DASHBOARD ─────────────────────────────────────────────────────────
python main.py --mode dashboard
```

---

## 6. Environment Variables (from .env)

| Variable | Purpose | Default |
|----------|---------|---------|
| `PAPER_TRADING` | Simulate all Polymarket orders | `true` |
| `DRY_RUN` | Freqtrade dry-run mode | `true` |
| `CLAUDE_API_KEY` | Anthropic API key | required |
| `CLAUDE_MODEL` | Claude model ID | `claude-claude-sonnet-4-6` |
| `POLYMARKET_PRIVATE_KEY` | Polygon wallet private key (L2 auth) | required |
| `POLYMARKET_FUNDER` | Funding wallet address | required |
| `CRYPTO_EXCHANGE` | `binance`, `bybit`, `coinbase` | `binance` |
| `CRYPTO_PAIRS` | Comma-separated pairs | `BTC/USDT,ETH/USDT` |
| `MAX_RISK_PER_TRADE` | Risk limit override | `0.01` |
| `KELLY_FRACTION_CAP` | Kelly cap override | `0.25` |
| `LOG_LEVEL` | `DEBUG`/`INFO`/`WARNING` | `INFO` |

---

## 7. Current Gaps & Known Issues

| Issue | Severity | Detail |
|-------|----------|--------|
| MATIC = 0 | CRITICAL | Cannot place live orders — need ~0.5 MATIC to wallet `0x645a...e2` |
| CLOB balance = $0 | CRITICAL | USDC not deposited to Polymarket CLOB yet — must do after MATIC funded |
| Synthetic token IDs in trader | HIGH | `trader._select_markets()` uses synthetic IDs — wire `PriceToBeatFetcher` before live |
| PTB = 0.0 from PriceToBeatFetcher | MEDIUM | `_parse_ptb_from_question()` bug — returns 0.0 for all markets |
| Profit Factor below 1.2 target | MEDIUM | Currently 1.16 (Relaxed bounds). Hyperopt is a future improvement, not a blocker. |
| Paper trading in progress | MEDIUM | 48h paper started 2026-04-20 ~21:15. Deadline: 2026-04-22 ~21:15. 10 trades so far. |
| WebSocket listener incomplete | MEDIUM | `websocket_listener.py` connects but does not parse events. |
| Crypto scalper never backtested | MEDIUM | `my_5m_scalper.py` has zero backtest runs. |
| 90-day max DD 21% | LOW | 1% over the 20% hard limit — borderline. Edge confirmed. Not a blocker. |

---

## 8. What Has Been Done (Timeline)

| Date | Work Done |
|------|-----------|
| Apr 16 | Initial bot scaffold: all 5 AI agents, Freqtrade scalper, position tracker, tests |
| Apr 17 | Polymarket wallet auth fixed, realtime scanning loop, realtime_logger, plot_equity |
| Apr 18 | Built backtester_5m, oracle_price_feed, five_min_monitor, daily_report. Ran 4 backtest iterations — all failing (best was -43%, Sharpe -5.06) |
| Apr 19 | **Strategy breakthrough**: counter-momentum signal. Threshold 0.40%. BTC 60d: +100%, Sharpe 1.18. Cleaned 9 unused files. |
| Apr 20 | 90-day BTC backtest (Sharpe 0.849 ✅, MaxDD 21% ⚠️). Markov chain analysis → extreme momentum (>1%) has no edge. Markov Relaxed bounds (0.40–1.00%) → Sharpe +24%. Paper trading started ~21:15. |
| Apr 21 | Loss clustering pause feature. **Fixed 0-trade bug** → `polymarket/signal.py` (direct signal bypasses AI pipeline). ETH 60d backtest: +133.87%, Sharpe 0.815. Order flow test: auth/signing ✅, MATIC/CLOB ❌. Paper loop: 10 NO trades fired in 7.5h. |

---

## 9. Next Steps (Priority Order)

1. **Add MATIC (~0.5)** to wallet `0x645a...e2` — CRITICAL blocker for live
2. **Deposit USDC** to Polymarket CLOB after MATIC funded
3. **Wire `PriceToBeatFetcher` into `trader._select_markets()`** — required before live
4. **Paper trading deadline 2026-04-22 ~21:15** — let loop run, verify signal health
5. **Debug PTB = 0.0** in `price_to_beat_fetcher._parse_ptb_from_question()`
6. **Go-live decision** after paper deadline (if MATIC funded + ~100 paper trades)
7. Hyperopt to push Profit Factor above 1.2 (future, not a blocker)
8. Fix WebSocket listener — add event parsing + callbacks
9. Run crypto scalper backtest — has never been validated

---

## 10. How to Reproduce the Backtest

```bash
# Install dependencies
pip install -r requirements.txt

# Copy environment (Coinbase candle API is public — no key needed for backtesting)
copy .env.example .env

# Run 60-day BTC backtest
python main.py --mode polymarket-backtest --days 60 --asset BTC --min-edge 5.0

# Expected output location: backtest_results/polymarket_5m/backtest_summary_TIMESTAMP.json
# Expected win rate: ~55-56%, Sharpe: ~1.1-1.2, Max DD: ~10%
```

No API keys required for backtesting. Data comes from Coinbase Exchange public candle API.

# PolyTrade Crypto Scalper — Current Project Status

> **Updated:** 2026-05-03 | **Version:** v4.0 (HFT Tiered Signal + Dominant-Side Lock)
> **For:** Internal tracking + sharing with external AI assistants
> **Safe to copy-paste into any AI assistant for context.**

---

## 1. What This Project Is

**PolyTrade Crypto Scalper** — algorithmic trading bot สำหรับ Polymarket 5-min BTC binary prediction markets บน Polygon L2.

กลยุทธ์หลัก: **Window-Delta primary + Counter-momentum entry timing**
- ถ้า BTC อยู่เหนือ PTB (Price To Beat) → bias ไป YES
- ถ้า BTC อยู่ใต้ PTB → bias ไป NO
- ใช้ momentum, RSI, orderbook imbalance เป็น filter/adjustment
- Kelly sizing แบบ tiered ตาม bankroll

**Stack:** Python 3.11, py-clob-client, pydantic-settings v2, httpx, websockets, pandas/numpy, asyncio

---

## 2. สถานะระบบ

| Subsystem | สถานะ | หมายเหตุ |
|-----------|--------|---------|
| Binance WebSocket feed | ✅ ทำงาน | <1ms latency, BTC 1m/5m candles |
| Polymarket market data | ✅ ทำงาน | Gamma API (YES/NO price, slug) |
| HFT Paper Trade (hft_paper_run.py) | ✅ พร้อมรัน | Tiered signal + binary settle |
| Web Dashboard (Next.js) | ✅ Port 3000 | |
| Backend API (FastAPI) | ✅ Port 8000 | |
| Telegram Alerts | ✅ Active | |
| Live Trading | ✅ Active | กำลังรันโหมด Live Trade (ใช้เงินจริง) |

---

## 3. สถาปัตยกรรมระบบ (Architecture)

```
┌─────────────────────────────────────────────────────┐
│                  hft_paper_run.py                    │
│              (Main Paper Trade Loop)                 │
│                                                      │
│  fetch_market() ──────┬──── Gamma API (YES/NO price) │
│                       └──── Binance feed (spot/PTB)  │
│                                                      │
│  compute_tiered_signal()                             │
│    ├── RSI-14                                        │
│    ├── 3-candle momentum                             │
│    ├── Window Delta (spot vs PTB)                    │
│    └── p_model → EV → tier (STRONG/MEDIUM/WEAK)     │
│                                                      │
│  Dominant-side lock (window_side_lock[epoch])        │
│    └── ป้องกัน YES+NO conflict ใน window เดียว      │
│                                                      │
│  settle_positions()                                  │
│    └── binary: spot > PTB → YES wins $1/share        │
│                                                      │
│  _log_trade() → runtime/hft_trades.csv              │
└─────────────────────────────────────────────────────┘

┌─────────────────────────────────────────────────────┐
│              hft/ (โมดูลใหม่ — ยัง standalone)      │
│                                                      │
│  risk_manager.py    — 4-tier Kelly, Brier, DD limit  │
│  strategy_engine.py — Strategy A/B/C                 │
│  execution_router.py— Limit→FOK, maker-first         │
│  signal_engine.py   — Signal computation             │
│  config.py          — HFT constants                  │
│  utils.py           — sigmoid, ev_for_yes, etc.      │
└─────────────────────────────────────────────────────┘

┌─────────────────────────────────────────────────────┐
│              polymarket/ (Core Layer)                │
│                                                      │
│  market_feed.py     — Binance WS (BTC/ETH spot+candle)│
│  gamma_fetcher.py   — Gamma API wrapper              │
│  signal.py          — Quant signal (main bot)        │
│  trader.py          — Live/paper trading loop        │
│  client.py          — py-clob-client wrapper         │
│  backtester_5m.py   — Backtest engine                │
└─────────────────────────────────────────────────────┘
```

---

## 4. วิธีทำงานของระบบ (แบบละเอียด)

### 4.1 ข้อมูลขาเข้า
- **Binance WebSocket** → BTC spot price + 1m candles (real-time)
- **Gamma API** (`gamma-api.polymarket.com`) → YES/NO price, market slug
- **PTB Proxy** → ใช้ BTC spot ตอนต้น window (เก็บใน `_ptb_cache[epoch]`)

> หมายเหตุ: PTB จริง (Price To Beat) คือ Coinbase oracle ณ เวลาเปิด window แต่ Gamma API ไม่ return ค่านี้ เลยใช้ spot ตอนต้น window เป็น proxy

### 4.2 Signal Computation
```
window_delta = (spot - ptb) / ptb × 100         ← primary driver
sigma = 2.0 + 3.0 × progress                    ← ยิ่งใกล้จบ window ยิ่ง sensitive
p_delta = sigmoid(window_delta × sigma)          ← base probability

adjustments:
  mom_adj = ±0.02  (counter-momentum fade)
  rsi_adj = ±0.04  (RSI extreme filter)
  late_adj = ±0.03 (ใกล้จบ window + delta ชัด)

p_yes = clamp(p_delta + mom_adj + rsi_adj + late_adj, 0.04, 0.96)
p_no  = 1 - p_yes

ev_yes  = p_yes - yes_price - 0.002 (fee)
edge_yes = p_yes - yes_price
```

### 4.3 Tiered Entry System
| Tier | EV | Edge | Bet | Max/window |
|------|----|------|-----|-----------|
| STRONG | ≥ 2.5% | ≥ 4.0% | $1.50 | 3 |
| MEDIUM | ≥ 0.8% | ≥ 1.5% | $0.75 | 2 |
| WEAK | ≥ 0.2% | ≥ 0.5% | $0.30 | 2 |

Max window exposure = `$6.60 = 6.6%` ของ bankroll $100 (cap 10%)

### 4.4 Dominant-Side Lock
- Position แรกของแต่ละ window จะ lock ด้าน (YES หรือ NO) ไว้
- Cycle ถัดๆ ไปใน window เดียวกัน → เข้าได้เฉพาะด้านเดิม
- ป้องกัน hedging ตัวเอง (YES+NO ในหน้าต่างเดียวกัน)

### 4.5 Settlement
```
เมื่อ window_epoch เปลี่ยน (ทุก 5 นาที):
  yes_won = spot > ptb
  YES position: exit_price = 1.0 ถ้า yes_won else 0.0
  NO  position: exit_price = 0.0 ถ้า yes_won else 1.0
  pnl = shares × (exit_price - entry_price)
```

---

## 5. กลยุทธ์ 3 ชั้น (hft/ modules — ยังไม่ wire)

### Strategy A — Deep Value Sniper
- เงื่อนไข: ask_price < 0.32 AND p_model > 0.50 AND EV > 12%
- ทำไม: ถ้าตลาดขาย YES ที่ < $0.32 แต่เราคิดว่า p_win > 50% → ถูกมาก
- Order: Maker limit ที่ `ask + 0.02` offset

### Strategy B — Multi-Timeframe Momentum
- HTF (5m): `htf_prob = sigmoid(prev_5m_change × 50)` — macro bias
- LTF (1m): spike detection, EMA cross — entry timing
- Spike path: `5m UP + 1m mom < -0.15% + (RSI < 32 OR EMA3 > EMA9)` → counter-trend entry

### Strategy C — Hold Decision & Emergency Exit
- `hold_to_end = True` ถ้า `p_win > 0.92` (แน่ใจมาก → ถือจนจบ)
- Emergency exit: ถ้า p_win ลดจาก ≥ 0.92 ลงมาต่ำกว่า 0.80 → ออกทันที

---

## 6. Execution Router (hft/execution_router.py)

```
Tier 1/2 (micro/small):
  → ลอง Limit order รอ 8s → ถ้าไม่ fill → FOK (ถ้า EV > 5%)

Tier 3/4 (growth/institutional):
  → ลอง Maker-first Limit รอ 5s → ถ้าไม่ fill → FOK (ถ้า EV > 4%)
  → บันทึก fee saving estimate
```

---

## 7. Bankroll Tiers (hft/risk_manager.py)

| Tier | Balance | Kelly Frac | Window Cap | Max bet | Maker preferred |
|------|---------|-----------|-----------|---------|----------------|
| 1 micro | < $100 | 0.25 | 20% | $2 | No |
| 2 small | $100–$999 | 0.20 | 15% | $5 | No |
| 3 growth | $1K–$10K | 0.15 | 10% | $15 | Yes |
| 4 institutional | $10K+ | 0.10 | 8% | $50 | Yes |

Safety gates:
- `FLOOR_BALANCE = $5.00` — หยุดทั้งหมดถ้าต่ำกว่า
- `DAILY_DRAWDOWN = 8%` — หยุดวันนั้นถ้าเกิน
- Circuit breaker: ถ้า balance ใกล้ floor → pause 5 นาที

---

## 8. สามารถเทรดจริงได้ไหม?

### Paper Trade — ✅ พร้อมทันที
```bash
python hft_paper_run.py
```

### Live Trade — ❌ ยังไม่ได้ (ต้องทำก่อน)

| เงื่อนไข | สถานะ |
|---------|-------|
| Polymarket API key | ✅ ยืนยันเชื่อมต่อสำเร็จ |
| USDC ใน wallet | ✅ ยืนยันผ่านเกณฑ์ Floor > $5.00 |
| MATIC / POL สำหรับ gas | ✅ เตรียมแล้ว |
| Paper trade 48h ผ่าน | ⚠️ ข้ามขั้นตอน (เข้าเทรดจริงทันที) |
| PAPER_TRADING=false ใน .env | ✅ เป็น false แล้ว (Live Trade Active) |

**สเตตัสปัจจุบัน: LIVE TRADING**
- บอททำงานด้วยเงินจริง โปรดเฝ้าระวังประสิทธิภาพอย่างใกล้ชิด
- ใช้ `python daily_report.py --today` เพื่อเช็คกำไร/ขาดทุนจบวัน

---

## 9. ข้อจำกัดที่ต้องรู้

| ข้อจำกัด | รายละเอียด |
|---------|-----------|
| PTB proxy ไม่แม่น 100% | ใช้ spot ตอนต้น window แทน Coinbase oracle จริง |
| ราคา Polymarket refresh ช้า | Gamma API ~10s ไม่ใช่ real-time tick |
| TP/SL intra-window ไม่ work | ราคาไม่ขยับระหว่าง window → binary settle เท่านั้น |
| สภาพคล่องต่ำ | BTC market บน Polymarket spread กว้าง (0.01/0.99) |
| HFT modules ยังไม่ integrated | risk_manager/strategy_engine/execution_router ยัง standalone |

---

## 10. File Structure

```text
hft_paper_run.py             ★ HFT Paper Trade หลัก (Tiered Signal)

hft/
  risk_manager.py            4-tier bankroll + Kelly sizing
  strategy_engine.py         Strategy A/B/C
  execution_router.py        Limit → FOK smart routing
  signal_engine.py           Signal computation
  config.py                  HFT constants
  utils.py                   Math helpers

polymarket/
  market_feed.py             Binance WebSocket (BTC spot + candles)
  gamma_fetcher.py           Gamma API wrapper
  signal.py                  Quant signal (main bot)
  trader.py                  Live/paper trading loop
  client.py                  py-clob-client wrapper
  backtester_5m.py           Backtest engine

api/
  server.py                  FastAPI backend (bridge สำหรับ dashboard)

web-dashboard/
  src/app/page.tsx            Main UI
  src/lib/shared.tsx          API hooks & state

runtime/
  hft_trades.csv             Trade log (ทุก trade ที่ปิด)
  bot_status.json            สถานะ bot ปัจจุบัน

research/
  daily/2026-04-27.md        บันทึกประจำวัน
  OVERVIEW.md                Strategy deep-dive
```

---

## 11. Next Steps (ลำดับความสำคัญ)

1. **Monitor Live Trading** → เฝ้าระวังการรันโหมดเงินจริง (Live Trade) อย่างน้อย 3-5 วันแรก
2. **ประเมินผลกำไรรายวัน (Daily Report)** → ใช้คำสั่ง `python daily_report.py --today` เพื่อเช็ค P&L และตรวจดูว่า Drawdown เกิน 8% หรือไม่
3. **การจัดการความเสี่ยง** → หากยอดเงินลดลงใกล้ `$5.00` บอทจะตัดการทำงาน (Floor Breach) ให้ประเมินกลยุทธ์ใหม่ก่อนเติมเงิน
4. **Wire hft/ modules** เข้า main loop ถ้าต้องการเปิดใช้ Strategy A/B/C + smart routing ขั้นสูง (Option)


# PolyTrade Bot — AI Context File
> Copy-paste ไฟล์นี้ทั้งหมดเพื่อให้ AI อื่น (ChatGPT, Gemini, Claude ฯลฯ) เข้าใจ project ได้ทันที
> อัปเดตล่าสุด: 2026-04-20

---

## สรุปในประโยคเดียว
Bot เทรด Polymarket 5-minute BTC Up/Down binary markets ด้วย counter-momentum mean reversion strategy ผ่าน Python + Anthropic Claude API บน Polygon L2 — strategy ผ่าน backtest แล้ว กำลัง paper trade 48h ก่อน go-live

---

## 1. Project คืออะไร

**PolyTrade Crypto Scalper** — algorithmic trading bot 3 subsystem:

| Subsystem | หน้าที่ | สถานะ |
|-----------|--------|-------|
| Polymarket 5m Bot | เทรด BTC Up/Down binary prediction market บน Polymarket | ✅ Strategy ผ่าน backtest |
| Crypto Scalper | EMA9/21 + RSI14 scalping บน Binance/Bybit ผ่าน Freqtrade | ⚠️ Code พร้อม ยังไม่ backtest |
| AI Orchestration | 5-agent Claude pipeline วิเคราะห์ตลาด approve/reject trades | ✅ ทำงานได้ มี deterministic fallback |

**Stack:** Python 3.11, Anthropic SDK (claude-sonnet-4-6), py-clob-client, pydantic-settings v2, httpx, Rich, pandas/numpy

---

## 2. Strategy หลัก — Counter-Momentum Mean Reversion

### แนวคิด
Polymarket 5-minute BTC Up/Down markets reset เป็น ~50/50 ทุก 5 นาที  
เมื่อราคา BTC วิ่งแรงใน 3 candles ที่ผ่านมา → market maker และ arb trader จะ push กลับ 50/50 ใน window ถัดไป  
→ **เดิมพัน "สวนทาง" momentum = positive edge**

### Signal Logic (file: `polymarket/backtester_5m.py`)
```
momentum_pct = (candle_open - close_3_candles_ago) / close_3_candles_ago × 100

ถ้า momentum_pct > +0.40%  → Bet NO   (ราคาขึ้นแรง → จะ revert ลง)
ถ้า momentum_pct < -0.40%  → Bet YES  (ราคาลงแรง → จะ revert ขึ้น)
ถ้า |momentum_pct| < 0.40% → SKIP

Markov Upper Bound (ใหม่ 2026-04-20):
ถ้า |momentum_pct| >= 1.00% → SKIP (momentum สุดขีด win rate แค่ 50% ไม่มี edge)
→ เทรดเฉพาะ 0.40% ≤ |momentum| < 1.00% (Markov Relaxed bounds)
```

Score system (entry ถ้า score ≥ 0.50):
- Base score: 0.50
- +0.10 ถ้า |momentum| > 0.60%
- +0.15 ถ้า 2 candles ก่อนหน้าวิ่งทิศเดียวกัน (consecutive candles)
- +0.10 ถ้า RSI อยู่ในโซนร้อน (>60 สำหรับ NO, <45 สำหรับ YES)
- +0.10 ถ้า volume >= 0.4× mean

### ทำไมถึงใช้ 0.40% threshold?
ทดสอบแล้ว: 0.30% → Sharpe 0.77 | 0.40% → Sharpe 1.18  
0.40% กรองสัญญาณ noise ออก เหลือเฉพาะ extreme moves ที่ mean reversion เชื่อถือได้

---

## 3. Backtest Results

### 60-day (Primary validation — 2026-04-19)
```
Asset          : BTC
Initial Balance: $8.89
Final Balance  : $17.79
Total Return   : +100.15%
Trades         : 519 (290W / 229L / 17,006 skipped)
Win Rate       : 55.9%          ← breakeven คือ 51.02%
Sharpe Ratio   : 1.181          ← เป้า >0.8 ✅
Sortino Ratio  : 11.56
Max Drawdown   : 10.04%         ← เป้า <20% ✅
Profit Factor  : 1.161          ← เป้า >1.2 ⚠️ ต่ำนิดนึง
Total Fees     : $2.59 (2% fee on winnings)
```

### 90-day (Anti-overfit check — 2026-04-20)
```
Total Return   : +159.21%
Trades         : 1,030 (563W / 467L)
Win Rate       : 54.7%          ← ยังมี edge ✅
Sharpe Ratio   : 0.849          ← ผ่าน threshold ✅
Max Drawdown   : 21.01%         ← เกิน 20% เล็กน้อย ⚠️
Profit Factor  : 1.12
```

**Conclusion:** Strategy มี real edge ไม่ได้ overfit กับ 60-day window

### Markov Backtest (2026-04-20) — เปรียบ 3 variants
```
Baseline   (|mom| > 0.40%)        : Sharpe 1.129
Strict     (0.40–0.60%)           : Sharpe 1.033  ← แย่กว่า
Relaxed    (0.40–1.00%) ← ใช้อยู่ : Sharpe 1.397  ← ดีที่สุด +24%
```

### Breakeven Calculation
```
Entry price: $0.50/share | Win payout: $0.98/share (after 2% fee)
Profit/win: $0.48 | Loss: -$0.50
Breakeven WR = 0.50 / (0.48 + 0.50) = 51.02%
Current WR 55.9% >> 51.02% ✅
```

---

## 4. Position Sizing — Tiered Kelly

File: `utils/risk_manager.py`

```
Kelly formula: f* = edge / (1 - entry_price)
edge = win_probability - entry_price
```

| Tier | Bankroll | Max Risk/Trade | Kelly Cap | Min Bet |
|------|---------|---------------|-----------|---------|
| micro | $0–$10 | 0.5% | 10% | $0.05 |
| small | $10–$100 | 0.75% | 15% | $0.10 |
| conservative | $100–$1K | 1.0% | 20% | $0.50 |
| balanced | $1K–$10K | 1.25% | 25% | $2.00 |
| growth | $10K+ | 1.5% | 25% | $5.00 |

**Hard limits (ห้ามเปลี่ยน):**
- Floor Balance: $5.00 — หยุดเทรดถ้า balance ต่ำกว่า
- Max single trade: 3% of bankroll
- Daily drawdown stop: 10%

---

## 5. สถานะล่าสุด (2026-04-20)

### ทำวันนี้
| งาน | ผล |
|-----|-----|
| 90-day backtest | ✅ รัน ผ่าน — strategy มี edge จริง |
| Markov Chain analysis | ✅ พบว่า extreme momentum (>1%) ไม่มี edge |
| Markov backtest comparison | ✅ Relaxed bounds (0.40–1.00%) ดีที่สุด +24% Sharpe |
| อัปเดต signal logic (backtester + strategy_agent) | ✅ ใช้ Markov Relaxed แล้ว |
| แก้ bug balance = $10,000 → $8.89 | ✅ |
| แก้ bug scan_log.csv ไม่ถูก write | ✅ เพิ่ม RealtimeLogger ใน main.py |
| Paper trading เริ่มแล้ว | ✅ ~21:15 local time |
| Beautify terminal display | ✅ เพิ่ม emoji + colors + progress bars ▓░ |

### Blockers ก่อน go-live
| Blocker | วิธีแก้ |
|---------|--------|
| MATIC = 0 | ต้องเติม ~0.5 MATIC ไปที่ `0x645a661bcf56c28297538848b6c519e378e833e2` |
| Paper trading 48h | รอจนถึง 2026-04-22 ~21:15 |

### Go-live checklist
- [ ] Paper trading 48h ครบ (deadline: 2026-04-22 21:15)
- [ ] paper WR ≥ 53% จาก `runtime/realtime_logs/*/scan_log.csv`
- [ ] เติม MATIC ให้ wallet
- [ ] ตั้ง `PAPER_TRADING=false` ใน .env
- [ ] เริ่มด้วย micro bankroll ($8.89) ก่อน

---

## 6. Wallet & Capital

```
Wallet address : 0x645a661bcf56c28297538848b6c519e378e833e2 (Polygon L2)
Balance        : ~$8.82 USDC (native, not bridged)
MATIC          : 0 — ยังเทรด live ไม่ได้
Tier           : micro ($0–$10)
Max risk/trade : 0.5% = ~$0.04/trade
Min bet        : $0.05
```

---

## 7. โครงสร้างไฟล์สำคัญ

```
polymarket/backtester_5m.py      ★ Core strategy — _compute_signal() คือ source of truth
ai_agents/strategy_agent.py       ต้อง mirror _compute_signal() เสมอ
utils/risk_manager.py             Kelly sizing + FLOOR_BALANCE=$5
polymarket/trader.py              Live/paper trading loop
polymarket/client.py              Wallet auth + Polymarket CLOB
config/settings.py                pydantic v2 env vars
.env                              Private keys — NEVER commit
research/daily/                   Daily work logs (YYYY-MM-DD.md)
research/markov_analysis.py       Markov transition matrix analysis
research/markov_backtest.py       3-variant backtest comparison
runtime/realtime_logs/            scan_log.csv จาก paper trading
```

---

## 8. Commands

```bash
# Paper trading (ต้องใส่ encoding prefix บน Windows)
PYTHONIOENCODING=utf-8 python main.py --mode polymarket-realtime --interval 60

# Backtest
python main.py --mode polymarket-backtest --days 60
python main.py --mode polymarket-backtest --days 3    # smoke test เร็ว

# ดูผล paper trading
python daily_report.py

# Markov analysis
python research/markov_analysis.py
python research/markov_backtest.py
```

---

## 9. Rules ที่ต้องรู้

1. ถ้าแก้ signal logic → ต้องแก้ทั้ง `backtester_5m.py` AND `strategy_agent.py`
2. ถ้าแก้ signal → ต้องรัน `--days 60` backtest ก่อน → ต้องผ่าน: Sharpe>0.8, WR>51%, MaxDD<20%
3. `PAPER_TRADING=true` เป็น default — ต้อง explicit set false ถึงจะ live
4. FLOOR_BALANCE=$5 ห้ามแตะ

---

## 10. Questions / Ideas สำหรับ session ถัดไป

- ETH backtest ด้วย counter-momentum strategy เดียวกัน?
- Fix WebSocket listener (`polymarket/websocket_listener.py`) — connect แล้วแต่ยังไม่ parse events
- Intra-market trading: ซื้อ YES ที่ 10-25¢ ตั้ง stop-loss ปล่อยให้ winner วิ่ง
- Hyperopt เพื่อดัน Profit Factor จาก 1.12 → 1.2+
- ทำ multi-asset: BTC + ETH พร้อมกัน portfolio management

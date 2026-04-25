# Prompt สำหรับปรับปรุง PolyTrade Bot (Project เก่า)

> Copy ข้อความด้านล่างทั้งหมดแล้วส่งให้ AI (Claude/ChatGPT/Gemini) พร้อมกับ codebase ของ project เก่า

---

## PROMPT เริ่มที่นี่:

```
ช่วยปรับปรุง PolyTrade Bot ให้ทำกำไรได้จริงบน Polymarket 5-minute BTC/ETH/SOL Up/Down binary markets โดยแก้ปัญหาหลักที่พบจากการ audit ดังนี้:

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
สถานะปัจจุบันของ Bot
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

- Strategy: Counter-Momentum Mean Reversion (bet สวนทาง momentum 3 candles)
- Data: Coinbase REST candles (delay 5-15 วินาที)
- Backtest WR: 55.9% (BTC 60 วัน), Sharpe 1.18
- Live WR: ต่ำมาก (~36%) — ไม่เหมือน backtest
- AI Pipeline: Claude 5-agent system → พิสูจน์แล้วว่าไม่ทำงาน (0 trades / 574 scans)
- Balance: ~$8.82 USDC, MATIC = 0

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
ปัญหาหลักที่ต้องแก้ (เรียงตาม priority)
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

### 1. 🔴 CRITICAL: เปลี่ยนจาก Coinbase REST → Binance WebSocket

ปัญหา: Coinbase REST API มี delay 5-15 วินาที ใน market ที่หมดใน 5 นาที (300 วินาที) นี่คือ 2-5% ของ window ทั้งหมด
- ราคาที่ bot เห็น ≠ ราคาจริงตอนสั่ง order
- ทำให้ momentum calculation ใช้ข้อมูลเก่า → signal ผิดทิศ

แก้:
- ใช้ Binance WebSocket (wss://stream.binance.com) สำหรับ BTC/ETH/SOL
- ใช้ miniTicker หรือ aggTrade stream → ได้ราคา <1ms latency
- เก็บ tick history 60 วินาทีใน deque สำหรับ momentum/volatility calculation
- Binance WS ไม่ต้อง API key สำหรับ public market data

### 2. 🔴 CRITICAL: เพิ่ม ML Model (XGBoost) แทน rule-based signal

ปัญหา: Counter-momentum rule ง่ายเกินไป — ใช้แค่ momentum threshold 0.40-1.00%
- ไม่มี orderbook analysis, ไม่มี volume flow, ไม่มี volatility regime
- Backtest 55.9% แต่ live ต่ำกว่าเยอะเพราะ regime เปลี่ยนตลอด

แก้:
- Train XGBoost binary classifier (predict P(YES win) | features)
- Features ที่ควรมี (11 ตัว):
  1. momentum_pct (EMA momentum)
  2. orderbook_imbalance [-1, +1] (bid vs ask volume จาก Polymarket CLOB)
  3. log(volatility) (60s rolling std)
  4. log(price / strike) (ระยะห่างจาก strike)
  5. time_to_expiry / 300 (normalized)
  6. yes_ask (market implied probability)
  7. no_ask
  8. bid_ask_spread (market tightness)
  9. mid_price ((bid+ask)/2)
  10. CVD_60s_normalized (Cumulative Volume Delta, net buy/sell flow)
  11. VPIN_score (Volume-Synchronized Probability of Informed Trading)
  
- Train/test split: chronological 80/20 (ห้าม shuffle — time series data)
- Quality gate: accuracy > 52%, CV gap < 15%, pred_range > 0.10
- Retrain ทุก 10 trades สำเร็จ (rolling window)
- ต้อง train แยกต่อ asset (BTC model ≠ ETH model ≠ SOL model)
- ข้อมูล training: เก็บ market snapshots ลง SQLite ทุก cycle → label ด้วย outcome

### 3. 🔴 CRITICAL: ลบ Claude AI Pipeline ออก

ปัญหา: 
- 5-agent pipeline เพิ่ม latency 2-5 วินาทีต่อ cycle
- Claude API มี rate limit + downtime → deterministic fallback → confidence=0 → skip ทุก trade
- เสีย API cost โดยไม่ได้ alpha

แก้:
- ลบ DataAgent, QuantAgent, StrategyAgent, RiskExecutionAgent, Orchestrator
- ใช้ ML model (XGBoost) เป็น primary signal source
- ใช้ Microstructure formula เป็น fallback ถ้า ML ไม่พร้อม:
  WinProb = 0.50 + (0.45×imbalance + 0.30×momentum + 0.25×price_anchor) × 0.35

### 4. 🟡 HIGH: เพิ่ม Oracle Price Feed (Pyth Network)

ปัญหา: Polymarket 5-min markets settle ด้วย Pyth/UMA oracle ไม่ใช่ราคา Binance
- Oracle update ช้ากว่า Binance 300ms - 15 วินาที
- ถ้า bot เห็นว่า Binance ขึ้นแรง แต่ oracle ยังไม่ update → window ในการ bet ก่อนตลาด

แก้:
- เพิ่ม Pyth WebSocket feed (wss://hermes.pyth.network/ws)
- คำนวณ oracle_lag = (binance_price - oracle_price) / oracle_price
- ถ้า oracle_lag > 0.1% → เป็น confirmation signal เพิ่มเติม (front-running window)
- Feed IDs: BTC, ETH, SOL (ดูจาก Pyth price feed registry)

### 5. 🟡 HIGH: เพิ่ม Orderbook Analysis จาก Polymarket CLOB

ปัญหา: Bot ปัจจุบันไม่ดู orderbook เลย — ซื้อที่ ask price โดยไม่รู้ว่า spread กว้างแค่ไหน

แก้:
- ดึง orderbook จาก Polymarket CLOB API ทุก cycle
- คำนวณ: imbalance = (bid_vol - ask_vol) / (bid_vol + ask_vol)
- คำนวณ: spread = yes_ask + no_ask - 1.00 (ถ้า > 10¢ = กว้างเกินไป → skip)
- ใช้ imbalance เป็น directional signal + ML feature

### 6. 🟡 MED: ปรับ Position Sizing ให้ dynamic

ปัญหา: Tiered Kelly caps คงที่ (10-25%) → ไม่ปรับตาม market regime

แก้:
- Kelly fraction = f* × regime_mult × theta_mult × drawdown_mult
- Regime detector: TRENDING (1.2×), RANGING (0.80×), CHOPPY (0.85×), VOLATILE (0.70×)
- Theta decay: ยิ่งใกล้หมดเวลา ยิ่งลด Kelly (ท้าย 45 วินาที = lockout)
- Drawdown decay: DD > 25% จาก peak → ลด bet ลง progressive
- AutoScale tiers ตาม balance:
  < $25: max bet $3 | $25-100: max bet $20 | $100-500: max bet $50 | >$500: max bet $200


### 7. 🟢 LOW: เพิ่ม Safety Systems

- Portfolio VaR: จำกัด total exposure
- Circuit Breaker: แพ้ 7 ครั้งติด → หยุดอัตโนมัติ
- HWM Drawdown: DD > 40% จาก peak → halt bot
- Balance sync: ดึงยอดจริงจาก CLOB ทุก cycle

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
สิ่งที่ห้ามทำ
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

1. ห้ามใช้ Claude/GPT API เป็น primary signal — ช้าเกินไปและไม่ reliable
2. ห้ามใช้ Coinbase REST เป็น primary data — ช้า 5-15 วินาที
3. ห้าม shuffle data ตอน train ML — ต้อง chronological split เท่านั้น
4. ห้าม train model เดียวใช้ทุก asset — BTC/ETH/SOL ต้อง train แยก
5. ห้ามเข้า trade ถ้า WinProb < 52% — model บอกว่าจะแพ้
6. ห้าม hardcode Kelly fraction — ต้องปรับตาม regime

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
ลำดับการทำงาน
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

Phase 1 (ทำก่อน): 
- เปลี่ยน data source เป็น Binance WS
- เพิ่ม Polymarket orderbook analysis
- ลบ Claude pipeline

Phase 2:
- เก็บ market snapshots ลง SQLite
- Train XGBoost model per asset
- เพิ่ม Pyth oracle feed

Phase 3:
- เพิ่ม exit strategy (5 rules)
- เพิ่ม dynamic Kelly sizing
- เพิ่ม safety systems

Phase 4:
- Paper test 30+ trades → validate WR > 50%
- Go live ด้วยเงินน้อย ($10-20)
- Monitor + retrain model ทุก 10 trades

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
ผลที่คาดหวัง
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

| Metric | ก่อนปรับ | หลังปรับ |
|--------|---------|---------|
| Data latency | 5-15s (REST) | <1ms (WS) |
| Signal source | Rule-based 1 ตัว | ML 11 features |
| Direction accuracy | 55.9% | 85%+ (BTC proven) |
| Exit strategy | รอ settlement 100% | 5 dynamic exit rules |
| Position sizing | Fixed tiers | Dynamic Kelly × regime |
| API dependency | Claude (unreliable) | None (local ML) |
```

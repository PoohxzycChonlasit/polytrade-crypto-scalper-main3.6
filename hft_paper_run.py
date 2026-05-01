"""
hft_paper_run.py
================
HFT paper trade — Tiered Signal System

Signal tiers (เพิ่มโอกาสเข้าเทรดด้วย 3 ระดับ):
  STRONG : EV > 2.5%  Edge > 4%              → bet $1.50
  MEDIUM : EV > 0.8%  Edge > 1.5%            → bet $0.75
  WEAK   : EV > 0.2%  Edge > 0.5% (no mom)  → bet $0.30

Kelly math:
  Weak edge 0.5%  → kelly ≈ 0.01 → bet = bankroll × 0.08 × 0.01 = $0.08 → floor $0.30
  Med  edge 2%    → kelly ≈ 0.04 → bet = bankroll × 0.15 × 0.04 = $0.60 → floor $0.75
  Str  edge 5%    → kelly ≈ 0.10 → bet = bankroll × 0.25 × 0.10 = $2.50 → cap  $1.50

Max window exposure: 3×$1.50 + 2×$0.75 + 2×$0.30 = $6.60 = 6.6% → safe

Settlement: binary จริง (spot > PTB → YES wins → $1/share)
"""
from __future__ import annotations
import argparse, asyncio, csv, io, logging, sys, time, uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

if sys.stdout.encoding and sys.stdout.encoding.lower() not in ("utf-8","utf_8"):
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
    sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding="utf-8", errors="replace")

logging.basicConfig(level=logging.WARNING, format="%(asctime)s | %(message)s")
for n in ("httpx","httpcore","websockets","hpack","polymarket.market_feed",
          "polymarket.gamma_fetcher","polymarket.quant_indicators"):
    logging.getLogger(n).setLevel(logging.ERROR)

# ── Config ──────────────────────────────────────────────────────────────────────
BALANCE        = 100.0
LOOP_SEC       = 10
TP_PCT         = 0.06    # Take Profit 6%
SL_PCT         = 0.40    # Stop Loss 40%
FLOOR_USD      = 5.0     # หยุดทุกอย่างถ้า bankroll ต่ำกว่านี้

# Tiered signal thresholds
STRONG_EV      = 0.025;  STRONG_EDGE = 0.040;  STRONG_BET  = 1.50;  STRONG_MAX = 3
MEDIUM_EV      = 0.008;  MEDIUM_EDGE = 0.015;  MEDIUM_BET  = 0.75;  MEDIUM_MAX = 2
WEAK_EV        = 0.002;  WEAK_EDGE   = 0.005;  WEAK_BET    = 0.30;  WEAK_MAX   = 2

MAX_WINDOW_EXP = 0.10    # สูงสุด 10% ของ bankroll ต่อ window
ENTRY_MIN_SECS = 20      # เข้าได้จนถึง 20s ก่อนจบ window
ENTRY_MAX_SECS = 280     # เริ่มเข้าได้หลัง 20s แรก

TRADES_CSV     = Path("runtime/hft_trades.csv")
# ───────────────────────────────────────────────────────────────────────────────

_CSV_HEADER = [
    "trade_id","timestamp","asset","window_epoch","side",
    "entry_price","shares","cost_usd","bet_tier",
    "p_model","edge","ev","momentum_pct","window_delta_pct","rsi",
    "secs_at_entry","exit_price","pnl_usd","outcome","bankroll_after",
]

def _ensure_trade_log_schema() -> None:
    TRADES_CSV.parent.mkdir(parents=True, exist_ok=True)
    if not TRADES_CSV.exists() or TRADES_CSV.stat().st_size == 0:
        with TRADES_CSV.open("w", newline="", encoding="utf-8") as f:
            csv.writer(f).writerow(_CSV_HEADER)
        return
    with TRADES_CSV.open("r", newline="", encoding="utf-8") as f:
        reader = csv.reader(f)
        existing_header = next(reader, [])
    if existing_header != _CSV_HEADER:
        backup = TRADES_CSV.with_name(
            f"{TRADES_CSV.stem}.legacy_{datetime.now().strftime('%Y%m%d_%H%M%S')}{TRADES_CSV.suffix}"
        )
        TRADES_CSV.replace(backup)
        print(f"  [LOG] Existing trade CSV schema changed; archived old log to {backup}", flush=True)
        with TRADES_CSV.open("w", newline="", encoding="utf-8") as f:
            csv.writer(f).writerow(_CSV_HEADER)


def _log_trade(row: dict) -> None:
    _ensure_trade_log_schema()
    with TRADES_CSV.open("a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=_CSV_HEADER, extrasaction="ignore")
        w.writerow(row)


@dataclass
class Position:
    side: str
    entry_price: float
    shares: float
    cost: float
    p_model: float
    bet_tier: str       # "STRONG" | "MEDIUM" | "WEAK"
    entry_time: float
    window_epoch: int
    trade_id: str
    edge: float = 0.0
    ev: float = 0.0
    momentum_pct: float = 0.0
    window_delta_pct: float = 0.0
    rsi: float = 50.0
    secs_at_entry: int = 0

    def unrealized(self, cur: float) -> float:
        return (cur - self.entry_price) / max(self.entry_price, 1e-8)

    def pnl(self, exit_price: float) -> float:
        return round(self.shares * (exit_price - self.entry_price), 4)


def sep(c="=", n=68): print(c * n, flush=True)

def current_epoch():
    now = int(time.time())
    return now - (now % 300)

def secs_left(epoch=None):
    ep = epoch or current_epoch()
    return max(0, ep + 300 - int(time.time()))


# ── Market cache ───────────────────────────────────────────────────────────────
_ptb_cache: dict = {}

async def fetch_market():
    from polymarket.gamma_fetcher import GammaFetcher
    from polymarket.market_feed import get_feed

    spot  = get_feed().get_live_price("BTC")
    epoch = current_epoch()

    if epoch not in _ptb_cache:
        _ptb_cache.clear()
        _ptb_cache[epoch] = spot

    f = GammaFetcher()
    m = f.get_exact_5min_ptb("BTC") or f.get_current_5min_market("BTC")

    if m:
        yes_price = float(m.yes_price)
        no_price  = float(getattr(m, "no_price", 1.0 - yes_price))
        ptb       = float(getattr(m, "price_to_beat", 0.0)) or _ptb_cache.get(epoch, spot)
        slug      = m.slug
    else:
        yes_price = 0.5; no_price = 0.5
        ptb       = _ptb_cache.get(epoch, spot)
        slug      = "unknown"

    return yes_price, no_price, ptb, spot, slug


# ── Tiered Signal Engine ───────────────────────────────────────────────────────

def compute_tiered_signal(asset, yes_price, no_price, spot, ptb, epoch):
    """
    คำนวณ signal 3 ระดับ — ไม่มี flat filter สำหรับ WEAK tier
    ทุก cycle หา best side (YES/NO) แล้ว classify ตาม EV/Edge

    Returns: list of (tier, side, entry_price, p_model, ev, edge, mom, delta, rsi)
             เรียงจากแรงที่สุดก่อน
    """
    import math
    import numpy as np
    from polymarket.market_feed import get_feed

    feed = get_feed()
    df1m = feed.get_candles_df(asset, "1m")
    df5m = feed.get_candles_df(asset, "5m")

    if df1m.empty or len(df1m) < 5:
        return []

    # RSI-14
    delta  = df1m["close"].diff().iloc[-15:]
    g = delta.clip(lower=0).ewm(alpha=1/14, adjust=False).mean().iloc[-1]
    l = (-delta.clip(upper=0)).ewm(alpha=1/14, adjust=False).mean().iloc[-1]
    rsi = 100 - 100 / (1 + g / max(l, 1e-8))

    # 3-candle momentum
    mom = 0.0
    if len(df1m) >= 4:
        mom = (float(df1m["open"].iloc[-1]) - float(df1m["close"].iloc[-4])) \
              / max(float(df1m["close"].iloc[-4]), 1.0) * 100.0

    # Window delta
    if ptb > 0:
        win_delta = (spot - ptb) / ptb * 100.0
    elif len(df5m) >= 2:
        pc = float(df5m["close"].iloc[-2])
        cc = float(df5m["close"].iloc[-1])
        win_delta = (cc - pc) / max(pc, 1.0) * 100.0
    else:
        win_delta = 0.0

    # p_model
    progress = 1.0 - secs_left(epoch) / 300.0
    sigma    = 2.0 + 3.0 * progress      # ยิ่งใกล้จบ ยิ่ง sensitive
    p_delta  = 1.0 / (1.0 + math.exp(-win_delta * sigma / 100.0 * 80))

    # Adjustments
    mom_adj = 0.0
    if abs(mom) > 0.3 and secs_left(epoch) > 90:
        if math.copysign(1, win_delta) == math.copysign(1, mom):
            mom_adj = -0.02
        else:
            mom_adj = +0.015

    rsi_adj  = -0.04 if rsi > 72 else (0.04 if rsi < 28 else 0.0)
    late_adj = 0.0
    if secs_left(epoch) < 60 and abs(win_delta) > 0.05:
        # ใกล้จบ window + delta ชัด → เพิ่ม confidence
        late_adj = 0.03 * (1 if win_delta > 0 else -1)

    p_yes = min(0.96, max(0.04, p_delta + mom_adj + rsi_adj + late_adj))
    p_no  = 1.0 - p_yes

    fee = 0.002
    ev_yes   = p_yes - yes_price - fee
    ev_no    = p_no  - no_price  - fee
    edge_yes = p_yes - yes_price
    edge_no  = p_no  - no_price

    signals = []

    # ประเมิน YES
    for side, ep, pm, ev, edge in [
        ("YES", yes_price, p_yes, ev_yes, edge_yes),
        ("NO",  no_price,  p_no,  ev_no,  edge_no),
    ]:
        if ev <= 0 or edge <= 0:
            continue
        if ev >= STRONG_EV and edge >= STRONG_EDGE:
            tier = "STRONG"
        elif ev >= MEDIUM_EV and edge >= MEDIUM_EDGE:
            tier = "MEDIUM"
        elif ev >= WEAK_EV and edge >= WEAK_EDGE:
            tier = "WEAK"
        else:
            continue
        signals.append((tier, side, ep, pm, ev, edge, mom, win_delta, rsi))

    # เรียง: STRONG → MEDIUM → WEAK แล้ว EV สูงก่อน
    order = {"STRONG": 0, "MEDIUM": 1, "WEAK": 2}
    signals.sort(key=lambda x: (order[x[0]], -x[4]))
    return signals


# ── Close trade logger ─────────────────────────────────────────────────────────

def _close_trade(pos: Position, exit_price: float, bankroll: float) -> float:
    pnl = pos.pnl(exit_price)
    _log_trade({
        "trade_id":         pos.trade_id,
        "timestamp":        datetime.now().isoformat(timespec="seconds"),
        "asset":            "BTC",
        "window_epoch":     pos.window_epoch,
        "side":             pos.side,
        "entry_price":      pos.entry_price,
        "shares":           round(pos.shares, 6),
        "cost_usd":         pos.cost,
        "bet_tier":         pos.bet_tier,
        "p_model":          round(pos.p_model, 4),
        "edge":             round(pos.edge, 4),
        "ev":               round(pos.ev, 4),
        "momentum_pct":     round(pos.momentum_pct, 4),
        "window_delta_pct": round(pos.window_delta_pct, 4),
        "rsi":              round(pos.rsi, 2),
        "secs_at_entry":    pos.secs_at_entry,
        "exit_price":       exit_price,
        "pnl_usd":          pnl,
        "outcome":          "win" if pnl > 0 else "loss",
        "bankroll_after":   round(bankroll + pos.cost + pnl, 4),
    })
    return pnl


# ── Window settlement ──────────────────────────────────────────────────────────

def settle_positions(positions, spot, ptb, bankroll, closed):
    yes_won = spot > ptb
    result  = "YES wins" if yes_won else "NO wins"
    print(f"\n  [WINDOW END] {result} | spot={spot:,.2f} {'>' if yes_won else '<='} ptb={ptb:,.2f}", flush=True)
    for pos in positions:
        exit_price = (1.0 if yes_won else 0.0) if pos.side == "YES" else (0.0 if yes_won else 1.0)
        p = _close_trade(pos, exit_price, bankroll)
        bankroll += pos.cost + p
        closed.append({"side": pos.side, "pnl": p, "tier": pos.bet_tier})
        tag = "WIN " if p > 0 else "LOSS"
        print(f"  [SETTLE] {tag} | {pos.bet_tier:6s} {pos.side} | "
              f"entry={pos.entry_price:.4f} exit={exit_price:.1f} | pnl={p:+.4f}", flush=True)
    return closed, bankroll


# ── Main ───────────────────────────────────────────────────────────────────────

def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run the HFT Polymarket paper trading loop.")
    parser.add_argument("--duration-hours", type=float, default=0.0, help="Stop after N hours; 0 means run forever.")
    parser.add_argument("--duration-minutes", type=float, default=0.0, help="Additional stop duration in minutes.")
    parser.add_argument("--balance", type=float, default=BALANCE, help=f"Starting paper bankroll, default ${BALANCE:.2f}.")
    parser.add_argument("--loop-sec", type=float, default=LOOP_SEC, help=f"Loop interval seconds, default {LOOP_SEC}.")
    parser.add_argument("--no-summary", action="store_true", help="Skip writing a summary when the run exits.")
    return parser.parse_args()


def _duration_seconds(hours: float, minutes: float) -> float | None:
    seconds = max(0.0, hours) * 3600.0 + max(0.0, minutes) * 60.0
    return seconds if seconds > 0 else None


def _write_summary() -> None:
    try:
        from scripts.hft_paper_summary import write_summary
        summary = write_summary(TRADES_CSV)
        print(f"\n  [SUMMARY] {summary['trades']} trades | WR={summary['win_rate_pct']:.1f}% "
              f"PnL=${summary['total_pnl_usd']:+.4f} | report={summary['markdown_path']}", flush=True)
    except Exception as exc:
        print(f"\n  [SUMMARY] Failed to write summary: {exc}", flush=True)


async def main(duration_seconds: float | None = None, balance: float = BALANCE, loop_sec: float = LOOP_SEC, write_final_summary: bool = True):
    print("=" * 68, flush=True)
    deadline = time.time() + duration_seconds if duration_seconds else None
    _ensure_trade_log_schema()

    print(f"  HFT PAPER TRADE — Tiered Signal | Balance=${balance:.2f}", flush=True)
    print(f"  STRONG(EV>{STRONG_EV*100:.1f}%,bet=${STRONG_BET}) "
          f"MEDIUM(EV>{MEDIUM_EV*100:.1f}%,bet=${MEDIUM_BET}) "
          f"WEAK(EV>{WEAK_EV*100:.1f}%,bet=${WEAK_BET})", flush=True)
    print(f"  Max window exp={MAX_WINDOW_EXP*100:.0f}%  "
          f"TP={TP_PCT*100:.0f}%  SL={SL_PCT*100:.0f}%  Loop={loop_sec:g}s", flush=True)
    if duration_seconds:
        print(f"  Run duration={duration_seconds/3600:.2f}h | will finish after open window settles", flush=True)
    print("=" * 68, flush=True)

    print("\n  Starting Binance feed...", flush=True)
    from polymarket.market_feed import get_feed
    feed = get_feed()
    for _ in range(20):
        if feed.is_ready("BTC"): break
        await asyncio.sleep(0.5)
    print("  Feed ready.\n", flush=True)

    bankroll        = balance
    positions       = []
    closed          = []
    cycle           = 0
    last_epoch      = 0
    last_ptb        = 0.0
    window_side_lock: dict = {}   # epoch → "YES" | "NO"  (dominant side lock)

    while True:
        cycle += 1
        epoch = current_epoch()
        sl    = secs_left(epoch)

        yes_price, no_price, ptb, spot, slug = await fetch_market()

        # ── Window rollover ────────────────────────────────────────────────────
        if epoch != last_epoch and last_epoch != 0 and positions:
            closed, bankroll = settle_positions(positions, spot, last_ptb, bankroll, closed)
            positions.clear()
        if epoch != last_epoch:
            # Prune old locks
            window_side_lock.pop(last_epoch, None)
        last_epoch = epoch
        last_ptb   = ptb

        # ── TP / SL ───────────────────────────────────────────────────────────
        still_open = []
        for pos in positions:
            cur = yes_price if pos.side == "YES" else no_price
            unr = pos.unrealized(cur)
            if unr >= TP_PCT:
                p = _close_trade(pos, cur, bankroll)
                bankroll += pos.cost + p
                closed.append({"side": pos.side, "pnl": p, "tier": pos.bet_tier})
                print(f"\n  [TP] {pos.bet_tier} {pos.side} | pnl={p:+.4f} (+{unr*100:.1f}%)", flush=True)
            elif unr <= -SL_PCT:
                p = _close_trade(pos, cur, bankroll)
                bankroll += pos.cost + p
                closed.append({"side": pos.side, "pnl": p, "tier": pos.bet_tier})
                print(f"\n  [SL] {pos.bet_tier} {pos.side} | pnl={p:+.4f} ({unr*100:.1f}%)", flush=True)
            else:
                still_open.append(pos)
        positions = still_open

        # ── Window exposure tracking ───────────────────────────────────────────
        window_positions = [p for p in positions if p.window_epoch == epoch]
        window_cost      = sum(p.cost for p in window_positions)
        window_cap       = bankroll * MAX_WINDOW_EXP

        strong_count = sum(1 for p in window_positions if p.bet_tier == "STRONG")
        medium_count = sum(1 for p in window_positions if p.bet_tier == "MEDIUM")
        weak_count   = sum(1 for p in window_positions if p.bet_tier == "WEAK")

        # ── Signal computation ─────────────────────────────────────────────────
        entered_this_cycle = []
        stopping = bool(deadline and time.time() >= deadline)
        can_enter = (
            ENTRY_MIN_SECS <= sl <= ENTRY_MAX_SECS
            and bankroll > FLOOR_USD
            and window_cost < window_cap
            and not stopping
        )

        if can_enter:
            signals = compute_tiered_signal("BTC", yes_price, no_price, spot, ptb, epoch)

            for tier, side, ep, pm, ev, edge, mom, wdelta, rsi in signals:
                # Dominant-side lock: once a side is chosen for this window, stick with it
                locked_side = window_side_lock.get(epoch)
                if locked_side and side != locked_side:
                    continue  # skip conflicting side

                # Check per-tier limits
                if tier == "STRONG" and strong_count >= STRONG_MAX: continue
                if tier == "MEDIUM" and medium_count >= MEDIUM_MAX: continue
                if tier == "WEAK"   and weak_count   >= WEAK_MAX:   continue

                # Pick bet size
                bet = {"STRONG": STRONG_BET, "MEDIUM": MEDIUM_BET, "WEAK": WEAK_BET}[tier]

                # Check exposure & floor
                if window_cost + bet > window_cap: break
                if bankroll - bet < FLOOR_USD: break

                shares   = bet / max(ep, 0.01)
                bankroll -= bet
                window_cost += bet

                pos = Position(
                    side=side, entry_price=ep, shares=shares,
                    cost=bet, p_model=pm, bet_tier=tier,
                    entry_time=time.time(), window_epoch=epoch,
                    trade_id=uuid.uuid4().hex[:10],
                    edge=edge, ev=ev,
                    momentum_pct=mom, window_delta_pct=wdelta,
                    rsi=rsi, secs_at_entry=sl,
                )
                positions.append(pos)
                entered_this_cycle.append((tier, side, ep, shares, bet, pm, ev, edge))

                # Set dominant side lock on first entry
                if epoch not in window_side_lock:
                    window_side_lock[epoch] = side

                if tier == "STRONG": strong_count += 1
                elif tier == "MEDIUM": medium_count += 1
                else: weak_count += 1

                # ไม่เข้าซ้ำ side เดิมใน cycle เดียว (รอ cycle ถัดไป)
                break

        # ── Dashboard ─────────────────────────────────────────────────────────
        sep("-")
        win_delta_pct = (spot - ptb) / ptb * 100.0 if ptb > 0 else 0.0
        wins      = [c for c in closed if c["pnl"] > 0]
        total_pnl = sum(c["pnl"] for c in closed)

        print(f"  {datetime.now().strftime('%H:%M:%S')} | cycle={cycle} | {slug[-20:]} | {sl:3d}s", flush=True)
        print(f"  spot=${spot:,.2f}  ptb=${ptb:,.2f}  delta={win_delta_pct:+.3f}%  "
              f"YES={yes_price:.4f}  NO={no_price:.4f}", flush=True)
        print(f"  bankroll=${bankroll:.4f} | closed={len(closed)} wins={len(wins)} "
              f"pnl={total_pnl:+.4f} | open={len(positions)}", flush=True)

        # Window exposure bar
        used_pct = window_cost / max(bankroll, 1) * 100
        bar_filled = int(used_pct / 2)
        bar = "[" + "#" * bar_filled + "-" * (50 - bar_filled) + "]"
        locked_side_display = window_side_lock.get(epoch, "FREE")
        print(f"  Window exp: {bar} {used_pct:.1f}%/{MAX_WINDOW_EXP*100:.0f}% "
              f"(S={strong_count}/{STRONG_MAX} M={medium_count}/{MEDIUM_MAX} W={weak_count}/{WEAK_MAX}) "
              f"[lock={locked_side_display}]",
              flush=True)

        # Open positions
        for pos in positions:
            cur = yes_price if pos.side == "YES" else no_price
            unr = pos.unrealized(cur)
            bar = "+" if unr >= 0 else "-"
            print(f"  [{pos.bet_tier:6s}] {pos.side} | entry={pos.entry_price:.4f} "
                  f"cur={cur:.4f} {bar}{abs(unr)*100:.2f}% | "
                  f"held={int(time.time()-pos.entry_time)}s EV={pos.ev:+.4f}", flush=True)

        # Signal fired this cycle
        if entered_this_cycle:
            for tier, side, ep, shares, bet, pm, ev, edge in entered_this_cycle:
                print(f"\n  >>> [{tier}] BUY {side} | price={ep:.4f} shares={shares:.4f} "
                      f"bet=${bet:.2f} | p_model={pm:.4f} EV={ev:+.4f} edge={edge:+.4f} | "
                      f"bankroll=${bankroll:.4f}", flush=True)
        elif can_enter:
            print(f"  SIGNAL: no edge found this cycle", flush=True)
        elif sl < ENTRY_MIN_SECS:
            print(f"  SIGNAL: too late ({sl}s < {ENTRY_MIN_SECS}s)", flush=True)
        elif sl > ENTRY_MAX_SECS:
            print(f"  SIGNAL: too early ({sl}s > {ENTRY_MAX_SECS}s)", flush=True)
        elif stopping:
            print("  SIGNAL: stopping; no new entries", flush=True)
        else:
            print(f"  SIGNAL: floor/cap reached", flush=True)

        sep("-")
        print(flush=True)

        if stopping:
            if positions:
                print("  [STOP] Duration reached; waiting for open positions to settle.", flush=True)
            else:
                print("  [STOP] Duration reached; no open positions remain.", flush=True)
                break

        await asyncio.sleep(loop_sec)

    if write_final_summary:
        _write_summary()


if __name__ == "__main__":
    args = _parse_args()
    try:
        asyncio.run(main(
            duration_seconds=_duration_seconds(args.duration_hours, args.duration_minutes),
            balance=args.balance,
            loop_sec=args.loop_sec,
            write_final_summary=not args.no_summary,
        ))
    except KeyboardInterrupt:
        print("\n  Stopped.", flush=True)
        if not args.no_summary:
            _write_summary()

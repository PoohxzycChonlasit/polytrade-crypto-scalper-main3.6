from __future__ import annotations

import argparse
import json
import logging
import subprocess
import threading
from dataclasses import asdict
from pathlib import Path


from config.settings import get_settings
from crypto_scalper.live_runner import main as run_scalper
from utils.logger import get_telegram_notifier, setup_logger
from polymarket.signal import BACKTEST_WIN_RATE


LOGGER = logging.getLogger(__name__)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="PolyTrade Crypto Scalper.")
    parser.add_argument(
        "--mode",
        choices=["polymarket", "scalper", "dashboard", "realtime", "polymarket-backtest", "polymarket-5m-dashboard", "polymarket-realtime", "hft"],
        required=True,
        help="Which subsystem to run.",
    )

    parser.add_argument(
        "--scalper-mode",
        choices=["dry-run", "live"],
        default="dry-run",
        help="Runner mode when using --mode scalper.",
    )
    parser.add_argument(
        "--symbol",
        default="BTC/USDT",
        help="Trading pair for realtime mode, e.g. BTC/USDT or BTC/USD.",
    )
    parser.add_argument(
        "--interval",
        type=int,
        default=60,
        help="Scan interval in seconds for polymarket-realtime (default: 60).",
    )
    parser.add_argument(
        "--days",
        type=int,
        default=60,
        help="Number of days of history for polymarket-backtest (default: 60).",
    )
    parser.add_argument(
        "--asset",
        default="BTC",
        help="Asset symbol for polymarket-backtest, e.g. BTC, ETH (default: BTC).",
    )
    parser.add_argument(
        "--min-edge",
        type=float,
        default=3.0,
        metavar="PCT",
        dest="min_edge",
        help="Minimum edge %% to enter a trade in backtest (default: 3.0). "
             "3.0=aggressive, 5.0=moderate, 8.0=conservative.",
    )
    parser.add_argument(
        "--balance",
        type=float,
        default=8.89,
        metavar="USD",
        help="Starting balance in USD for polymarket-backtest (default: 8.89).",
    )
    parser.add_argument(
        "--score-scale",
        action="store_true",
        default=False,
        dest="score_scale",
        help="Score-proportional bet sizing: score=0.95→2x, score=0.85→1.5x, score=0.50→1x.",
    )
    parser.add_argument(
        "--momentum-price",
        action="store_true",
        default=False,
        dest="momentum_price",
        help="Momentum-adjusted entry price: simulate buying counter-side at real discount "
             "when momentum is strong (e.g. BTC +0.60pct -> NO priced at ~0.44 not 0.50).",
    )
    return parser


def run_polymarket_mode() -> int:
    from polymarket.trader import PolymarketTrader

    trader = PolymarketTrader()
    LOGGER.info("Starting PolyTrade Crypto Scalper trading cycle (paper_trading=%s).", trader.settings.paper_trading)
    outcomes = trader.run_single_cycle(top_n=7)

    for outcome in outcomes:
        if outcome.skipped:
            LOGGER.info("[SKIP] %s — %s", outcome.market_id, outcome.skip_reason)
        else:
            order_id = outcome.receipt.order_id if outcome.receipt else "none"
            LOGGER.info(
                "[TRADE] %s | decision=%s confidence=%.2f order=%s",
                outcome.market_id,
                outcome.decision,
                outcome.confidence,
                order_id,
            )

    print(json.dumps(
        [
            {
                "market_id": o.market_id,
                "question": o.question,
                "decision": o.decision,
                "confidence": o.confidence,
                "skipped": o.skipped,
                "skip_reason": o.skip_reason,
                "order_id": o.receipt.order_id if o.receipt else None,
                "order_status": o.receipt.status if o.receipt else None,
            }
            for o in outcomes
        ],
        indent=2,
    ))
    return 0


def run_polymarket_backtest(
    days: int = 60, asset: str = "BTC", min_edge: float = 3.0,
    balance: float = 8.89, score_scale: bool = False, momentum_price: bool = False,
) -> int:
    from polymarket.backtester_5m import main_runner
    assets = [a.strip().upper() for a in asset.split(",")]
    if len(assets) == 1:
        LOGGER.info(
            "Starting polymarket-backtest | asset=%s days=%d balance=$%.2f "
            "min_edge=%.1f%% score_scale=%s momentum_price=%s",
            assets[0], days, balance, min_edge, score_scale, momentum_price,
        )
        return main_runner(days=days, asset=assets[0], initial_balance=balance,
                           min_edge_pct=min_edge, score_scale=score_scale,
                           momentum_price=momentum_price)

    # Multi-asset: split capital evenly, run each asset separately
    LOGGER.info(
        "Starting multi-asset backtest | assets=%s days=%d balance=$%.2f "
        "min_edge=%.1f%% score_scale=%s momentum_price=%s",
        assets, days, balance, min_edge, score_scale, momentum_price,
    )
    per_asset_balance = balance / len(assets)
    for a in assets:
        LOGGER.info("  Running %s (balance=$%.2f) ...", a, per_asset_balance)
        main_runner(days=days, asset=a, initial_balance=per_asset_balance,
                    min_edge_pct=min_edge, score_scale=score_scale,
                    momentum_price=momentum_price)

    LOGGER.info("Multi-asset backtest complete. Check backtest_results/polymarket_5m/ for per-asset results.")
    return 0


def run_polymarket_realtime(interval: int) -> int:
    import signal
    import time
    from datetime import datetime, timezone
    from logging.handlers import RotatingFileHandler

    from polymarket.trader import PolymarketTrader
    from polymarket.realtime_logger import RealtimeLogger, ScanRecord
    from utils.display import PolymarketRealtimeDisplay

    settings = get_settings()
    trader   = PolymarketTrader()

    # Pre-fetch balance so the display and logger start with correct data
    LOGGER.info("Fetching initial bankroll...")
    trader._ensure_connected()
    
    if not trader._connected:
        LOGGER.error("CRITICAL: Failed to connect to Polymarket! Please check your POLYMARKET_PRIVATE_KEY and POLYMARKET_FUNDER in .env.")
        LOGGER.error("Setting display balance to $0.00 to indicate connection failure.")
        trader._apply_balance(0.0)
    
    rl_logger = RealtimeLogger(initial_balance=settings.account_balance)
    display  = PolymarketRealtimeDisplay(
        paper_trading  = settings.paper_trading,
        interval       = interval,
        snipe_min_edge = settings.snipe_min_edge,
    )

    stop       = threading.Event()
    cycle_num  = 0

    def _handle_sigint(*_args: object) -> None:
        stop.set()

    signal.signal(signal.SIGINT, _handle_sigint)

    # Identify console handlers (everything that is NOT a file handler).
    # We remove them before entering the Live screen so their output does not
    # bleed into the Rich display, then restore them on exit.
    root_log = logging.getLogger()
    _console_handlers = [
        h for h in root_log.handlers
        if not isinstance(h, (logging.FileHandler, RotatingFileHandler))
    ]

    LOGGER.info(
        "polymarket-realtime started | interval=%ds paper=%s snipe_edge=%.0f%%",
        interval, settings.paper_trading, settings.snipe_min_edge * 100,
    )
    tg = get_telegram_notifier()
    if tg:
        mode = "PAPER" if settings.paper_trading else "LIVE"
        status = "CONNECTED" if trader._connected else "CONNECTION_FAILED"
        from utils.telegram_reporter import build_startup_alert
        wallet = settings.polymarket_proxy_wallet or settings.polymarket_funder
        tg.send_message(build_startup_alert(
            mode=mode,
            status=status,
            interval=interval,
            bankroll=settings.account_balance,
            paper=settings.paper_trading,
            wallet=wallet,
            gas_note="Required for LIVE orders on Polygon",
            snipe_min_edge=settings.snipe_min_edge,
            floor=settings.bankroll_floor,
            daily_dd_limit=settings.max_daily_drawdown,
            max_open_positions=settings.max_open_positions,
        ))

    try:
        from daily_report import run_scheduler
        run_scheduler()
    except Exception as e:
        LOGGER.warning("Could not start daily report scheduler: %s", e)

    for h in _console_handlers:
        root_log.removeHandler(h)

    with display:
        last_cycle = time.monotonic() - interval  # fire immediately on first loop

        last_tick = 0.0
        last_orderbook_tick = 0.0

        while not stop.is_set():
            now_mono = time.monotonic()
            elapsed  = now_mono - last_cycle
            next_in  = max(0, int(interval - elapsed))
            display.update_countdown(next_in)

            # ── REALTIME LOOP (every 1s) ── Oracle prices + countdown refresh ──
            if now_mono - last_tick >= 1.0:
                last_tick = now_mono

                # Compute 5-minute window clock once (same for all assets)
                now_ts   = int(time.time())
                epoch    = now_ts - (now_ts % 300)
                countdown = max(0, epoch + 300 - now_ts)
                win_start = datetime.fromtimestamp(epoch, tz=timezone.utc).strftime("%H:%M")
                win_end   = datetime.fromtimestamp(epoch + 300, tz=timezone.utc).strftime("%H:%M")
                window_ts = f"{win_start}-{win_end}"

                ticker_updates: dict[str, dict] = {}
                for ticker in display._TICKERS:
                    state  = trader.ptb_tracker.get_state(ticker)
                    symbol = f"pm-5m-{ticker.lower()}"

                    trader.tracker.update_polymarket_unrealized(symbol, state.is_above_ptb)
                    if countdown <= 5:
                        trader.settle_and_record(symbol, state.is_above_ptb)

                    ticker_updates[ticker] = {
                        "ref_price":     state.price_to_beat,
                        "current_price": state.current_price,
                        "is_above":      state.is_above_ptb,
                        "price_diff":    state.price_diff_pct,
                        "countdown":     countdown,
                        "window_ts":     window_ts,
                    }

                if now_mono - last_orderbook_tick >= 5.0:
                    last_orderbook_tick = now_mono
                    for ticker in display._TICKERS:
                        sig = trader.last_signals.get(ticker)
                        outcome = sig.side if sig and sig.side in ("YES", "NO") else "YES"
                        confidence = sig.score if sig and sig.score > 0 else BACKTEST_WIN_RATE
                        metrics = trader.get_market_display_metrics(
                            ticker=ticker,
                            outcome=outcome,
                            confidence=confidence,
                        )
                        ticker_updates.setdefault(ticker, {}).update({
                            "bid":         metrics.bid,
                            "ask":         metrics.ask,
                            "spread":      metrics.spread,
                            "snipe_score": metrics.snipe_score,
                            "edge_pct":    metrics.edge_pct,
                        })
                        if settings.arb_display_enabled:
                            arb = trader.get_arbitrage_opportunity(ticker)
                            arb_data = asdict(arb)
                            arb_data.pop("ticker", None)
                            display.update_arbitrage(ticker, **arb_data)

                display.update_realtime_batch(ticker_updates)

                # v3.1: Panic Sell check (every second when countdown <= 20s)
                trader.panic_sell_check(countdown)

                # v3.1: Take Profit check (every second — catch profits early)
                trader.check_take_profit(countdown)

                # v3.5: Stop Loss check (every second)
                trader.check_stop_loss(countdown)

                # Push WebSocket sync status
                ws_status = trader.ptb_tracker._feed.get_ws_sync_status()
                display.update_ws_status(ws_status)

                # Log a compact oracle line for active markets only (file log only — console removed).
                active_bits = []
                for ticker in display._TICKERS:
                    item = ticker_updates.get(ticker, {})
                    edge = display._markets[ticker].get("edge_pct") or 0.0
                    active_bits.append(
                        f"{ticker} PTB=${float(item.get('ref_price', 0.0)):,.2f} "
                        f"Oracle=${float(item.get('current_price', 0.0)):,.2f} "
                        f"Edge={float(edge) * 100:.2f}%"
                    )
                LOGGER.info("[REALTIME 1s] %s | Countdown: %ds", " | ".join(active_bits), countdown)

            if elapsed >= interval:
                last_cycle = time.monotonic()
                cycle_num += 1

                LOGGER.info("[PM-REALTIME] Cycle #%s starting", cycle_num)

                # ── Run full AI + execution cycle ──────────────────────────
                try:
                    outcomes = trader.run_single_cycle(top_n=7)
                except Exception:
                    LOGGER.exception("Cycle #%s raised an exception — skipping.", cycle_num)
                    outcomes = []

                # ── Refresh portfolio after cycle ──────────────────────────
                display.update_portfolio(trader.tracker.summary())

                # ── Update per-market state and build cycle result list ────
                cycle_results: list[dict] = []

                for outcome in outcomes:
                    ticker = outcome.market_id.replace("pm-5m-", "").upper()

                    decision  = "rejected" if outcome.skipped else "approved"
                    notional  = outcome.risk_plan.notional_size if outcome.risk_plan else 0.0
                    signal    = "long" if outcome.decision == "buy" else "flat" if outcome.skipped else "wait"

                    # Only call AI and Risk for open slots, but update display with latest fetched ptb
                    ptb_info = trader.ptb_tracker.get_market_ptb(ticker)

                    sig = trader.last_signals.get(ticker)
                    display_outcome = "NO" if outcome.decision == "sell" else "YES"
                    if outcome.skipped and sig and sig.side in ("YES", "NO"):
                        display_outcome = sig.side
                    display_confidence = (
                        outcome.confidence
                        if outcome.confidence > 0
                        else sig.score if sig and sig.score > 0
                        else BACKTEST_WIN_RATE
                    )
                    metrics = trader.get_market_display_metrics(
                        ticker=ticker,
                        outcome=display_outcome,
                        confidence=display_confidence,
                    )

                    display.update_market(
                        ticker,
                        ref_price     = ptb_info.price_to_beat,
                        current_price = ptb_info.current_price,
                        is_above      = ptb_info.is_above_ptb,
                        price_diff    = ptb_info.price_diff_pct,
                        bid           = metrics.bid,
                        ask           = metrics.ask,
                        spread        = metrics.spread,
                        snipe_score   = metrics.snipe_score,
                        edge_pct      = metrics.edge_pct,
                        signal        = signal,
                        confidence    = outcome.confidence,
                        decision      = decision,
                        size          = notional,
                    )

                    # Record trade in display if order was placed
                    if not outcome.skipped and outcome.receipt and outcome.risk_plan:
                        rp = outcome.risk_plan
                        display.add_trade(
                            ticker   = ticker,
                            side     = outcome.decision.upper(),
                            price    = rp.entry_price,
                            size     = rp.position_size,
                            notional = rp.notional_size,
                            status   = outcome.receipt.status,
                        )

                    cycle_results.append({
                        "ticker":      ticker,
                        "decision":    decision,
                        "confidence":  outcome.confidence,
                        "skipped":     outcome.skipped,
                        "snipe_score": metrics.snipe_score,
                    })

                    # ── Write scan record to CSV log ──────────────────────────
                    now_utc    = datetime.now(timezone.utc)
                    sig        = trader.last_signals.get(ticker)
                    rl_logger.log_scan(ScanRecord(
                        timestamp_utc  = now_utc.isoformat(),
                        date_th        = now_utc.strftime("%d/%m/%Y"),
                        time_th        = now_utc.strftime("%H:%M:%S"),
                        asset          = ticker,
                        feed           = "polymarket-5m",
                        decision       = decision,
                        confidence     = outcome.confidence,
                        edge           = sig.score if sig else 0.0,
                        momentum_pct   = sig.momentum_pct if sig else 0.0,
                        score          = sig.score if sig else 0.0,
                        signal         = sig.side if sig else "SKIP",
                        position_size  = notional,
                        order_id       = outcome.receipt.order_id if outcome.receipt else "",
                        order_status   = outcome.receipt.status if outcome.receipt else "skipped",
                        skip_reason    = outcome.skip_reason or "",
                        daily_pnl_pct  = (
                            (settings.account_balance - rl_logger.start_of_day_balance)
                            / max(rl_logger.start_of_day_balance, 0.01)
                        ),
                        bankroll       = settings.account_balance,
                    ))

                display.update_cycle(cycle_results, cycle_num)



            time.sleep(0.25)

    for h in _console_handlers:
        root_log.addHandler(h)

    LOGGER.info("polymarket-realtime stopped after %s cycles.", cycle_num)
    return 0


def run_polymarket_5m_dashboard() -> int:
    dashboard_path = Path(__file__).resolve().parent / "dashboard" / "polymarket_5m_dashboard.py"
    command = ["streamlit", "run", str(dashboard_path)]
    LOGGER.info("Starting polymarket 5m dashboard with command: %s", " ".join(command))
    completed = subprocess.run(command, check=False)
    return completed.returncode


def run_scalper_mode(scalper_mode: str) -> int:
    import sys

    LOGGER.info("Scalper mode selected with submode=%s", scalper_mode)
    sys.argv = ["live_runner.py", "--mode", scalper_mode]
    return run_scalper()



def run_realtime_mode(symbol: str) -> int:
    import signal
    import time

    from crypto_scalper.realtime_feed import CryptoRealtimeFeed
    from utils.display import RealtimeTickerDisplay
    from utils.position_tracker import PositionTracker

    settings = get_settings()
    feed = CryptoRealtimeFeed(symbol=symbol, settings=settings)
    tracker = PositionTracker(settings=settings)
    stop = threading.Event()

    def _handle_sigint(*_args: object) -> None:
        stop.set()

    signal.signal(signal.SIGINT, _handle_sigint)

    display = RealtimeTickerDisplay(
        symbol=symbol,
        exchange=settings.crypto_exchange,
        paper_trading=settings.paper_trading,
    )

    def _on_tick(tick: object) -> None:
        display.update_tick(tick)
        triggered = tracker.update_price(symbol, getattr(tick, "last_price", 0.0))
        if triggered:
            LOGGER.warning("Auto-closed %s positions (SL/TP hit)", len(triggered))
        display.update_portfolio(tracker.summary())

    feed.subscribe(_on_tick)
    feed.start()

    LOGGER.info(
        "Realtime feed started | symbol=%s exchange=%s",
        symbol,
        settings.crypto_exchange,
    )

    with display:
        while not stop.is_set():
            time.sleep(0.25)

    feed.stop()
    return 0


def run_dashboard_mode() -> int:
    dashboard_path = Path(__file__).resolve().parent / "dashboard" / "app.py"
    command = ["streamlit", "run", str(dashboard_path)]
    LOGGER.info("Starting dashboard with command: %s", " ".join(command))
    completed = subprocess.run(command, check=False)
    return completed.returncode


def main() -> int:
    args = build_parser().parse_args()
    settings = get_settings()
    setup_logger(settings.log_level, settings.log_dir)

    if args.mode == "polymarket":
        return run_polymarket_mode()
    if args.mode == "polymarket-realtime":
        return run_polymarket_realtime(args.interval)
    if args.mode == "polymarket-backtest":
        return run_polymarket_backtest(days=args.days, asset=args.asset, min_edge=args.min_edge,
                                       balance=args.balance, score_scale=args.score_scale,
                                       momentum_price=args.momentum_price)
    if args.mode == "polymarket-5m-dashboard":
        return run_polymarket_5m_dashboard()
    if args.mode == "scalper":
        return run_scalper_mode(args.scalper_mode)
    if args.mode == "dashboard":
        return run_dashboard_mode()
    if args.mode == "realtime":
        return run_realtime_mode(args.symbol)
    if args.mode == "hft":
        from hft.main import run_hft
        import asyncio
        paper = settings.paper_trading
        asyncio.run(run_hft(bankroll=args.balance, paper=paper))
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

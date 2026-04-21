from __future__ import annotations

import argparse
import json
import logging
import subprocess
import threading
from pathlib import Path

from ai_agents.orchestrator import PolyTradeOrchestrator
from config.settings import get_settings
from crypto_scalper.live_runner import main as run_scalper
from utils.logger import setup_logger


LOGGER = logging.getLogger(__name__)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="PolyTrade Crypto Scalper.")
    parser.add_argument(
        "--mode",
        choices=["polymarket", "scalper", "ai-orchestrator", "dashboard", "realtime", "polymarket-backtest", "polymarket-5m-dashboard", "polymarket-realtime"],
        required=True,
        help="Which subsystem to run.",
    )
    parser.add_argument(
        "--objective",
        default="Review market state and propose the safest next action.",
        help="Objective for ai-orchestrator mode.",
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
        "--ai-cycle",
        type=int,
        default=0,
        metavar="SECONDS",
        help="Run AI analysis every N seconds in realtime mode (0 = disabled).",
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


def run_polymarket_backtest(days: int = 60, asset: str = "BTC", min_edge: float = 3.0) -> int:
    from polymarket.backtester_5m import main_runner
    LOGGER.info("Starting polymarket-backtest | asset=%s days=%d min_edge=%.1f%%", asset, days, min_edge)
    return main_runner(days=days, asset=asset, min_edge_pct=min_edge)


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

                display.update_realtime_batch(ticker_updates)

                # Push WebSocket sync status
                ws_status = trader.ptb_tracker._feed.get_ws_sync_status()
                display.update_ws_status(ws_status)

                # Log BTC oracle line every second (file log only — console removed)
                btc = ticker_updates.get("BTC", {})
                btc_edge = display._markets["BTC"].get("edge_pct") or 0.0
                LOGGER.info(
                    "[REALTIME 1s] BTC PTB: $%s | Oracle: $%s | Countdown: %ds | Edge: %.2f%%",
                    f"{btc.get('ref_price', 0.0):,.2f}",
                    f"{btc.get('current_price', 0.0):,.2f}",
                    countdown,
                    float(btc_edge) * 100,
                )

            if elapsed >= interval:
                last_cycle = time.monotonic()
                cycle_num += 1

                LOGGER.info("[PM-REALTIME] AI Cycle #%s starting", cycle_num)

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

                    # Try fetching live orderbook (fails gracefully in paper mode)
                    bid, ask, spread, snipe_score = 0.0, 0.0, 0.0, 0.0
                    try:
                        ob     = trader.client.get_orderbook(outcome.market_id)
                        bid    = ob.best_bid
                        ask    = ob.best_ask
                        spread = ob.spread
                        snipe_score = trader._snipe_score(ask, outcome.confidence)
                    except Exception:
                        pass

                    decision  = "rejected" if outcome.skipped else "approved"
                    notional  = outcome.risk_plan.notional_size if outcome.risk_plan else 0.0
                    signal    = "long" if outcome.decision == "buy" else "flat" if outcome.skipped else "wait"

                    # Only call AI and Risk for open slots, but update display with latest fetched ptb
                    ptb_info = trader.ptb_tracker.get_market_ptb(ticker)

                    # edge_pct: use snipe_score as a proxy; will be 0 until AI provides it
                    edge_pct = snipe_score if snipe_score > 0 else 0.0

                    display.update_market(
                        ticker,
                        ref_price     = ptb_info.price_to_beat,
                        current_price = ptb_info.current_price,
                        is_above      = ptb_info.is_above_ptb,
                        price_diff    = ptb_info.price_diff_pct,
                        bid           = bid,
                        ask           = ask,
                        spread        = spread,
                        snipe_score   = snipe_score,
                        edge_pct      = edge_pct,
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
                        "snipe_score": snipe_score,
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

                # ── Push AI Layer breakdown to dashboard ───────────────────
                ai_layers: list[dict] = []
                for ticker_key, layer in trader.last_ai_layers.items():
                    ai_layers.append({
                        "ticker":            layer.ticker,
                        "decision":          layer.decision.upper(),
                        "confidence":        layer.confidence,
                        "data_quality":      layer.data_quality,
                        "data_price":        layer.data_price,
                        "quant_edge":        layer.quant_edge,
                        "quant_ev":          layer.quant_ev,
                        "quant_confidence":  layer.quant_confidence,
                        "quant_true_prob":   layer.quant_true_prob,
                        "strategy_signal":   layer.strategy_signal,
                        "strategy_quality":  layer.strategy_quality,
                        "risk_decision":     layer.risk_decision,
                        "risk_size":         layer.risk_size,
                        "at":                layer.at,
                    })
                if ai_layers:
                    display.update_ai_layer(ai_layers)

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


def run_ai_mode(objective: str) -> int:
    orchestrator = PolyTradeOrchestrator()
    result = orchestrator.run(objective=objective, context={"source": "main.py"})
    LOGGER.info("AI Orchestrator decision=%s confidence=%.2f", result.decision, result.confidence)
    print(json.dumps(
        {
            "decision": result.decision,
            "confidence": result.confidence,
            "summary": result.summary,
            "responses": [
                {
                    "agent_name": response.agent_name,
                    "status": response.status,
                    "content": response.content,
                    "metadata": response.metadata,
                }
                for response in result.responses
            ],
        },
        indent=2,
    ))
    return 0


def run_realtime_mode(symbol: str, ai_cycle_seconds: int) -> int:
    import signal
    import time

    from crypto_scalper.realtime_feed import CryptoRealtimeFeed
    from utils.display import RealtimeTickerDisplay
    from utils.position_tracker import PositionTracker

    settings = get_settings()
    feed = CryptoRealtimeFeed(symbol=symbol, settings=settings)
    tracker = PositionTracker(settings=settings)
    orchestrator = PolyTradeOrchestrator() if ai_cycle_seconds > 0 else None
    last_ai_run = 0.0
    stop = threading.Event()

    def _handle_sigint(*_args: object) -> None:
        stop.set()

    signal.signal(signal.SIGINT, _handle_sigint)

    display = RealtimeTickerDisplay(
        symbol=symbol,
        exchange=settings.crypto_exchange,
        paper_trading=settings.paper_trading,
        ai_cycle_seconds=ai_cycle_seconds,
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
        "Realtime feed started | symbol=%s exchange=%s ai_cycle=%s",
        symbol,
        settings.crypto_exchange,
        f"{ai_cycle_seconds}s" if ai_cycle_seconds > 0 else "off",
    )

    with display:
        while not stop.is_set():
            time.sleep(0.25)

            if orchestrator and ai_cycle_seconds > 0:
                now = time.monotonic()
                elapsed = now - last_ai_run
                remaining = max(0, ai_cycle_seconds - int(elapsed))

                if elapsed >= ai_cycle_seconds:
                    last_ai_run = now
                    tick = feed.get_latest()
                    if tick is not None:
                        LOGGER.info("[AI CYCLE] %s @ %.2f", symbol, tick.last_price)
                        result = orchestrator.run(
                            objective=(
                                f"Analyse realtime {symbol} data: "
                                f"price={tick.last_price:.2f} bid={tick.bid:.2f} "
                                f"ask={tick.ask:.2f} change={tick.change_pct_24h:.2f}% "
                                f"vol={tick.volume_24h:.0f}"
                            ),
                            context={"symbol": symbol, "source": tick.source},
                        )
                        summary = json.loads(result.summary)
                        display.update_ai(
                            decision=result.decision,
                            confidence=result.confidence,
                            edge=summary.get("quant_edge", "n/a"),
                            next_in=ai_cycle_seconds,
                        )
                else:
                    tick = feed.get_latest()
                    if tick is not None and display._ai:
                        display._ai["next_in"] = remaining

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
        return run_polymarket_backtest(days=args.days, asset=args.asset, min_edge=args.min_edge)
    if args.mode == "polymarket-5m-dashboard":
        return run_polymarket_5m_dashboard()
    if args.mode == "scalper":
        return run_scalper_mode(args.scalper_mode)
    if args.mode == "dashboard":
        return run_dashboard_mode()
    if args.mode == "realtime":
        return run_realtime_mode(args.symbol, args.ai_cycle)
    return run_ai_mode(args.objective)


if __name__ == "__main__":
    raise SystemExit(main())

from __future__ import annotations

import logging
from dataclasses import dataclass

from ai_agents.orchestrator import AILayerBreakdown, PolyTradeOrchestrator, extract_ai_layer
from config.settings import Settings, get_settings
from polymarket.client import BUY, SELL, OrderReceipt, PolymarketClient
from polymarket.gamma_fetcher import GammaFetcher, GammaMarket
from polymarket.order_manager import OrderRequest, PolymarketOrderManager
from polymarket.signal import BACKTEST_EDGE, BACKTEST_WIN_RATE, SignalResult, compute_realtime_signal
from polymarket.virtual_ptb import VirtualPriceToBeatTracker
from utils.position_tracker import PositionTracker
from utils.risk_manager import FLOOR_BALANCE, RiskManager, RiskPlan, get_bankroll_tier
from utils.logger import get_telegram_notifier


LOGGER = logging.getLogger(__name__)


@dataclass(slots=True)
class TradeOutcome:
    market_id: str
    question: str
    decision: str
    confidence: float
    risk_plan: RiskPlan | None
    receipt: OrderReceipt | None
    skipped: bool
    skip_reason: str


class PolymarketTrader:
    """Coordinate one full Polymarket trading cycle.

    Workflow per cycle:
    1. Fetch top active markets from Gamma.
    2. For each market, run the five-agent AI pipeline.
    3. If the pipeline approves, build a risk plan and place an order.
       In paper-trading mode the order is logged but never submitted.
    """

    def __init__(
        self,
        settings: Settings | None = None,
        tracker: PositionTracker | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        self.client = PolymarketClient()
        self.gamma = GammaFetcher()
        self.orchestrator = PolyTradeOrchestrator(settings=self.settings)
        self.order_manager = PolymarketOrderManager(
            account_balance=self.settings.account_balance,
            max_risk_per_trade=self.settings.max_risk_per_trade,
            stop_loss_pct=self.settings.default_stop_loss_pct,
            kelly_fraction_cap=self.settings.kelly_fraction_cap,
        )
        self.tracker = tracker or PositionTracker(settings=self.settings)
        self.ptb_tracker = VirtualPriceToBeatTracker()
        self._connected = False
        # Tracking to ensure exactly 1 bet per asset per 5-min window
        self._placed_epochs: dict[str, int] = {}
        self.last_ai_layers: dict[str, AILayerBreakdown] = {}
        # Last cycle signal per ticker — read by main.py for CSV logging
        self.last_signals: dict[str, SignalResult] = {}
        # Loss cluster pause tracker
        self._risk_mgr = RiskManager(initial_balance=self.settings.account_balance or 8.89)
        # Real CLOB token IDs per ticker: ticker → (yes_token_id, no_token_id)
        # Refreshed each cycle in _select_markets(); empty = use synthetic fallback
        self._real_token_ids: dict[str, tuple[str, str]] = {}

    # ------------------------------------------------------------------
    # Connection
    # ------------------------------------------------------------------

    def _ensure_connected(self) -> None:
        if self._connected:
            return

        LOGGER.info(
            "Connecting to Polymarket CLOB client (paper_trading=%s) to fetch balance...",
            self.settings.paper_trading,
        )
        try:
            self.client.connect()
            real_balance = self.client.get_usdc_balance()

            # Proxy wallet fallback: EOA may show $0 even when proxy wallet holds funds
            if real_balance == 0.0 and self.settings.paper_trading:
                LOGGER.info(
                    "API returned $0.00 for EOA. Using known Proxy Wallet balance for simulation."
                )
                real_balance = self.settings.account_balance or 8.89

            self._apply_balance(real_balance)
            LOGGER.info("Bankroll fetched: $%.2f", real_balance)
            if real_balance == 0:
                LOGGER.warning("Wallet Balance is $0.00. Orders will be skipped.")
        except Exception:
            LOGGER.exception("Failed to connect to Polymarket CLOB. Using Default Bankroll.")

        self._connected = True

    def _apply_balance(self, balance: float) -> None:
        """Propagate a fresh balance to all sub-components and log tier info."""
        self.settings.account_balance    = balance
        self.tracker.account_balance     = balance
        self.order_manager.account_balance = balance

        tier = get_bankroll_tier(balance)

        if balance < FLOOR_BALANCE:
            msg = f"[FLOOR BREACH] Balance ${balance:.2f} < floor ${FLOOR_BALANCE:.2f} -- ALL TRADING SUSPENDED"
            LOGGER.warning(msg)
            tg = get_telegram_notifier()
            if tg:
                from utils.telegram_reporter import build_floor_breach_alert
                tg.send_message(build_floor_breach_alert(balance, FLOOR_BALANCE))
        elif tier.label == "micro":
            LOGGER.info(
                "MICRO BANKROLL PROTECTION ACTIVE -- using conservative sizing | "
                "balance=$%.2f tier=%s max_risk=%.1f%% kelly=x%.2f min_bet=$%.2f",
                balance, tier.description,
                tier.max_risk_pct * 100, tier.kelly_fraction, tier.min_bet,
            )
        else:
            LOGGER.info(
                "Bankroll tier: %s | max_risk=%.2f%% kelly=x%.2f min_bet=$%.2f",
                tier.description,
                tier.max_risk_pct * 100, tier.kelly_fraction, tier.min_bet,
            )

    # ------------------------------------------------------------------
    # Market selection
    # ------------------------------------------------------------------

    def _select_markets(self, top_n: int = 7) -> list[GammaMarket]:
        """Return all 7 Polymarket Crypto 5M markets (Coinbase price feed).

        Also refreshes self._real_token_ids so live orders use correct CLOB token IDs.
        """
        crypto_tickers = {
            "BTC":  "BTC/USD",
            "ETH":  "ETH/USD",
            "SOL":  "SOL/USD",
            "XRP":  "XRP/USD",
            "DOGE": "DOGE/USD",
            "HYPE": "HYPE/USD",
            "BNB":  "BNB/USD",
        }
        # Refresh real token IDs from Gamma for live trading
        for ticker in crypto_tickers:
            try:
                active = self.gamma.get_current_5min_market(ticker)
                if active and active.yes_token_id and active.no_token_id:
                    self._real_token_ids[ticker] = (active.yes_token_id, active.no_token_id)
                    LOGGER.debug(
                        "[TokenID] %s YES=%s... NO=%s...",
                        ticker, active.yes_token_id[:12], active.no_token_id[:12],
                    )
            except Exception as exc:
                LOGGER.warning("[TokenID] Failed to fetch token IDs for %s: %s", ticker, exc)

        markets = [
            GammaMarket(
                market_id=f"pm-5m-{ticker.lower()}",
                question=f"Will {ticker} Up or Down - 5 min? | coinbase:{symbol}",
                volume=500_000.0,
                liquidity=250_000.0,
                end_date_iso="",
            )
            for ticker, symbol in crypto_tickers.items()
        ]
        token_ids_found = sum(1 for t in crypto_tickers if t in self._real_token_ids)
        LOGGER.info(
            "Selected %s Polymarket 5M Crypto markets | Real token IDs cached: %d/%d",
            len(markets), token_ids_found, len(crypto_tickers),
        )
        return markets[:top_n]

    def _snipe_score(self, best_ask: float, model_implied_prob: float) -> float:
        """Relative edge of model vs best ask. Positive = contract is underpriced."""
        if best_ask <= 0:
            return 0.0
        return (model_implied_prob - best_ask) / best_ask

    # ------------------------------------------------------------------
    # Per-market analysis → order decision
    # ------------------------------------------------------------------

    def _analyze_market(self, market: GammaMarket) -> TradeOutcome:
        # Extract Coinbase symbol embedded in the question field
        try:
            coinbase_symbol = market.question.split("coinbase:")[1].strip()
        except IndexError:
            coinbase_symbol = "BTC/USD"

        ticker = market.market_id.replace("pm-5m-", "").upper()
        ptb_info = self.ptb_tracker.get_market_ptb(ticker)

        # Structured Polymarket-aligned log line
        direction = "ABOVE" if ptb_info.is_above_ptb else "BELOW"
        LOGGER.info(
            "Polymarket Price To Beat: $%.4f | Oracle Price: $%.4f (%s %.4f%%) | "
            "Market Window: %ds remaining | market_id=%s",
            ptb_info.price_to_beat,
            ptb_info.current_price,
            direction,
            abs(ptb_info.price_diff_pct),
            ptb_info.seconds_remaining,
            market.market_id,
        )

        objective = (
            f"Evaluate Polymarket 5M prediction market: '{market.question}'. "
            f"Market ID={market.market_id} | "
            f"[POLYMARKET ORACLE] Price To Beat: ${ptb_info.price_to_beat:,.4f} | "
            f"Current Oracle Price: ${ptb_info.current_price:,.4f} ({direction} by {abs(ptb_info.price_diff_pct):.4f}%) | "
            f"Seconds Remaining in Round: {ptb_info.seconds_remaining}s. "
            "Decide whether to take a YES position (price will be ABOVE PTB at close)."
        )

        current_balance = self.settings.account_balance
        tier = get_bankroll_tier(current_balance)

        # Single Bet Per Window Guard
        if self._placed_epochs.get(ticker) == ptb_info.epoch_start_ts:
            LOGGER.info("[SKIP] %s already placed a bet for epoch %s", ticker, ptb_info.epoch_start_ts)
            return TradeOutcome(
                market_id=market.market_id, question=market.question, decision="skip",
                confidence=0.0, risk_plan=None, receipt=None, skipped=True,
                skip_reason=f"Max 1 trade per window (already placed for epoch {ptb_info.epoch_start_ts})"
            )

        # Floor guard — skip AI cycle entirely if balance is below floor
        if current_balance < FLOOR_BALANCE:
            LOGGER.warning(
                "[FLOOR BREACH] Skipping market %s — balance $%.2f < floor $%.2f",
                market.market_id, current_balance, FLOOR_BALANCE,
            )
            return TradeOutcome(
                market_id=market.market_id, question=market.question,
                decision="skip", confidence=0.0,
                risk_plan=None, receipt=None, skipped=True,
                skip_reason=f"Floor breach: balance ${current_balance:.2f} < floor ${FLOOR_BALANCE:.2f}",
            )

        # ── Counter-momentum signal (validated strategy — mirrors backtester_5m exactly) ──
        signal: SignalResult = compute_realtime_signal(ticker)
        self.last_signals[ticker] = signal
        window_delta = ptb_info.current_price - ptb_info.price_to_beat

        LOGGER.info(
            "[Signal] %s side=%s score=%.2f mom=%.3f%% rsi=%.1f vol=%.2f | WinDelta=$%.4f",
            ticker, signal.side, signal.score, signal.momentum_pct,
            signal.rsi, signal.vol_ratio, window_delta,
        )

        if signal.side == "SKIP":
            return TradeOutcome(
                market_id=market.market_id, question=market.question,
                decision="skip", confidence=signal.score,
                risk_plan=None, receipt=None, skipped=True,
                skip_reason=f"no_signal: {signal.skip_reason}",
            )

        decision   = "buy" if signal.side == "YES" else "sell"
        confidence = BACKTEST_WIN_RATE   # validated win rate for Kelly sizing
        quant_edge = BACKTEST_EDGE

        # ── AI secondary confirmation (marginal signals only) ──────────────────
        # High-confidence signals (score >= 0.65) trade immediately without AI.
        # Marginal signals (0.50–0.65) get a single fast AI call for confirmation.
        if signal.score < 0.65 and self.orchestrator.claude.available:
            try:
                ai_prompt = (
                    f"Counter-momentum signal fired for {ticker}.\n"
                    f"Side={signal.side} | Score={signal.score:.2f} | "
                    f"Momentum={signal.momentum_pct:+.3f}% | RSI={signal.rsi:.1f} | "
                    f"VolRatio={signal.vol_ratio:.2f}\n"
                    f"This is a marginal signal (score 0.50–0.65). "
                    f"Is this a STRONG, MODERATE, or WEAK setup?\n"
                    f"STRONG: score += 0.08 | MODERATE: unchanged | WEAK: score -= 0.10\n"
                    f"Output exactly one word: STRONG, MODERATE, or WEAK."
                )
                import threading
                ai_result: list[str] = []
                def _ai_call() -> None:
                    try:
                        resp = self.orchestrator.claude.call(
                            "You are a quant analyst for Polymarket 5-min binary markets. "
                            "The validated strategy is counter-momentum mean reversion with 55.9% win rate. "
                            "Assess marginal signals honestly.",
                            ai_prompt,
                        )
                        ai_result.append(resp.strip().split()[0].upper())
                    except Exception:
                        pass
                t = threading.Thread(target=_ai_call, daemon=True)
                t.start()
                t.join(timeout=5.0)   # max 5s — never block the cycle
                verdict = ai_result[0] if ai_result else "MODERATE"
                if verdict == "STRONG":
                    signal = SignalResult(
                        asset=signal.asset, side=signal.side,
                        score=min(signal.score + 0.08, 0.95),
                        momentum_pct=signal.momentum_pct, rsi=signal.rsi,
                        vol_ratio=signal.vol_ratio, skip_reason="",
                    )
                    self.last_signals[ticker] = signal
                    LOGGER.info("[AI] %s signal STRENGTHENED → score=%.2f", ticker, signal.score)
                elif verdict == "WEAK":
                    # Weak AI verdict on marginal signal → skip
                    LOGGER.info("[AI] %s signal WEAKENED → skip", ticker)
                    return TradeOutcome(
                        market_id=market.market_id, question=market.question,
                        decision="skip", confidence=signal.score,
                        risk_plan=None, receipt=None, skipped=True,
                        skip_reason="AI secondary: WEAK — marginal signal rejected",
                    )
                else:
                    LOGGER.info("[AI] %s MODERATE — proceeding with deterministic score=%.2f", ticker, signal.score)
            except Exception:
                LOGGER.debug("[AI] Secondary confirmation skipped (error) — using deterministic signal")

        # Determine entry price (tries orderbook in all modes)
        entry_price = 0.50
        try:
            ob = self.client.get_orderbook(market.market_id)
            if ob.best_bid > 0 and ob.best_ask > 0:
                snipe = self._snipe_score(ob.best_ask, confidence)
                if snipe >= self.settings.snipe_min_edge:
                    entry_price = round(ob.best_ask + 0.01, 4)
                    LOGGER.info(
                        "SNIPE entry | market=%s snipe_score=%.4f ask=%.4f entry=%.4f",
                        market.market_id, snipe, ob.best_ask, entry_price,
                    )
                else:
                    entry_price = (ob.best_bid + ob.best_ask) / 2.0
        except Exception:
            LOGGER.warning("Orderbook unavailable for %s — using default entry_price=0.50", market.market_id)

        request = OrderRequest(
            market_id=market.market_id,
            side=decision.upper(),
            entry_price=entry_price,
            win_rate=confidence,
            reward_risk_ratio=2.0,
            edge=quant_edge,
            price_to_beat=ptb_info.price_to_beat,
        )
        risk_plan = self.order_manager.build_order_plan(request)

        if risk_plan.position_size <= 0:
            return TradeOutcome(
                market_id=market.market_id,
                question=market.question,
                decision=decision,
                confidence=confidence,
                risk_plan=risk_plan,
                receipt=None,
                skipped=True,
                skip_reason="Risk plan returned zero position size — skipping.",
            )

        # Portfolio-level gate: check tracker limits before placing order
        can_open, gate_reason = self.tracker.can_open(risk_plan.notional_size)
        if not can_open:
            return TradeOutcome(
                market_id=market.market_id,
                question=market.question,
                decision=decision,
                confidence=confidence,
                risk_plan=risk_plan,
                receipt=None,
                skipped=True,
                skip_reason=f"Position tracker blocked: {gate_reason}",
            )

        # Resolve real CLOB token ID for live orders (YES/NO token changes every 5 min)
        clob_token_id = market.market_id  # synthetic fallback (safe for paper)
        if not self.settings.paper_trading:
            tids = self._real_token_ids.get(ticker)
            if tids:
                clob_token_id = tids[0] if decision == "buy" else tids[1]
                LOGGER.info("[LiveOrder] %s using real token_id=%s...", ticker, clob_token_id[:16])
            else:
                LOGGER.warning("[LiveOrder] %s — no real token_id cached, using synthetic (will fail)", ticker)

        receipt = self._submit_order(
            market_id=clob_token_id,
            side=decision.upper(),
            price=entry_price,
            size=risk_plan.position_size,
        )

        # Register in tracker if order was placed
        if receipt is not None:
            self.tracker.open_position(
                symbol=market.market_id,
                source="polymarket",
                side=decision.upper(),
                entry_price=entry_price,
                size=risk_plan.position_size,
                stop_loss=risk_plan.stop_loss_price,
                take_profit=entry_price * (1 + self.settings.default_take_profit_pct),
                order_id=receipt.order_id,
            )
            self._placed_epochs[ticker] = ptb_info.epoch_start_ts

            bet_size    = risk_plan.notional_size
            edge_pct    = quant_edge * 100
            ptb_display = f"${ptb_info.price_to_beat:,.2f}" if ptb_info.price_to_beat > 0 else "N/A"
            LOGGER.info(
                "=== 5-MIN CYCLE COMPLETE === Bankroll: $%.2f | Tier: %s | "
                "Bet: $%.2f | Side: %s | Score: %.2f | Mom: %.3f%% | Edge: %.1f%% | PTB: %s",
                current_balance, tier.label.capitalize(), bet_size, signal.side,
                signal.score, signal.momentum_pct, edge_pct, ptb_display,
            )

            tg = get_telegram_notifier()
            if tg:
                from utils.telegram_reporter import build_trade_alert
                tg.send_message(build_trade_alert(
                    asset=ticker,
                    signal=signal.side,
                    momentum_pct=signal.momentum_pct,
                    score=signal.score,
                    position_size=bet_size,
                    bankroll=current_balance,
                    entry_price=entry_price,
                    ptb_display=ptb_display,
                    paper=self.settings.paper_trading,
                ))

        return TradeOutcome(
            market_id=market.market_id,
            question=market.question,
            decision=decision,
            confidence=confidence,
            risk_plan=risk_plan,
            receipt=receipt,
            skipped=False,
            skip_reason="",
        )

    # ------------------------------------------------------------------
    # Order submission
    # ------------------------------------------------------------------

    def _submit_order(
        self,
        market_id: str,
        side: str,
        price: float,
        size: float,
    ) -> OrderReceipt | None:
        if self.settings.paper_trading:
            LOGGER.info(
                "[PAPER] Would place %s order | market=%s price=%.4f size=%.6f",
                side,
                market_id,
                price,
                size,
            )
            return OrderReceipt(
                order_id="paper-" + market_id[:8],
                status="paper",
                token_id=market_id,
                price=price,
                size=size,
                side=side,
            )

        clob_side = BUY if side == "BUY" else SELL
        try:
            return self.client.place_limit_order(
                token_id=market_id,
                price=price,
                size=size,
                side=clob_side,
            )
        except Exception:
            LOGGER.exception(
                "Order submission failed | market=%s side=%s price=%.4f size=%.6f",
                market_id,
                side,
                price,
                size,
            )
            return None

    def _check_stalled_positions(self) -> None:
        """Force-exit BUY positions that are underwater and have stalled beyond the threshold."""
        open_pos = self.tracker.open_positions()
        if not open_pos:
            return
        current_prices: dict[str, float] = {}
        for pos in open_pos:
            if pos.symbol not in current_prices:
                try:
                    ob = self.client.get_orderbook(pos.symbol)
                    if ob.best_bid > 0:
                        current_prices[pos.symbol] = ob.best_bid
                except Exception:
                    pass
        stalled = self.tracker.get_stalled_positions(
            stall_seconds=self.settings.stall_exit_seconds,
            current_prices=current_prices,
        )
        for pos in stalled:
            exit_price = current_prices.get(pos.symbol, pos.entry_price)
            LOGGER.warning(
                "Stall exit | id=%s symbol=%s entry=%.4f bid=%.4f",
                pos.position_id, pos.symbol, pos.entry_price, exit_price,
            )
            self._submit_order(market_id=pos.symbol, side="SELL", price=exit_price, size=pos.size)
            self.tracker.close_position(pos.position_id, exit_price, reason="stall_exit")

    # ------------------------------------------------------------------
    # Public entry point
    # ------------------------------------------------------------------

    def settle_and_record(self, symbol: str, is_above_ptb: bool) -> None:
        """Settle expired binary positions and record win/loss for loss cluster tracking."""
        open_before = {
            p.position_id: p
            for p in self.tracker.open_positions()
            if p.symbol == symbol
        }
        self.tracker.settle_expired_binaries(symbol, is_above_ptb)
        for pos in open_before.values():
            won = (pos.side == "BUY" and is_above_ptb) or (pos.side == "SELL" and not is_above_ptb)
            pnl = pos.size * (1.0 - pos.entry_price) if won else pos.size * pos.entry_price
            self._risk_mgr.record_result(won=won, pnl=pnl)
            LOGGER.info(
                "[SETTLEMENT] %s %s | won=%s pnl=%.4f | is_above_ptb=%s",
                pos.side, symbol, won, pnl, is_above_ptb,
            )

    def run_single_cycle(self, top_n: int = 3) -> list[TradeOutcome]:
        """Run one complete analysis-and-execution cycle.

        Returns one TradeOutcome per selected market.
        """
        ok, pause_reason = self._risk_mgr.can_trade()
        if not ok:
            LOGGER.warning("[CYCLE SKIP] %s", pause_reason)
            tg = get_telegram_notifier()
            if tg:
                from utils.telegram_reporter import (
                    build_loss_cluster_alert, build_daily_drawdown_alert,
                )
                from utils.risk_manager import LOSS_CLUSTER_PAUSE_SECONDS, HARD_DAILY_DRAWDOWN
                balance = self._risk_mgr._balance
                if "LOSS CLUSTER" in pause_reason or "consecutive" in pause_reason.lower():
                    tg.send_message(build_loss_cluster_alert(
                        streak=3,
                        pause_minutes=LOSS_CLUSTER_PAUSE_SECONDS // 60,
                        bankroll=balance,
                    ))
                elif "DRAWDOWN" in pause_reason:
                    import re as _re
                    m = _re.search(r"([\d.]+)%", pause_reason)
                    dd = float(m.group(1)) if m else HARD_DAILY_DRAWDOWN * 100
                    tg.send_message(build_daily_drawdown_alert(
                        dd_pct=dd,
                        limit_pct=HARD_DAILY_DRAWDOWN * 100,
                        bankroll=balance,
                    ))
            return []

        self._ensure_connected()
        self._check_stalled_positions()
        markets = self._select_markets(top_n=top_n)

        if not markets:
            LOGGER.warning("No markets available — cycle skipped.")
            return []

        outcomes: list[TradeOutcome] = []
        for market in markets:
            try:
                outcome = self._analyze_market(market)
                outcomes.append(outcome)
                if outcome.skipped:
                    LOGGER.info(
                        "Market skipped | id=%s reason=%s",
                        market.market_id,
                        outcome.skip_reason,
                    )
                else:
                    LOGGER.info(
                        "Trade outcome | id=%s decision=%s confidence=%.2f order=%s",
                        market.market_id,
                        outcome.decision,
                        outcome.confidence,
                        outcome.receipt.order_id if outcome.receipt else "none",
                    )
            except Exception:
                LOGGER.exception("Unexpected error analyzing market_id=%s", market.market_id)

        return outcomes

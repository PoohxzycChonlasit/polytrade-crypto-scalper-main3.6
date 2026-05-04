from __future__ import annotations

import logging
import time
import json
from dataclasses import dataclass, asdict
from datetime import datetime
from pathlib import Path

from config.settings import Settings, get_settings
from polymarket.arbitrage import ArbitrageOpportunity, ArbitrageScanner
from polymarket.client import BUY, SELL, OrderReceipt, PolymarketClient
from polymarket.gamma_fetcher import GammaFetcher, GammaMarket
from polymarket.order_manager import OrderRequest, PolymarketOrderManager
from polymarket.signal import BACKTEST_WIN_RATE, SignalResult, compute_realtime_signal
from polymarket.virtual_ptb import VirtualPriceToBeatTracker
from polymarket.quant_indicators import get_quant_feed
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


@dataclass(slots=True)
class MarketDisplayMetrics:
    ticker: str
    outcome: str
    token_id: str
    bid: float = 0.0
    ask: float = 0.0
    spread: float = 0.0
    snipe_score: float = 0.0
    edge_pct: float = 0.0
    has_orderbook: bool = False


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
        # Last cycle signal per ticker — read by main.py for CSV logging
        self.last_signals: dict[str, SignalResult] = {}
        # Loss cluster pause tracker
        self._risk_mgr = RiskManager(initial_balance=self.settings.account_balance or 8.89)
        # Real CLOB token IDs per ticker: ticker → (yes_token_id, no_token_id)
        # Refreshed each cycle in _select_markets(); empty = use synthetic fallback
        self._real_token_ids: dict[str, tuple[str, str]] = {}
        self._arb_scanner = ArbitrageScanner(
            self.client,
            min_net_edge=self.settings.arb_min_net_edge,
            min_profit_usdc=self.settings.arb_min_profit_usdc,
            fee_buffer=self.settings.arb_fee_buffer,
            slippage_buffer=self.settings.arb_slippage_buffer,
            max_leg_spread=self.settings.arb_max_leg_spread,
        )
        # v3.1: Balance guard pause flag
        self._paused_insufficient_funds = False
        self._last_verified_balance: float = 0.0
        # v3.1: Panic sell cooldown (epoch_ts → skip next round)
        self._panic_sold_epochs: dict[str, int] = {}
        # v3.1: Partial TP tracking (position_id → already took partial)
        self._partial_tp_taken: set[str] = set()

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
            if self.settings.paper_trading:
                LOGGER.info("Paper trading mode: using configured balance for simulation.")
                real_balance = self.settings.account_balance
            else:
                real_balance = self.client.get_usdc_balance()

            self._apply_balance(real_balance)
            LOGGER.info("Bankroll fetched: $%.4f", real_balance)
            if real_balance == 0:
                LOGGER.warning("Wallet Balance is $0.00. Orders will be skipped.")
            self._connected = True
        except Exception:
            LOGGER.exception("Failed to connect to Polymarket CLOB. Using Default Bankroll.")
            self._connected = False

    def _apply_balance(self, balance: float) -> None:
        """Propagate a fresh balance to all sub-components and log tier info."""
        self.settings.account_balance = balance
        self.tracker.account_balance = balance
        self.order_manager.account_balance = balance
        self._risk_mgr.set_balance(balance)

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
        """Return active Polymarket Crypto 5M markets (Coinbase price feed).

        Also refreshes self._real_token_ids so live orders use correct CLOB token IDs.
        """
        # Only BTC is active — other tickers kept here for future re-enabling
        crypto_tickers = {
            "BTC":  "BTC/USD",
            # "ETH":  "ETH/USD",
            # "SOL":  "SOL/USD",
            # "XRP":  "XRP/USD",
            # "DOGE": "DOGE/USD",
            # "HYPE": "HYPE/USD",
            # "BNB":  "BNB/USD",
        }
        self._refresh_token_ids(crypto_tickers.keys())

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

    def _refresh_token_ids(self, tickers: object) -> None:
        for raw_ticker in tickers:
            ticker = str(raw_ticker).upper()
            try:
                active = self.gamma.get_current_5min_market(ticker)
                if active and active.yes_token_id and active.no_token_id:
                    self._real_token_ids[ticker] = (active.yes_token_id, active.no_token_id)
                    LOGGER.debug(
                        "[TokenID] %s YES=%s... NO=%s...",
                        ticker, active.yes_token_id[:12], active.no_token_id[:12],
                    )
                    continue

                exact = self.gamma.get_exact_5min_ptb(ticker)
                if exact and exact.yes_token_id and exact.no_token_id:
                    self._real_token_ids[ticker] = (exact.yes_token_id, exact.no_token_id)
                    LOGGER.debug(
                        "[TokenID] %s fallback YES=%s... NO=%s...",
                        ticker, exact.yes_token_id[:12], exact.no_token_id[:12],
                    )
            except Exception as exc:
                LOGGER.warning("[TokenID] Failed to fetch token IDs for %s: %s", ticker, exc)

    def _snipe_score(self, best_ask: float, model_implied_prob: float) -> float:
        """Relative edge of model vs best ask. Positive = contract is underpriced."""
        if best_ask <= 0:
            return 0.0
        return (model_implied_prob - best_ask) / best_ask

    def get_market_display_metrics(
        self,
        ticker: str,
        outcome: str = "YES",
        confidence: float = 0.0,
    ) -> MarketDisplayMetrics:
        """Return live CLOB orderbook metrics for the outcome shown in the terminal."""
        ticker = ticker.upper()
        outcome = "NO" if outcome.upper() == "NO" else "YES"
        token_ids = self._real_token_ids.get(ticker)
        if not token_ids:
            self._refresh_token_ids((ticker,))
            token_ids = self._real_token_ids.get(ticker)
        if not token_ids:
            return MarketDisplayMetrics(ticker=ticker, outcome=outcome, token_id="")

        token_id = token_ids[0] if outcome == "YES" else token_ids[1]
        metrics = MarketDisplayMetrics(ticker=ticker, outcome=outcome, token_id=token_id)
        try:
            ob = self.client.get_orderbook(token_id)
            metrics.bid = ob.best_bid
            metrics.ask = ob.best_ask
            metrics.spread = ob.spread
            metrics.has_orderbook = ob.best_bid > 0 or ob.best_ask > 0
            if confidence > 0 and ob.best_ask > 0:
                metrics.edge_pct = confidence - ob.best_ask
                metrics.snipe_score = self._snipe_score(ob.best_ask, confidence)
        except:
            pass
        return metrics

    def get_arbitrage_opportunity(self, ticker: str) -> ArbitrageOpportunity:
        ticker = ticker.upper()
        token_ids = self._real_token_ids.get(ticker)
        if not token_ids:
            self._refresh_token_ids((ticker,))
            token_ids = self._real_token_ids.get(ticker)
        if not token_ids:
            return ArbitrageOpportunity(ticker=ticker, reason="missing_token_ids")

        try:
            return self._arb_scanner.scan(ticker, token_ids[0], token_ids[1])
        except Exception as exc:
            LOGGER.warning("[ARB] %s scan failed: %s", ticker, exc)
            return ArbitrageOpportunity(ticker=ticker, reason=f"scan_failed: {exc}")

    # ------------------------------------------------------------------
    # Per-market analysis → order decision
    # ------------------------------------------------------------------

    def _analyze_market(self, market: GammaMarket) -> TradeOutcome:
        ticker   = market.market_id.replace("pm-5m-", "").upper()
        ptb_info = self.ptb_tracker.get_market_ptb(ticker)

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

        current_balance = self.settings.account_balance
        tier = get_bankroll_tier(current_balance)

        # ── 1. Orderbook snapshot (entry price + imbalance for signal) ──────────────
        entry_price = 0.50
        imbalance   = 0.0
        ob_spread   = 0.0
        try:
            token_ids = self._real_token_ids.get(ticker)
            ob_token_id = token_ids[0] if token_ids else market.market_id
            ob = self.client.get_orderbook(ob_token_id)
            if ob.best_bid > 0 and ob.best_ask > 0:
                total_size = ob.bid_size + ob.ask_size
                if total_size > 0:
                    imbalance = (ob.bid_size - ob.ask_size) / total_size
                ob_spread = ob.best_ask + (1.0 - ob.best_bid) - 1.0  # YES_ask + NO_ask - 1
                snipe = self._snipe_score(ob.best_ask, BACKTEST_WIN_RATE)
                if snipe >= self.settings.snipe_min_edge:
                    entry_price = round(ob.best_ask + 0.01, 4)
                else:
                    entry_price = (ob.best_bid + ob.best_ask) / 2.0
        except Exception:
            LOGGER.warning("[OB] Unavailable for %s — using default entry_price=0.50", market.market_id)

        # ── 2. Counter-momentum signal (validated strategy) ───────────────────
        signal: SignalResult = compute_realtime_signal(ticker, imbalance=imbalance)
        self.last_signals[ticker] = signal
        window_delta = ptb_info.current_price - ptb_info.price_to_beat

        LOGGER.info(
            "[Signal] %s side=%s score=%.2f strategy=%s mom=%.3f%% rsi=%.1f vol=%.2f imb=%.3f | WinDelta=$%.4f",
            ticker, signal.side, signal.score, signal.strategy.upper(), signal.momentum_pct,
            signal.rsi, signal.vol_ratio, imbalance, window_delta,
        )

        quant_data = get_quant_feed().get_quant_data(ticker)
        LOGGER.info(
            "[Quant] %s OI=%.2f L/S=%.2f (L:%.1f%% S:%.1f%%)",
            ticker, quant_data.get("open_interest", 0.0),
            quant_data.get("long_short_ratio", 0.0),
            quant_data.get("ls_long_pct", 0.0) * 100,
            quant_data.get("ls_short_pct", 0.0) * 100
        )

        decision = "buy" if signal.side == "YES" else "sell" if signal.side == "NO" else "skip"

        # ── 3. Win probability / Confidence ───────────────────────────────────
        momentum_norm = min(abs(signal.momentum_pct) / self.settings.strategy_mom_upper, 1.0)
        price_anchor  = max(0.0, 1.0 - abs(entry_price - 0.50) / 0.50)
        micro_prob = 0.50 + (
            0.45 * abs(imbalance) + 0.30 * momentum_norm + 0.25 * price_anchor
        ) * 0.35
        confidence = max(BACKTEST_WIN_RATE, min(micro_prob, 0.75))
        quant_edge = confidence - 0.50

        # ======================================================================
        # 4. SKIP GUARDS (Dashboard will show signal/conf even if skipped)
        # ======================================================================

        # Single Bet Per Window Guard
        if self._placed_epochs.get(ticker) == ptb_info.epoch_start_ts:
            LOGGER.info("[SKIP] %s already placed a bet for epoch %s", ticker, ptb_info.epoch_start_ts)
            return TradeOutcome(
                market_id=market.market_id, question=market.question, decision="skip",
                confidence=confidence, risk_plan=None, receipt=None, skipped=True,
                skip_reason=f"Max 1 trade per window (already placed for epoch {ptb_info.epoch_start_ts})"
            )

        # v3.2: Entry Timing Gate
        if ptb_info.seconds_remaining < self.settings.entry_min_seconds_remaining:
            LOGGER.info(
                "[ENTRY_TIMING] %s SKIP — only %ds remaining < %ds minimum",
                ticker, ptb_info.seconds_remaining, self.settings.entry_min_seconds_remaining,
            )
            return TradeOutcome(
                market_id=market.market_id, question=market.question, decision="skip",
                confidence=confidence, risk_plan=None, receipt=None, skipped=True,
                skip_reason=f"Entry timing: {ptb_info.seconds_remaining}s < {self.settings.entry_min_seconds_remaining}s min",
            )

        # v3.2: Panic Sell Cooldown
        if self._panic_sold_epochs.get(ticker) == ptb_info.epoch_start_ts:
            LOGGER.info("[PANIC_COOLDOWN] %s SKIP — panic sold in this epoch", ticker)
            return TradeOutcome(
                market_id=market.market_id, question=market.question, decision="skip",
                confidence=confidence, risk_plan=None, receipt=None, skipped=True,
                skip_reason=f"Panic sell cooldown (epoch {ptb_info.epoch_start_ts})",
            )

        # Floor guard
        if current_balance < FLOOR_BALANCE:
            LOGGER.warning(
                "[FLOOR BREACH] Skipping market %s — balance $%.2f < floor $%.2f",
                market.market_id, current_balance, FLOOR_BALANCE,
            )
            return TradeOutcome(
                market_id=market.market_id, question=market.question,
                decision="skip", confidence=confidence,
                risk_plan=None, receipt=None, skipped=True,
                skip_reason=f"Floor breach: balance ${current_balance:.2f} < floor ${FLOOR_BALANCE:.2f}",
            )

        # Wide Spread Guard
        if ob_spread > 0.10:
            LOGGER.info("[OB] %s spread=%.3f > 10c — skip (wide market)", ticker, ob_spread)
            return TradeOutcome(
                market_id=market.market_id, question=market.question,
                decision="skip", confidence=confidence,
                risk_plan=None, receipt=None, skipped=True,
                skip_reason=f"ob_spread={ob_spread:.3f}>0.10",
            )

        if signal.side == "SKIP":
            return TradeOutcome(
                market_id=market.market_id, question=market.question,
                decision="skip", confidence=confidence,
                risk_plan=None, receipt=None, skipped=True,
                skip_reason=f"no_signal: {signal.skip_reason}",
            )

        # ── v3.4: Sniper Strategy Max Price Guard ─────────────────────────────
        if signal.strategy == "sniper" and entry_price > self.settings.sniper_max_entry_price:
            return TradeOutcome(
                market_id=market.market_id, question=market.question,
                decision="skip", confidence=confidence,
                risk_plan=None, receipt=None, skipped=True,
                skip_reason=f"Sniper max entry price exceeded: {entry_price:.4f} > {self.settings.sniper_max_entry_price}",
            )

        # ── Win probability via microstructure formula ────────────────────────
        # WinProb = 0.50 + (0.45×imbalance + 0.30×momentum_norm + 0.25×price_anchor) × 0.35
        momentum_norm = min(abs(signal.momentum_pct) / self.settings.strategy_mom_upper, 1.0)
        price_anchor  = max(0.0, 1.0 - abs(entry_price - 0.50) / 0.50)
        micro_prob = 0.50 + (
            0.45 * abs(imbalance) + 0.30 * momentum_norm + 0.25 * price_anchor
        ) * 0.35
        confidence = max(BACKTEST_WIN_RATE, min(micro_prob, 0.75))
        quant_edge = confidence - 0.50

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

        # v3.2: Minimum Shares Guard — Polymarket requires ≥5 shares to sell
        if risk_plan.position_size < self.settings.min_shares_per_order:
            LOGGER.info(
                "[MIN_SHARES] %s SKIP — size=%.1f < min=%d shares",
                ticker, risk_plan.position_size, self.settings.min_shares_per_order,
            )
            return TradeOutcome(
                market_id=market.market_id, question=market.question,
                decision=decision, confidence=confidence,
                risk_plan=risk_plan, receipt=None, skipped=True,
                skip_reason=f"Min shares: {risk_plan.position_size:.1f} < {self.settings.min_shares_per_order}",
            )

        # v3.2: Enhanced Decision Summary Log
        LOGGER.info(
            "[DECISION] %s %s | score=%.2f mom=%.3f%% delta=$%.2f entry=%.4f "
            "shares=%.1f cost=$%.4f tp=%.1f%%/%.1f%% | reason=counter_momentum",
            ticker, signal.side, signal.score, signal.momentum_pct,
            window_delta, entry_price,
            risk_plan.position_size, risk_plan.notional_size,
            self.settings.tp_partial_pct * 100, self.settings.tp_full_pct * 100,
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

        # v3.1: Balance Guard — verify funds before every order
        if not self._verify_balance_for_order(risk_plan.notional_size, ticker):
            return TradeOutcome(
                market_id=market.market_id, question=market.question,
                decision=decision, confidence=confidence,
                risk_plan=risk_plan, receipt=None, skipped=True,
                skip_reason="BALANCE_GUARD: insufficient funds for order",
            )

        receipt = self._submit_order(
            market_id=clob_token_id,
            side=decision.upper(),
            price=entry_price,
            size=risk_plan.position_size,
            tier_label=tier.label,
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
                metadata={"strategy": signal.strategy},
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
    # v3.1: Pre-Trade Balance Guard
    # ------------------------------------------------------------------

    def _verify_balance_for_order(self, cost_needed: float, ticker: str) -> bool:
        """Check that we have sufficient funds before placing an order.
        Polymarket has auto-claim — balance can change mid-cycle.
        Returns True if balance is sufficient.
        """
        if self.settings.paper_trading:
            return True  # Paper mode: always allow

        try:
            live_balance = self.client.get_usdc_balance()
            self._last_verified_balance = live_balance
            self._apply_balance(live_balance)
        except Exception as e:
            LOGGER.warning("[BALANCE_GUARD] Failed to fetch live balance: %s — using cached", e)
            live_balance = self._last_verified_balance or self.settings.account_balance

        if live_balance < cost_needed:
            self._paused_insufficient_funds = True
            LOGGER.warning(
                "[BALANCE_GUARD] %s BLOCKED — balance $%.2f < cost $%.2f | AUTO PAUSE",
                ticker, live_balance, cost_needed,
            )
            tg = get_telegram_notifier()
            if tg:
                tg.send_message(
                    f"⚠️ *BALANCE GUARD*\n"
                    f"Blocked order for {ticker}\n"
                    f"Balance: ${live_balance:.2f}\n"
                    f"Required: ${cost_needed:.2f}\n"
                    f"Bot PAUSED until balance is sufficient"
                )
            return False

        self._paused_insufficient_funds = False
        LOGGER.info("[BALANCE_GUARD] %s OK — balance $%.2f >= cost $%.2f", ticker, live_balance, cost_needed)
        return True

    # ------------------------------------------------------------------
    # v3.1: Dynamic Panic Sell
    # ------------------------------------------------------------------

    def panic_sell_check(self, countdown: int) -> None:
        """Called every second from main.py realtime loop.

        Trigger window: countdown <= 20s AND position is LOSING.

        v3.3 Slippage Guard:
          Before executing a market sell we measure the cost of hitting the bid:
            slippage = fair_value - best_bid   (fair_value = mid of bid+ask)
          If slippage > panic_sell_max_slippage → skip the sell and hold to settlement.
          Rationale: thin Polymarket orderbooks can have 10–20c spreads near expiry.
          Selling into that spread guarantees a worse outcome than letting the binary expire.
        """
        if countdown > 20:
            return

        open_pos = self.tracker.open_positions()
        if not open_pos:
            return

        delta_threshold = self.settings.panic_sell_delta_threshold
        max_slippage    = self.settings.panic_sell_max_slippage

        for pos in open_pos:
            ticker = pos.symbol.replace("pm-5m-", "").upper()
            try:
                state = self.ptb_tracker.get_state(ticker)
            except Exception:
                continue

            is_winning = (
                (pos.side == "BUY" and state.is_above_ptb) or
                (pos.side == "SELL" and not state.is_above_ptb)
            )

            if is_winning:
                LOGGER.debug("[PANIC_SELL] %s winning — hold for settlement", ticker)
                continue

            window_delta = abs(state.current_price - state.price_to_beat)
            delta_weak   = window_delta < delta_threshold

            if not (delta_weak or countdown <= 10):
                continue

            # ── Slippage Guard ────────────────────────────────────────────────
            # Fetch the orderbook to measure the real cost of an immediate sell.
            exit_price = 0.01
            fair_value = 0.01
            ob_ok      = False
            try:
                ob = self.client.get_orderbook(pos.symbol)
                if ob.best_bid > 0 and ob.best_ask > 0:
                    exit_price = ob.best_bid
                    fair_value = (ob.best_bid + ob.best_ask) / 2.0
                    ob_ok      = True
                elif ob.best_bid > 0:
                    exit_price = ob.best_bid
                    fair_value = ob.best_bid
                    ob_ok      = True
            except Exception as exc:
                LOGGER.debug("[PANIC_SELL] %s orderbook unavailable: %s", ticker, exc)

            slippage = fair_value - exit_price  # cost of selling at bid vs mid

            if ob_ok and slippage > max_slippage:
                # Spread is too wide — selling now is worse than a losing settlement.
                # Hold to expiry and accept the binary outcome.
                LOGGER.warning(
                    "[PANIC_SELL] %s HOLD for settlement — slippage=%.3f > tolerance=%.3f "
                    "(bid=%.4f fair=%.4f countdown=%ds delta=$%.2f)",
                    ticker, slippage, max_slippage, exit_price, fair_value, countdown, window_delta,
                )
                tg = get_telegram_notifier()
                if tg:
                    tg.send_message(
                        f"⏳ *PANIC SELL BLOCKED — slippage too high*\n"
                        f"Asset: {ticker} | Countdown: {countdown}s\n"
                        f"Slippage: {slippage:.3f} > max {max_slippage:.3f}\n"
                        f"Holding to settlement (binary outcome)"
                    )
                continue  # do NOT sell — hold to expiry

            # Slippage is acceptable — proceed with exit
            LOGGER.warning(
                "[PANIC_SELL] %s %s EXITING | countdown=%ds delta=$%.2f "
                "bid=%.4f fair=%.4f slippage=%.3f",
                pos.side, ticker, countdown, window_delta, exit_price, fair_value, slippage,
            )

            self._submit_order(
                market_id=pos.symbol,
                side="SELL" if pos.side == "BUY" else "BUY",
                price=exit_price,
                size=pos.size,
            )
            self.tracker.close_position(pos.position_id, exit_price, reason="panic_sell")

            pnl = pos.size * abs(pos.entry_price - exit_price)
            self._risk_mgr.record_result(won=False, pnl=pnl)

            epoch_ts = int(time.time())
            epoch_ts = epoch_ts - (epoch_ts % 300)
            self._panic_sold_epochs[ticker] = epoch_ts

            tg = get_telegram_notifier()
            if tg:
                tg.send_message(
                    f"🚨 *PANIC SELL*\n"
                    f"Asset: {ticker} ({pos.side})\n"
                    f"Countdown: {countdown}s | Delta: ${window_delta:.2f}\n"
                    f"Exit: {exit_price:.4f} | Slippage: {slippage:.4f} (OK)\n"
                    f"Auto-pause: next round skipped"
                )

    # ------------------------------------------------------------------
    # v3.5: Dynamic Tiered & Quant-Adjusted Stop Loss
    # ------------------------------------------------------------------

    def check_stop_loss(self, countdown: int) -> None:
        """Called every second from main.py realtime loop.
        Checks open positions for SL conditions:
        - Base SL is set by Bankroll Tier (e.g. 70% to 90% unrealized loss).
        - If the live Quant L/S Ratio strongly contradicts the position, SL tightens by 10%.
        - Exits the position to prevent a 100% loss (salvage capital).
        """
        open_pos = self.tracker.open_positions()
        if not open_pos:
            return

        current_balance = self.settings.account_balance
        tier = get_bankroll_tier(current_balance)
        base_sl_pct = tier.stop_loss_pct if hasattr(tier, 'stop_loss_pct') else 0.80

        for pos in open_pos:
            ticker = pos.symbol.replace("pm-5m-", "").upper()
            try:
                state = self.ptb_tracker.get_state(ticker)
            except Exception:
                continue

            # Calculate unrealized loss
            is_winning = (
                (pos.side == "BUY" and state.is_above_ptb) or
                (pos.side == "SELL" and not state.is_above_ptb)
            )
            if is_winning:
                continue

            # Quant-adjusted SL
            active_sl_pct = base_sl_pct
            try:
                quant_data = get_quant_feed().get_quant_data(ticker)
                ls_ratio = quant_data.get("long_short_ratio", 1.0)
                if ls_ratio > 0.0:
                    if pos.side == "BUY" and ls_ratio < 0.85:
                        active_sl_pct -= 0.10
                        LOGGER.debug("[STOP_LOSS] %s Quant adjustment (LS=%.2f < 0.85). SL tightened to %.0f%%", ticker, ls_ratio, active_sl_pct * 100)
                    elif pos.side == "SELL" and ls_ratio > 1.15:
                        active_sl_pct -= 0.10
                        LOGGER.debug("[STOP_LOSS] %s Quant adjustment (LS=%.2f > 1.15). SL tightened to %.0f%%", ticker, ls_ratio, active_sl_pct * 100)
            except Exception as e:
                LOGGER.debug("[STOP_LOSS] Failed to get Quant feed for %s: %s", ticker, e)

            # Measure current liquidation price against orderbook
            try:
                ob = self.client.get_orderbook(pos.symbol)
                current_price = ob.best_bid if ob.best_bid > 0 else pos.entry_price
            except Exception:
                current_price = pos.entry_price

            if current_price <= 0.01:
                continue

            unrealized_loss_pct = (pos.entry_price - current_price) / max(pos.entry_price, 1e-8)

            if unrealized_loss_pct >= active_sl_pct:
                fair_value = (ob.best_bid + ob.best_ask) / 2.0 if (ob.best_bid > 0 and ob.best_ask > 0) else current_price
                slippage = fair_value - current_price
                max_slippage = self.settings.panic_sell_max_slippage

                if slippage > max_slippage:
                    LOGGER.debug(
                        "[STOP_LOSS] %s BLOCKED — slippage %.3f > %.3f (bid=%.4f, fair=%.4f)",
                        ticker, slippage, max_slippage, current_price, fair_value
                    )
                    continue

                LOGGER.warning(
                    "[STOP_LOSS] %s %s STOPPED OUT | loss=%.1f%% >= %.1f%% | exit=%.4f (entry=%.4f) | Tier=%s",
                    pos.side, ticker, unrealized_loss_pct * 100, active_sl_pct * 100, current_price, pos.entry_price, tier.label.upper()
                )

                self._submit_order(
                    market_id=pos.symbol,
                    side="SELL" if pos.side == "BUY" else "BUY",
                    price=current_price,
                    size=pos.size,
                )
                pnl = pos.size * (current_price - pos.entry_price)
                self.tracker.close_position(pos.position_id, current_price, reason="stop_loss")
                self._risk_mgr.record_result(won=False, pnl=abs(pnl))

                tg = get_telegram_notifier()
                if tg:
                    tg.send_message(
                        f"🛑 *STOP LOSS HIT*\n"
                        f"Asset: {ticker} ({pos.side})\n"
                        f"Loss: {unrealized_loss_pct*100:.1f}% (Limit: {active_sl_pct*100:.0f}%)\n"
                        f"Exit: {current_price:.4f} (Entry: {pos.entry_price:.4f})\n"
                        f"P&L: -${abs(pnl):.4f}"
                    )

    # ------------------------------------------------------------------
    # v3.1: Take Profit + Let Profit Run
    # ------------------------------------------------------------------

    def check_take_profit(self, countdown: int) -> None:
        """Called every second from main.py realtime loop.
        Checks open positions for TP conditions:
        - Partial TP (50% of position) at tp_partial_pct (default 5%)
        - Full TP at tp_full_pct (default 10%)
        - Let Profit Run: if profit > partial but delta strong + time > 60s, hold
        """
        open_pos = self.tracker.open_positions()
        if not open_pos:
            return

        tp_partial = self.settings.tp_partial_pct
        tp_full = self.settings.tp_full_pct

        for pos in open_pos:
            ticker = pos.symbol.replace("pm-5m-", "").upper()
            try:
                state = self.ptb_tracker.get_state(ticker)
            except Exception:
                continue

            # v3.2: Dynamic TP Adjust — boost TP when entry price was better than expected
            pos_tp_partial = tp_partial
            pos_tp_full = tp_full
            if self.settings.dynamic_tp_enabled and pos.entry_price < 0.50:
                # Price advantage: how much cheaper than fair value (0.50) we bought
                price_advantage = (0.50 - pos.entry_price) / 0.50
                boost = price_advantage * self.settings.dynamic_tp_boost_factor
                pos_tp_partial = tp_partial * (1.0 + boost)
                pos_tp_full = tp_full * (1.0 + boost)
                LOGGER.debug(
                    "[DYNAMIC_TP] %s entry=%.4f advantage=%.1f%% → partial=%.1f%% full=%.1f%%",
                    ticker, pos.entry_price, price_advantage * 100,
                    pos_tp_partial * 100, pos_tp_full * 100,
                )

            # Calculate unrealized profit percentage
            is_winning = (
                (pos.side == "BUY" and state.is_above_ptb) or
                (pos.side == "SELL" and not state.is_above_ptb)
            )
            if not is_winning:
                continue

            # Estimate current value: winning position trends toward 1.0
            # Use midpoint between entry and 1.0 based on delta strength
            window_delta = abs(state.current_price - state.price_to_beat)
            # Approximate current price from orderbook or estimate
            try:
                ob = self.client.get_orderbook(pos.symbol)
                current_price = ob.best_bid if ob.best_bid > 0 else pos.entry_price
            except Exception:
                current_price = pos.entry_price

            unrealized_pct = (current_price - pos.entry_price) / max(pos.entry_price, 1e-8)

            # v3.4: Sniper Strategy bias -> no partial TP, always let profit run
            if pos.metadata and pos.metadata.get("strategy") == "sniper":
                pos_tp_full = max(pos_tp_full, 0.85) # Aim for 85 cents
                pos_tp_partial = 1.0 # Disable partial TP

            # ── Synthetic Auto-Redeem (Early Exit) ───────────────────
            # Prevent capital from being locked in winning shares by selling at the Bid
            # just before market resolves, immediately freeing up bankroll.
            if countdown <= 30 and is_winning and current_price >= 0.90:
                LOGGER.info(
                    "[AUTO_REDEEM] %s Synthetic Redeem — countdown=%ds | forcing sell at %.4f to recycle capital",
                    ticker, countdown, current_price
                )
                self._submit_order(
                    market_id=pos.symbol,
                    side="SELL" if pos.side == "BUY" else "BUY",
                    price=current_price,
                    size=pos.size,
                )
                pnl = pos.size * (current_price - pos.entry_price)
                self.tracker.close_position(pos.position_id, current_price, reason="auto_redeem")
                self._risk_mgr.record_result(won=True, pnl=pnl)
                self._partial_tp_taken.discard(pos.position_id)

                tg = get_telegram_notifier()
                if tg:
                    tg.send_message(
                        f"♻️ *AUTO-REDEEM (EARLY EXIT)*\n"
                        f"Asset: {ticker}\n"
                        f"Action: Claimed at {current_price:.4f} (Recycled)\n"
                        f"P&L: +${pnl:.4f}"
                    )
                continue

            # ── Full TP ──────────────────────────────────────────────
            if unrealized_pct >= pos_tp_full:
                # Let Profit Run check: strong delta + enough time?
                if (self.settings.let_profit_run
                        and countdown > self.settings.let_profit_run_min_seconds
                        and window_delta > 10.0):
                    LOGGER.info(
                        "[LET_PROFIT_RUN] %s unrealized=%.1f%% delta=$%.2f time=%ds — holding",
                        ticker, unrealized_pct * 100, window_delta, countdown,
                    )
                    continue

                LOGGER.info(
                    "[TAKE_PROFIT] %s FULL TP — unrealized=%.1f%% >= %.1f%% | selling 100%%",
                    ticker, unrealized_pct * 100, pos_tp_full * 100,
                )
                self._submit_order(
                    market_id=pos.symbol,
                    side="SELL" if pos.side == "BUY" else "BUY",
                    price=current_price,
                    size=pos.size,
                )
                pnl = pos.size * (current_price - pos.entry_price)
                self.tracker.close_position(pos.position_id, current_price, reason="take_profit_full")
                self._risk_mgr.record_result(won=True, pnl=pnl)
                self._partial_tp_taken.discard(pos.position_id)

                tg = get_telegram_notifier()
                if tg:
                    tg.send_message(
                        f"💰 *TAKE PROFIT (FULL)*\n"
                        f"Asset: {ticker}\n"
                        f"Profit: {unrealized_pct*100:.1f}%\n"
                        f"P&L: +${pnl:.4f}"
                    )
                continue

            # ── Partial TP (sell 50%) ─────────────────────────────────
            if unrealized_pct >= pos_tp_partial and pos.position_id not in self._partial_tp_taken:
                half_size = pos.size / 2.0
                if half_size < 1.0:
                    continue  # Too small to split

                LOGGER.info(
                    "[TAKE_PROFIT] %s PARTIAL TP — unrealized=%.1f%% >= %.1f%% | selling 50%%",
                    ticker, unrealized_pct * 100, pos_tp_partial * 100,
                )
                self._submit_order(
                    market_id=pos.symbol,
                    side="SELL" if pos.side == "BUY" else "BUY",
                    price=current_price,
                    size=half_size,
                )
                self._partial_tp_taken.add(pos.position_id)

                tg = get_telegram_notifier()
                if tg:
                    tg.send_message(
                        f"💵 *TAKE PROFIT (PARTIAL 50%)*\n"
                        f"Asset: {ticker}\n"
                        f"Profit: {unrealized_pct*100:.1f}%\n"
                        f"Sold: {half_size:.2f} shares (holding rest)"
                    )

    # ------------------------------------------------------------------
    # Order submission
    # ------------------------------------------------------------------

    def _compute_limit_price(
        self,
        tier_label: str,
        ob_best_bid: float,
        ob_best_ask: float,
        side: str,
    ) -> float:
        """Compute a tier-appropriate limit price for ENTRY orders.

        Strategy:
          micro ($0-$10)        — BUY at best_ask - 0.002  (tight, every cent matters)
          small ($10-$100)      — BUY at best_ask - 0.001  (standard, quick fill OK)
          conservative ($100+)  — BUY at best_ask - 0.003  (patient, better fill)
          balanced ($1K+)       — BUY at best_bid + 0.005  (passive, wait for sellers)
          growth ($10K+)        — BUY at best_bid + 0.003  (large, avoid market impact)

        For SELL orders, logic is mirrored (try to get above best_bid).
        Falls back to mid-price if orderbook is empty.
        """
        mid = (ob_best_bid + ob_best_ask) / 2.0 if (ob_best_bid > 0 and ob_best_ask > 0) else 0.0
        if mid <= 0:
            return 0.0  # No orderbook — caller will use signal price as fallback

        # Tier-based offset config: {label: (buy_offset_from_ask, sell_offset_from_bid)}
        _TIER_OFFSETS: dict[str, tuple[float, float]] = {
            "micro":        (-0.002, +0.002),  # BUY 0.2¢ below ask | SELL 0.2¢ above bid
            "small":        (-0.001, +0.001),  # BUY 0.1¢ below ask | SELL 0.1¢ above bid
            "conservative": (-0.003, +0.003),  # BUY 0.3¢ below ask | SELL 0.3¢ above bid
            "balanced":     (-0.005, +0.005),  # BUY 0.5¢ below ask | SELL 0.5¢ above bid
            "growth":       (-0.003, +0.003),  # BUY passive        | SELL passive
        }
        buy_off, sell_off = _TIER_OFFSETS.get(tier_label, (-0.001, +0.001))

        if side == "BUY":
            raw = ob_best_ask + buy_off  # negative offset = undercut ask
        else:
            raw = ob_best_bid + sell_off  # positive offset = above bid

        # Clamp to valid binary range (0.01 – 0.99)
        price = round(max(0.01, min(0.99, raw)), 4)
        LOGGER.info(
            "[LIMIT_PRICE] tier=%s side=%s bid=%.4f ask=%.4f -> limit=%.4f",
            tier_label, side, ob_best_bid, ob_best_ask, price,
        )
        return price

    def _submit_order(
        self,
        market_id: str,
        side: str,
        price: float,
        size: float,
        tier_label: str = "micro",
    ) -> OrderReceipt | None:
        """Submit a limit order with tier-appropriate price offset.

        For paper trading: logs intent and returns a synthetic receipt.
        For live trading: fetches live orderbook and applies tier offset to get best fill.
        """
        # ── Tier-based live limit price calculation ──────────────────────────
        live_limit_price = price  # default: use signal price
        if not self.settings.paper_trading:
            try:
                ob = self.client.get_orderbook(market_id)
                if ob.best_bid > 0 or ob.best_ask > 0:
                    computed = self._compute_limit_price(
                        tier_label=tier_label,
                        ob_best_bid=ob.best_bid,
                        ob_best_ask=ob.best_ask,
                        side=side,
                    )
                    if computed > 0:
                        live_limit_price = computed
            except Exception as e:
                LOGGER.warning("[LIMIT_PRICE] Orderbook unavailable (%s) — using signal price %.4f", e, price)

        if self.settings.paper_trading:
            LOGGER.info(
                "[PAPER] Would place %s LIMIT order | market=%s tier=%s price=%.4f size=%.6f",
                side, market_id, tier_label, live_limit_price, size,
            )
            return OrderReceipt(
                order_id="paper-" + market_id[:8],
                status="paper",
                token_id=market_id,
                price=live_limit_price,
                size=size,
                side=side,
            )

        clob_side = BUY if side == "BUY" else SELL
        try:
            return self.client.place_limit_order(
                token_id=market_id,
                price=live_limit_price,
                size=size,
                side=clob_side,
            )
        except Exception:
            LOGGER.exception(
                "Order submission failed | market=%s side=%s price=%.4f size=%.6f",
                market_id, side, live_limit_price, size,
            )
            return None

    # ------------------------------------------------------------------
    # Auto-Redeem (claim settled winnings before each cycle)
    # ------------------------------------------------------------------

    def auto_redeem_cycle(self) -> float:
        """Check for any settled positions with unclaimed USDC and redeem them.

        Called at the start of every run_single_cycle() to ensure the bankroll
        always reflects the true available balance including pending winnings.

        Returns:
            total_redeemed (float): Total USDC claimed in this cycle.
        """
        if self.settings.paper_trading:
            # Paper mode: simulate a check without calling real API
            LOGGER.info("[AUTO_REDEEM] Paper mode — skipping real redeem check.")
            return 0.0

        total_redeemed = 0.0
        try:
            redeemable = self.client.get_redeemable_positions()
            if not redeemable:
                LOGGER.debug("[AUTO_REDEEM] No redeemable positions found.")
                return 0.0

            LOGGER.info("[AUTO_REDEEM] Found %d positions to redeem.", len(redeemable))

            for pos in redeemable:
                token_id = pos.get("token_id", "")
                size     = pos.get("size", 0.0)
                outcome  = pos.get("outcome", "?")

                if not token_id or size <= 0:
                    continue

                amount = self.client.redeem_position(token_id=token_id, size=size)
                if amount > 0:
                    total_redeemed += amount
                    LOGGER.info(
                        "[AUTO_REDEEM] Redeemed $%.4f | token=%s outcome=%s",
                        amount, token_id[:16], outcome,
                    )

            if total_redeemed > 0:
                # Update internal balance tracker with redeemed funds
                new_balance = self._risk_mgr._balance + total_redeemed
                self._apply_balance(new_balance)

                LOGGER.info(
                    "[AUTO_REDEEM] Total redeemed: $%.4f | New balance: $%.4f",
                    total_redeemed, new_balance,
                )

                # Notify via Telegram
                tg = get_telegram_notifier()
                if tg:
                    tg.send_message(
                        f"*Auto-Redeem*\n"
                        f"Claimed ${total_redeemed:.4f} from {len(redeemable)} settled position(s)\n"
                        f"New Bankroll: ${new_balance:.4f}"
                    )

        except Exception as e:
            LOGGER.warning("[AUTO_REDEEM] Cycle failed: %s", e)

        return total_redeemed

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
                except Exception as exc:
                    LOGGER.debug("[Stall] Orderbook fetch failed for %s: %s", pos.symbol, exc)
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
            
            # Send Telegram settlement alert
            tg = get_telegram_notifier()
            if tg:
                from utils.telegram_reporter import build_settlement_alert
                tg.send_message(build_settlement_alert(
                    asset=symbol,
                    won=won,
                    pnl=pnl,
                    bankroll=self._risk_mgr._balance,
                    paper=self.settings.paper_trading,
                ))

    def run_single_cycle(self, top_n: int = 3) -> list[TradeOutcome]:
        """Run one complete analysis-and-execution cycle.

        Returns one TradeOutcome per selected market.
        """
        # ── Auto-Redeem: claim any settled winnings before trading ───────────────────
        self.auto_redeem_cycle()

        # v3.1/3.2: Balance guard — auto pause and resume
        if self._paused_insufficient_funds:
            # Check if funds have been deposited/claimed to auto-resume
            try:
                live_balance = self.client.get_usdc_balance()
                if live_balance >= self.settings.bankroll_floor:
                    self._paused_insufficient_funds = False
                    LOGGER.info("[AUTO_RESUME] Balance recovered to $%.2f. Resuming trading.", live_balance)
                else:
                    LOGGER.warning("[CYCLE SKIP] BALANCE_GUARD: insufficient funds ($%.2f) — waiting for deposit/claim", live_balance)
                    return []
            except Exception:
                LOGGER.warning("[CYCLE SKIP] BALANCE_GUARD: insufficient funds — waiting for deposit/claim")
                return []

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

        self.update_dashboard_status(0)
        return outcomes

    def update_dashboard_status(self, countdown: int) -> None:
        """Write current bot state to runtime/bot_status.json for the API to consume."""
        try:
            status = {
                "timestamp": datetime.now().isoformat(),
                "account_balance": float(self.settings.account_balance),
                "open_positions": [asdict(p) for p in self.tracker.open_positions()],
                "is_paper_trading": self.settings.paper_trading,
                "current_countdown": countdown,
                "last_signals": {k: asdict(v) for k, v in self.last_signals.items()},
                "last_update": datetime.now().strftime("%H:%M:%S")
            }
            status_path = Path("runtime/bot_status.json")
            with open(status_path, "w") as f:
                json.dump(status, f, indent=2)
        except Exception as e:
            LOGGER.debug("[DASHBOARD] Failed to update status: %s", e)

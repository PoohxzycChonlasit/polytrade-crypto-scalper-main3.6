from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path

import pandas as pd

from ai_agents.data_agent import MarketSnapshot
from crypto_scalper.market_data import CryptoMarketDataFetcher
from config.settings import Settings, get_settings
from utils.claude_client import ClaudeAgentClient, get_claude_client, parse_bullet_list, parse_float
from utils.risk_manager import calculate_kelly_fraction, get_bankroll_tier
from polymarket.signal import BACKTEST_WIN_RATE, BACKTEST_EDGE


LOGGER = logging.getLogger(__name__)
_PROMPT_FILE = Path(__file__).resolve().parent / "prompts" / "quant_agent.md"


@dataclass(slots=True)
class QuantEvaluation:
    true_probability: float
    implied_probability: float
    expected_value: float
    edge: float
    kelly_fraction: float
    reward_risk_ratio: float
    confidence: float
    model_notes: list[str]


class QuantAgent:
    """Evaluate edge, expected value, and capped Kelly sizing.

    Deterministic features are computed first, then passed to Claude for
    probabilistic reasoning.  Falls back to deterministic output when the
    Claude API key is absent or the call fails.
    """

    def __init__(self, settings: Settings | None = None, claude: ClaudeAgentClient | None = None) -> None:
        self.settings = settings or get_settings()
        self.market_data_fetcher = CryptoMarketDataFetcher(settings=self.settings)
        self.claude = claude or get_claude_client(self.settings)
        self._system_prompt: str | None = None

    def _get_system_prompt(self) -> str:
        if self._system_prompt is None:
            self._system_prompt = _PROMPT_FILE.read_text(encoding="utf-8")
        return self._system_prompt

    def evaluate(
        self,
        true_probability: float,
        implied_probability: float,
        reward_risk_ratio: float,
        confidence: float,
        model_notes: list[str],
        current_balance: float = 0.0,
    ) -> QuantEvaluation:
        expected_value = (true_probability * reward_risk_ratio) - (1 - true_probability)
        edge = true_probability - implied_probability
        full_kelly = calculate_kelly_fraction(
            win_rate=true_probability,
            reward_risk_ratio=reward_risk_ratio,
        )

        # Apply tiered Kelly cap based on current bankroll
        if current_balance > 0:
            tier = get_bankroll_tier(current_balance)
            # Cap Kelly at tier's kelly_fraction * full_kelly, then also at tier max_risk_pct
            tiered_kelly = min(full_kelly * tier.kelly_fraction, tier.max_risk_pct)
            if tier.label == "micro":
                LOGGER.info(
                    "MICRO BANKROLL PROTECTION ACTIVE -- using conservative sizing "
                    "| balance=$%.2f tier=%s kelly=%.4f->%.4f (x%.2f cap)",
                    current_balance, tier.description, full_kelly, tiered_kelly, tier.kelly_fraction,
                )
            kelly_fraction = tiered_kelly
        else:
            kelly_fraction = full_kelly

        LOGGER.info(
            "Quant evaluation | ev=%.4f edge=%.4f kelly=%.4f balance=$%.2f",
            expected_value, edge, kelly_fraction, current_balance,
        )
        return QuantEvaluation(
            true_probability=true_probability,
            implied_probability=implied_probability,
            expected_value=expected_value,
            edge=edge,
            kelly_fraction=kelly_fraction,
            reward_risk_ratio=reward_risk_ratio,
            confidence=confidence,
            model_notes=model_notes,
        )

    def _build_user_message(
        self,
        snapshot: MarketSnapshot,
        features: pd.DataFrame,
        baseline: QuantEvaluation,
    ) -> str:
        latest = features.iloc[-1]
        vol = float(features["return"].tail(24).std(ddof=0))
        return (
            f"Symbol: {snapshot.symbol}\n"
            f"Exchange: {snapshot.source}\n"
            f"Last Price: {snapshot.last_price:.4f}\n"
            f"Bid: {snapshot.bid:.4f}  Ask: {snapshot.ask:.4f}\n"
            f"Spread Ratio: {snapshot.spread / snapshot.last_price:.6f}\n"
            f"Volume 24h: {snapshot.volume:.2f}\n"
            f"Data Quality: {snapshot.quality_flag}\n"
            f"Candles Available: {len(features)} (5m)\n\n"
            f"Technical Features:\n"
            f"  Realized Volatility (24 candles): {vol:.4f}\n"
            f"  EMA Fast (9): {latest['ema_fast']:.4f}\n"
            f"  EMA Slow (21): {latest['ema_slow']:.4f}\n"
            f"  EMA Spread (trend strength): {(latest['ema_fast'] / latest['ema_slow']) - 1:.4f}\n"
            f"  Volume Ratio (vs 20-bar mean): {latest['volume'] / latest['volume_mean']:.3f}\n\n"
            f"Deterministic Baseline (for reference):\n"
            f"  True Probability: {baseline.true_probability:.4f}\n"
            f"  Implied Probability: {baseline.implied_probability:.4f}\n"
            f"  Edge: {baseline.edge:.4f}\n"
            f"  Expected Value: {baseline.expected_value:.4f}\n"
            f"  Kelly Fraction: {baseline.kelly_fraction:.4f}\n"
            f"  Reward/Risk Ratio: {baseline.reward_risk_ratio:.2f}\n"
            f"  Confidence: {baseline.confidence:.2f}\n\n"
            "Review and refine this assessment. Apply probabilistic reasoning and Monte Carlo "
            "intuition. Output ONLY the required format — no extra prose."
        )

    def _parse_claude_response(self, text: str, baseline: QuantEvaluation) -> QuantEvaluation:
        true_prob = parse_float(text, "True Probability", baseline.true_probability)
        implied_prob = parse_float(text, "Implied Probability", baseline.implied_probability)
        ev = parse_float(text, "Expected Value", baseline.expected_value)
        edge = parse_float(text, "Edge", baseline.edge)
        kelly = parse_float(text, "Kelly Fraction", baseline.kelly_fraction)
        confidence = parse_float(text, "Confidence", baseline.confidence)
        notes = parse_bullet_list(text, "Model Notes") or baseline.model_notes
        notes.append("QuantAgent output refined by Claude.")
        return QuantEvaluation(
            true_probability=min(max(true_prob, 0.35), 0.75),
            implied_probability=min(max(implied_prob, 0.40), 0.60),
            expected_value=ev,
            edge=edge,
            kelly_fraction=max(kelly, 0.0),
            reward_risk_ratio=baseline.reward_risk_ratio,
            confidence=min(max(confidence, 0.10), 0.90),
            model_notes=notes,
        )

    def evaluate_snapshot(self, snapshot: MarketSnapshot, current_balance: float = 0.0) -> QuantEvaluation:
        """Create a conservative quantitative evaluation from market data."""
        if snapshot.quality_flag != "ok":
            return self.evaluate(
                true_probability=0.50,
                implied_probability=0.50,
                reward_risk_ratio=1.0,
                confidence=0.10,
                model_notes=[
                    "Upstream market data quality is not ok, so QuantAgent falls back to a neutral no-edge stance.",
                    "Kelly sizing is intentionally suppressed until data quality improves.",
                ],
                current_balance=current_balance,
            )

        try:
            candles = snapshot.candles if not snapshot.candles.empty else self.market_data_fetcher.fetch_candles(symbol=snapshot.symbol, limit=120)
            features = self._build_features(candles)
            latest = features.iloc[-1]
            recent_returns = features["return"].tail(24)
            realized_volatility = float(recent_returns.std(ddof=0))
            short_momentum = float((latest["close"] / features.iloc[-4]["close"]) - 1)
            medium_momentum = float((latest["close"] / features.iloc[-12]["close"]) - 1)
            trend_strength = float((latest["ema_fast"] / latest["ema_slow"]) - 1)
            volume_ratio = float(latest["volume"] / latest["volume_mean"]) if latest["volume_mean"] > 0 else 0.0
            spread_ratio = float(snapshot.spread / snapshot.last_price) if snapshot.last_price > 0 else 0.0
            
            # Window Delta logic
            window_delta_pct = 0.0
            if hasattr(snapshot, "price_to_beat") and snapshot.price_to_beat > 0:
                window_delta_pct = (snapshot.last_price - snapshot.price_to_beat) / snapshot.price_to_beat * 100

            implied_probability = self._compute_implied_probability(
                spread_ratio=spread_ratio,
                realized_volatility=realized_volatility,
                trend_strength=trend_strength,
            )
            true_probability = self._compute_true_probability(
                short_momentum=short_momentum,
                medium_momentum=medium_momentum,
                trend_strength=trend_strength,
                volume_ratio=volume_ratio,
                realized_volatility=realized_volatility,
                spread_ratio=spread_ratio,
                window_delta_pct=window_delta_pct,
            )
            reward_risk_ratio = self._compute_reward_risk_ratio(
                trend_strength=trend_strength,
                realized_volatility=realized_volatility,
            )
            confidence = self._compute_confidence(
                true_probability=true_probability,
                implied_probability=implied_probability,
                realized_volatility=realized_volatility,
                volume_ratio=volume_ratio,
            )
            
            # Binary market EV: edge per $1 wagered at implied_probability price
            # EV = p_true * (1/p_implied - 1) * (1 - fee) - (1-p_true)
            # Simplified: EV = (p_true - p_implied) / p_implied * (1 - fee_rate)
            fee_rate = 0.02  # Polymarket 2% fee on gross receipts
            ev_per_dollar = (
                (true_probability - implied_probability)
                / max(implied_probability, 0.01)
                * (1.0 - fee_rate)
            )
            # Only kill the edge if EV is genuinely negative (not just below an arbitrary bar)
            if ev_per_dollar < 0.0:
                true_probability = implied_probability  # flat: no edge
                
            model_notes = [
                f"Realized volatility over last 24 candles={realized_volatility:.4f}.",
                f"Short momentum (4 candles)={short_momentum:.4f}; medium momentum (12 candles)={medium_momentum:.4f}.",
                f"Trend strength from EMA spread={trend_strength:.4f}; volume ratio={volume_ratio:.4f}; spread ratio={spread_ratio:.6f}.",
                f"QuantAgent used shared candle context with {len(candles)} rows.",
            ]
            baseline = self.evaluate(
                true_probability=true_probability,
                implied_probability=implied_probability,
                reward_risk_ratio=reward_risk_ratio,
                confidence=confidence,
                model_notes=model_notes,
                current_balance=current_balance,
            )

            # Claude enhancement
            if self.claude.available:
                try:
                    user_msg = self._build_user_message(snapshot, features, baseline)
                    raw = self.claude.call(self._get_system_prompt(), user_msg)
                    result = self._parse_claude_response(raw, baseline)
                    LOGGER.info(
                        "QuantAgent Claude result | symbol=%s edge=%.4f confidence=%.2f",
                        snapshot.symbol, result.edge, result.confidence,
                    )
                    return result
                except Exception:
                    LOGGER.warning("Claude call failed in QuantAgent — using deterministic baseline.")

            return baseline
        except Exception:
            LOGGER.exception("Failed to build quantitative evaluation | symbol=%s", snapshot.symbol)
            return self.evaluate(
                true_probability=0.50,
                implied_probability=0.50,
                reward_risk_ratio=1.0,
                confidence=0.10,
                model_notes=[
                    "QuantAgent could not compute candle-based features and reverted to a neutral no-edge stance.",
                    "Keep sizing at zero until candle-based calculations recover.",
                ],
                current_balance=current_balance,
            )

    def _build_features(self, candles: pd.DataFrame) -> pd.DataFrame:
        features = candles.copy()
        features["return"] = features["close"].pct_change().fillna(0.0)
        features["ema_fast"] = features["close"].ewm(span=9, adjust=False).mean()
        features["ema_slow"] = features["close"].ewm(span=21, adjust=False).mean()
        features["volume_mean"] = features["volume"].rolling(window=20).mean()
        return features.dropna().reset_index(drop=True)

    def _compute_implied_probability(
        self,
        spread_ratio: float,
        realized_volatility: float,
        trend_strength: float,
    ) -> float:
        baseline = 0.50 + min(max(trend_strength * 8, -0.03), 0.03)
        penalty = min(realized_volatility * 2.5, 0.04) + min(spread_ratio * 200, 0.01)
        return min(max(baseline - penalty, 0.45), 0.55)

    def _compute_true_probability(
        self,
        short_momentum: float,
        medium_momentum: float,
        trend_strength: float,
        volume_ratio: float,
        realized_volatility: float,
        spread_ratio: float,
        window_delta_pct: float = 0.0,
    ) -> float:
        # Anchor on empirically validated win rate from 60d backtests.
        # Adjustments are small and symmetric — the base edge is well-measured.
        score = BACKTEST_WIN_RATE  # 0.559 — do not deviate far from this

        abs_mom = abs(short_momentum)

        # Very strong momentum → slightly higher reversion probability
        if abs_mom >= 0.008:   # ≈ 0.80% — well above threshold
            score += 0.01
        elif abs_mom < 0.004:  # ≈ 0.40% — borderline signal, reduce confidence
            score -= 0.01

        # Volume confirms active arb → small positive
        if volume_ratio >= 1.0:
            score += 0.005
        elif volume_ratio < 0.2:
            score -= 0.01

        # Wide spread → arb less effective
        score -= min(spread_ratio * 30, 0.01)

        # Hard cap: empirical edge is modest
        return min(max(score, 0.51), 0.65)

    def _compute_reward_risk_ratio(self, trend_strength: float, realized_volatility: float) -> float:
        # Binary market: entry $0.50, win payout $0.98 (after 2% fee)
        # Net win = +$0.48, Net loss = -$0.50 → reward/risk = 0.48/0.50 = 0.96
        return 0.96

    def _compute_confidence(
        self,
        true_probability: float,
        implied_probability: float,
        realized_volatility: float,
        volume_ratio: float,
    ) -> float:
        edge = abs(true_probability - implied_probability)
        confidence = 0.30 + min(edge * 4.0, 0.30)
        confidence += min(max((volume_ratio - 1.0) * 0.08, -0.05), 0.08)
        confidence -= min(realized_volatility * 2.5, 0.20)
        return min(max(round(confidence, 2), 0.10), 0.85)

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path

import pandas as pd

from ai_agents.data_agent import MarketSnapshot
from crypto_scalper.market_data import CryptoMarketDataFetcher
from config.settings import Settings, get_settings
from utils.claude_client import ClaudeAgentClient, get_claude_client, parse_bullet_list, parse_float, parse_word


LOGGER = logging.getLogger(__name__)
_PROMPT_FILE = Path(__file__).resolve().parent / "prompts" / "strategy_agent.md"

# Window Delta thresholds — tuned for 5-min BTC micro-grinding
# Lowered from 0.015/0.003 to be reachable in real 5-min BTC moves (~$5-15 per 5min)
WD_STRONG_UP   =  0.010   # +0.010% above PTB → strong YES bias  (~$8 on $84k BTC)
WD_WEAK_UP     =  0.002   # +0.002% above PTB → mild YES bias     (~$1.7 on $84k BTC)
WD_WEAK_DOWN   = -0.002   # -0.002% below PTB → mild NO bias (skip)
WD_STRONG_DOWN = -0.010   # -0.010% below PTB → strong NO (skip / hedge)


@dataclass(slots=True)
class WindowDeltaSignal:
    """
    The #1 signal used by top Polymarket 5-min bots.

    Window Delta = (Current Oracle Price - Price To Beat) / Price To Beat * 100
    Positive delta means oracle is ABOVE the Chainlink strike → YES is winning.

    Scoring weight: 5x that of EMA signal (top bots give this near-total weight).
    """
    price_to_beat:    float   # Chainlink strike at window open
    current_price:    float   # Current oracle price
    delta_abs:        float   # current_price - price_to_beat  (dollars)
    delta_pct:        float   # delta_abs / price_to_beat * 100  (percent)
    bias:             str     # "strong_up" | "weak_up" | "neutral" | "weak_down" | "strong_down"
    score_boost:      float   # delta contribution to setup_quality (-0.50 to +0.40)
    seconds_elapsed:  int     # seconds into the current 5-min window

    @property
    def is_bullish(self) -> bool:
        return self.bias in ("strong_up", "weak_up")

    @property
    def is_bearish(self) -> bool:
        return self.bias in ("strong_down", "weak_down")

    def log_line(self) -> str:
        arrow = "^" if self.delta_pct >= 0 else "v"
        return (
            f"WindowDelta={arrow}{abs(self.delta_pct):.4f}% "
            f"(${self.delta_abs:+.2f}) bias={self.bias} boost={self.score_boost:+.2f}"
        )


def compute_window_delta(
    current_price: float,
    price_to_beat: float,
    seconds_elapsed: int = 0,
) -> WindowDeltaSignal:
    """
    Compute the Window Delta signal — standalone function used by both
    realtime StrategyAgent and the 5-min backtester.

    คำนวณ Window Delta แบบ standalone สำหรับใช้ใน realtime และ backtester:
      delta_pct = (current - ptb) / ptb * 100
      bias: strong_up (+0.015%+), weak_up (+0.003%+),
            neutral, weak_down (-0.003%), strong_down (-0.015%)
    """
    if price_to_beat <= 0 or current_price <= 0:
        return WindowDeltaSignal(
            price_to_beat=price_to_beat, current_price=current_price,
            delta_abs=0.0, delta_pct=0.0,
            bias="neutral", score_boost=0.0, seconds_elapsed=seconds_elapsed,
        )

    delta_abs = current_price - price_to_beat
    delta_pct = delta_abs / price_to_beat * 100.0

    if delta_pct >= WD_STRONG_UP:
        bias = "strong_up"
        # Scale up to +0.40 boost (5-7x EMA weight of 0.07)
        score_boost = min(0.15 + (delta_pct - WD_STRONG_UP) * 8.0, 0.40)
    elif delta_pct >= WD_WEAK_UP:
        bias = "weak_up"
        score_boost = min((delta_pct - WD_WEAK_UP) / (WD_STRONG_UP - WD_WEAK_UP) * 0.15, 0.15)
    elif delta_pct > WD_WEAK_DOWN:
        bias = "neutral"
        score_boost = 0.0
    elif delta_pct > WD_STRONG_DOWN:
        bias = "weak_down"
        score_boost = -min((abs(delta_pct) - abs(WD_WEAK_DOWN)) / (abs(WD_STRONG_DOWN) - abs(WD_WEAK_DOWN)) * 0.25, 0.25)
    else:
        bias = "strong_down"
        score_boost = -min(0.25 + (abs(delta_pct) - abs(WD_STRONG_DOWN)) * 8.0, 0.50)

    return WindowDeltaSignal(
        price_to_beat=price_to_beat, current_price=current_price,
        delta_abs=delta_abs, delta_pct=delta_pct,
        bias=bias, score_boost=score_boost, seconds_elapsed=seconds_elapsed,
    )


@dataclass(slots=True)
class StrategyAssessment:
    symbol: str
    signal: str
    setup_quality: float
    entry_conditions: list[str]
    exit_conditions: list[str]
    invalidation_conditions: list[str]
    backtest_notes: list[str]
    window_delta: WindowDeltaSignal | None = None


class StrategyAgent:
    """Evaluate setup quality using the project's 5-minute strategy rules.

    Deterministic indicator checks run first, then Claude refines the
    signal and setup quality score.  Falls back to deterministic output
    when the Claude API key is absent or the call fails.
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

    def _build_user_message(
        self,
        snapshot: MarketSnapshot,
        indicators: pd.DataFrame,
        baseline: StrategyAssessment,
    ) -> str:
        latest = indicators.iloc[-1]
        close_3ago = indicators["close"].iloc[-4] if len(indicators) >= 4 else indicators["close"].iloc[0]
        momentum_pct = (latest["close"] - close_3ago) / max(close_3ago, 1.0) * 100.0
        vol_ratio = (latest["volume"] / latest["volume_mean"]) if latest["volume_mean"] > 0 else 0.0
        return (
            f"Symbol: {snapshot.symbol}  |  Market: Polymarket 5-min binary\n"
            f"Candles Available: {len(indicators)}  |  Data Quality: {snapshot.quality_flag}\n\n"
            f"Counter-Momentum Signal Inputs:\n"
            f"  3-Candle Momentum: {momentum_pct:+.4f}%  (Markov bounds: 0.40–1.00%)\n"
            f"  RSI(14):           {latest['rsi']:.2f}  (NO trigger >60, YES trigger <40)\n"
            f"  Volume Ratio:      {vol_ratio:.3f}  (bonus if >= 0.40)\n"
            f"  PTB Delta:         {(snapshot.last_price - snapshot.price_to_beat):.4f}  "
            f"({((snapshot.last_price - snapshot.price_to_beat) / max(snapshot.price_to_beat, 1) * 100):+.4f}%)\n\n"
            f"Deterministic Baseline:\n"
            f"  Signal: {baseline.signal}  (YES=bet up, NO=bet down, SKIP=no trade)\n"
            f"  Setup Quality: {baseline.setup_quality:.2f}\n"
            f"  Entry conditions: {'; '.join(baseline.entry_conditions[:2])}\n\n"
            "Review this counter-momentum setup. Momentum 0.40–1.00% → mean reversion bet. Extreme >1.00% has no edge — skip. "
            "Output ONLY the required format — no extra prose."
        )

    def _parse_claude_response(self, text: str, baseline: StrategyAssessment) -> StrategyAssessment:
        signal_raw = parse_word(text, "Signal", baseline.signal)
        signal = signal_raw if signal_raw in {"YES", "NO", "SKIP"} else baseline.signal
        quality = parse_float(text, "Setup Quality", baseline.setup_quality)
        entry = parse_bullet_list(text, "Entry") or baseline.entry_conditions
        exit_ = parse_bullet_list(text, "Exit") or baseline.exit_conditions
        inval = parse_bullet_list(text, "Invalidation") or baseline.invalidation_conditions
        notes = parse_bullet_list(text, "Backtest Notes") or baseline.backtest_notes
        notes.append("StrategyAgent output refined by Claude.")
        return StrategyAssessment(
            symbol=baseline.symbol,
            signal=signal,
            setup_quality=min(max(quality, 0.0), 0.99),
            entry_conditions=entry,
            exit_conditions=exit_,
            invalidation_conditions=inval,
            backtest_notes=notes,
        )

    def assess_setup(self, snapshot: MarketSnapshot) -> StrategyAssessment:
        """
        Return a strategy assessment for 5-min Polymarket binary markets.

        Signal hierarchy (highest → lowest weight):
          1. Window Delta  (5-7x weight) — #1 signal of top 5-min bots
          2. EMA 9/21 crossover / trend continuation
          3. RSI 38-75 range filter
          4. Volume ratio above 0.4× mean
        """
        if snapshot.quality_flag != "ok":
            return StrategyAssessment(
                symbol=snapshot.symbol, signal="wait", setup_quality=0.10,
                entry_conditions=["Skip: upstream data quality is not ok."],
                exit_conditions=["Remain flat until data quality returns to ok."],
                invalidation_conditions=["Data quality must return to ok before any trade."],
                backtest_notes=["Low-quality data rejected before technical analysis."],
                window_delta=None,
            )

        try:
            candles = snapshot.candles if not snapshot.candles.empty else \
                self.market_data_fetcher.fetch_candles(symbol=snapshot.symbol, limit=120)
            indicators = self._build_indicators(candles)
            latest   = indicators.iloc[-1]
            previous = indicators.iloc[-2]

            # ── Step 1: Window Delta (HIGHEST PRIORITY signal) ────────────────
            wd = compute_window_delta(
                current_price=snapshot.last_price,
                price_to_beat=snapshot.price_to_beat,
                seconds_elapsed=0,
            )

            # ── Step 2: Momentum + RSI / Volume indicators ────────────────────
            rsi_ok    = 35 <= latest["rsi"] <= 78
            vol_spike = latest["volume"] > latest["volume_mean"] * 0.4

            # 3-candle price momentum (same signal as backtester — no look-ahead)
            close_3ago      = indicators["close"].iloc[-4] if len(indicators) >= 4 else indicators["close"].iloc[0]
            momentum_pct    = (latest["close"] - close_3ago) / max(close_3ago, 1.0) * 100.0
            prev1_bullish   = previous["close"] > previous["open"]
            prev2           = indicators.iloc[-3] if len(indicators) >= 3 else previous
            prev2_bullish   = prev2["close"] > prev2["open"]
            consecutive_up  = prev1_bullish and prev2_bullish
            consecutive_down = not prev1_bullish and not prev2_bullish

            # Counter-momentum scoring — mirrors backtester_5m._compute_signal exactly.
            # Markov Relaxed bounds (2026-04-20, 90d Markov analysis):
            #   0.40–1.00%: win rate 55–57%, Sharpe 1.397  ← trade this zone
            #   > 1.00%:    win rate 50.0%  (extreme moves continue, don't revert)
            #   < 0.40%:    no reliable edge — skip
            _MOM_LOWER = 0.40
            _MOM_UPPER = 1.00
            abs_mom = abs(momentum_pct)

            yes_score = 0.0
            no_score  = 0.0

            if _MOM_LOWER <= abs_mom < _MOM_UPPER:
                if momentum_pct > 0:
                    no_score += 0.50
                    if abs_mom > 0.60:             no_score += 0.10
                    if consecutive_up:             no_score += 0.15
                    if rsi_ok and latest["rsi"] > 60: no_score += 0.10
                    if vol_spike:                  no_score += 0.10
                    if wd.is_bullish:              no_score += 0.05  # WD realtime bonus
                else:
                    yes_score += 0.50
                    if abs_mom > 0.60:              yes_score += 0.10
                    if consecutive_down:            yes_score += 0.15
                    if rsi_ok and latest["rsi"] < 45: yes_score += 0.10
                    if vol_spike:                   yes_score += 0.10
                    if wd.is_bearish:               yes_score += 0.05  # WD realtime bonus

            entry_ready = yes_score >= 0.50 and yes_score >= no_score
            short_ready = no_score >= 0.50 and no_score > yes_score
            exit_ready  = bool(latest["rsi"] > 80 or latest["rsi"] < 20)

            # ── Step 3: Determine raw signal ──────────────────────────────────
            if entry_ready:
                signal = "YES"
            elif short_ready:
                signal = "NO"
            else:
                signal = "SKIP"

            # ── Step 4: Score setup quality ───────────────────────────────────
            setup_quality = max(yes_score, no_score)
            setup_quality = min(round(setup_quality, 2), 0.99)

            vol_ratio = (latest["volume"] / latest["volume_mean"]) if latest["volume_mean"] > 0 else 0.0
            bias_str = "UP" if signal in ("long", "weak_up") else "DOWN" if signal in ("short", "flat") else "NEUTRAL"

            LOGGER.info(
                "Strategy Signals: WindowDelta=%+.4f%% (%s) | Mom3c=%.4f%% | "
                "RSI=%.1f | VolRatio=%.2f | YesScore=%.2f | NoScore=%.2f | "
                "Final Bias=%s | Quality=%.2f",
                wd.delta_pct, wd.bias, momentum_pct,
                latest["rsi"], vol_ratio, yes_score, no_score,
                bias_str, setup_quality,
            )

            baseline = StrategyAssessment(
                symbol=snapshot.symbol,
                signal=signal,
                setup_quality=setup_quality,
                entry_conditions=[
                    f"Momentum(3c)={momentum_pct:+.4f}% | ConsecUp={consecutive_up} | ConsecDown={consecutive_down}",
                    f"WindowDelta={wd.delta_pct:+.4f}% bias={wd.bias} (realtime boost)",
                    f"RSI={latest['rsi']:.2f} ok={rsi_ok} | Vol={vol_ratio:.2f}",
                ],
                exit_conditions=[
                    f"Exit if RSI > 80 or RSI < 20; current={latest['rsi']:.2f}.",
                    "Exit if momentum reverses (3-candle flip in opposite direction).",
                ],
                invalidation_conditions=[
                    "Reject if fresh candles unavailable.",
                    f"Reject if spread > 2x current ({snapshot.spread:.4f}).",
                    "Reject if signal_score < 0.50.",
                ],
                backtest_notes=[
                    f"Mom3c={momentum_pct:+.4f}% | YesScore={yes_score:.2f} | NoScore={no_score:.2f} | Final={bias_str}",
                    f"Vol ratio={vol_ratio:.2f} | RSI={latest['rsi']:.2f} | Candles={len(candles)}",
                ],
                window_delta=wd,
            )

            # Claude enhancement
            if self.claude.available:
                try:
                    user_msg = self._build_user_message(snapshot, indicators, baseline)
                    raw = self.claude.call(self._get_system_prompt(), user_msg)
                    assessment = self._parse_claude_response(raw, baseline)
                    assessment = StrategyAssessment(
                        symbol=assessment.symbol, signal=assessment.signal,
                        setup_quality=assessment.setup_quality,
                        entry_conditions=assessment.entry_conditions,
                        exit_conditions=assessment.exit_conditions,
                        invalidation_conditions=assessment.invalidation_conditions,
                        backtest_notes=assessment.backtest_notes,
                        window_delta=wd,   # always preserve computed WD
                    )
                    LOGGER.info(
                        "StrategyAgent Claude | symbol=%s signal=%s quality=%.2f",
                        snapshot.symbol, assessment.signal, assessment.setup_quality,
                    )
                    return assessment
                except Exception:
                    LOGGER.warning("Claude call failed in StrategyAgent -- using deterministic baseline.")

            return baseline

        except Exception:
            LOGGER.exception("Failed to build strategy assessment | symbol=%s", snapshot.symbol)
            return StrategyAssessment(
                symbol=snapshot.symbol, signal="wait", setup_quality=0.15,
                entry_conditions=["Technical candles unavailable — no entry."],
                exit_conditions=["Remain flat until candles recover."],
                invalidation_conditions=["Any missing indicator invalidates the decision."],
                backtest_notes=["StrategyAgent fell back to safe no-trade stance."],
                window_delta=None,
            )

    def _build_indicators(self, candles: pd.DataFrame) -> pd.DataFrame:
        indicators = candles.copy()
        indicators["ema_fast"] = indicators["close"].ewm(span=9, adjust=False).mean()
        indicators["ema_slow"] = indicators["close"].ewm(span=21, adjust=False).mean()
        indicators["volume_mean"] = indicators["volume"].rolling(window=20).mean()

        delta = indicators["close"].diff()
        gains = delta.clip(lower=0.0)
        losses = -delta.clip(upper=0.0)
        average_gain = gains.ewm(alpha=1 / 14, adjust=False).mean()
        average_loss = losses.ewm(alpha=1 / 14, adjust=False).mean()
        rs = average_gain / average_loss.replace(0.0, 1e-10)
        indicators["rsi"] = 100 - (100 / (1 + rs))
        return indicators.dropna().reset_index(drop=True)

    def _score_setup(
        self,
        latest: pd.Series,
        entry_ready: bool,
        exit_ready: bool,
        crossover_long: bool = False,
        wd: "WindowDeltaSignal | None" = None,
        window_delta_pct: float = 0.0,
    ) -> float:
        """Legacy scoring — kept for Claude refinement path. Main path uses yes_score/no_score."""
        score = 0.25
        if 35 <= latest["rsi"] <= 78:
            score += 0.10
        vol_ratio = (latest["volume"] / latest["volume_mean"]) if latest["volume_mean"] > 0 else 0.0
        if vol_ratio > 0.4:
            score += 0.10
        if entry_ready:
            score += 0.15
        if exit_ready:
            score -= 0.10
        if wd is not None:
            score += wd.score_boost * 0.5
        return max(0.0, min(round(score, 2), 0.99))

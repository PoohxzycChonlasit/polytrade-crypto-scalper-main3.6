from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path

from ai_agents.data_agent import MarketSnapshot
from ai_agents.quant_agent import QuantEvaluation
from ai_agents.strategy_agent import StrategyAssessment
from config.settings import Settings, get_settings
from utils.claude_client import ClaudeAgentClient, get_claude_client, parse_bullet_list, parse_float, parse_word
from utils.risk_manager import RiskPlan, build_risk_plan, dynamic_stop_loss_pct


LOGGER = logging.getLogger(__name__)
_PROMPT_FILE = Path(__file__).resolve().parent / "prompts" / "risk_execution_agent.md"


@dataclass(slots=True)
class RiskExecutionDecision:
    execution_decision: str
    final_size: float
    stop_loss: float
    take_profit: float
    hedge: str
    risk_notes: list[str]
    risk_plan: RiskPlan


class RiskExecutionAgent:
    """Apply portfolio and order-level risk gates before execution.

    Hard risk rules run first (deterministic).  Claude then reviews the
    full context and may tighten or confirm the decision.  A deterministic
    rejection cannot be overridden by Claude — safety always wins.
    """

    def __init__(self, settings: Settings | None = None, claude: ClaudeAgentClient | None = None) -> None:
        self.settings = settings or get_settings()
        self.claude = claude or get_claude_client(self.settings)
        self._system_prompt: str | None = None

    def _get_system_prompt(self) -> str:
        if self._system_prompt is None:
            self._system_prompt = _PROMPT_FILE.read_text(encoding="utf-8")
        return self._system_prompt

    def _build_user_message(
        self,
        snapshot: MarketSnapshot,
        quant: QuantEvaluation,
        strategy: StrategyAssessment,
        baseline: RiskExecutionDecision,
    ) -> str:
        return (
            f"Symbol: {snapshot.symbol}  |  Data Quality: {snapshot.quality_flag}\n"
            f"Last Price: {snapshot.last_price:.4f}  Spread: {snapshot.spread:.4f}\n\n"
            f"Quant Agent Output:\n"
            f"  Edge: {quant.edge:.4f}  |  True Prob: {quant.true_probability:.4f}  |  "
            f"Implied Prob: {quant.implied_probability:.4f}\n"
            f"  Kelly Fraction: {quant.kelly_fraction:.4f}  |  Confidence: {quant.confidence:.2f}\n"
            f"  EV: {quant.expected_value:.4f}  |  RR Ratio: {quant.reward_risk_ratio:.2f}\n\n"
            f"Strategy Agent Output:\n"
            f"  Signal: {strategy.signal}  |  Setup Quality: {strategy.setup_quality:.2f}\n"
            f"  Entry: {'; '.join(strategy.entry_conditions[:2])}\n"
            f"  Invalidation: {'; '.join(strategy.invalidation_conditions[:2])}\n\n"
            f"Risk Settings:\n"
            f"  Account Balance: {self.settings.account_balance:.2f}\n"
            f"  Max Risk Per Trade: {self.settings.max_risk_per_trade:.2%}\n"
            f"  Max Daily Drawdown: {self.settings.max_daily_drawdown:.2%}\n"
            f"  Max Total Exposure: {self.settings.max_total_exposure:.2%}\n"
            f"  Stop Loss %: {self.settings.default_stop_loss_pct:.2%}\n"
            f"  Take Profit %: {self.settings.default_take_profit_pct:.2%}\n\n"
            f"Deterministic Baseline Decision:\n"
            f"  Execution Decision: {baseline.execution_decision}\n"
            f"  Final Size: {baseline.final_size:.6f}\n"
            f"  Stop Loss Price: {baseline.stop_loss:.4f}\n"
            f"  Take Profit Price: {baseline.take_profit:.4f}\n\n"
            "As the final risk gatekeeper, validate or tighten this decision. "
            "A hard rejection (bad data quality, zero edge, invalid signal) must stay rejected. "
            "Output ONLY the required format — no extra prose."
        )

    def _parse_claude_response(
        self,
        text: str,
        baseline: RiskExecutionDecision,
        hard_rejected: bool,
    ) -> RiskExecutionDecision:
        decision_raw = parse_word(text, "Execution Decision", baseline.execution_decision)
        decision = decision_raw if decision_raw in {"approved", "rejected", "reduced"} else baseline.execution_decision

        # Hard rejections cannot be overridden
        if hard_rejected:
            decision = "rejected"

        final_size = parse_float(text, "Final Size", baseline.final_size)
        if decision == "rejected":
            final_size = 0.0

        stop_loss = parse_float(text, "Stop Loss", baseline.stop_loss)
        take_profit = parse_float(text, "Take Profit", baseline.take_profit)
        hedge_raw = parse_word(text, "Hedge", "none")
        notes = parse_bullet_list(text, "Risk Notes") or baseline.risk_notes
        notes.append("RiskExecutionAgent decision reviewed by Claude.")

        return RiskExecutionDecision(
            execution_decision=decision,
            final_size=max(final_size, 0.0),
            stop_loss=stop_loss if stop_loss > 0 else baseline.stop_loss,
            take_profit=take_profit if take_profit > 0 else baseline.take_profit,
            hedge=hedge_raw,
            risk_notes=notes,
            risk_plan=baseline.risk_plan,
        )

    def review_trade(
        self,
        snapshot: MarketSnapshot,
        quant_evaluation: QuantEvaluation,
        strategy_assessment: StrategyAssessment,
        current_balance: float = 0.0,
    ) -> RiskExecutionDecision:
        """Approve, reduce, or reject a Polymarket binary trade."""
        from utils.risk_manager import get_bankroll_tier, FLOOR_BALANCE

        balance = current_balance if current_balance > 0 else self.settings.account_balance

        # ── 1. Bankroll tier ─────────────────────────────────────────────────
        tier = get_bankroll_tier(balance)
        max_risk_pct  = tier.max_risk_pct   # e.g. 0.005 for micro
        hard_cap_pct  = 0.03                # absolute 3% cap regardless of tier
        min_bet       = tier.min_bet        # e.g. $0.05 for micro

        # ── 2. Binary market position sizing ─────────────────────────────────
        # Entry price for Polymarket binary = $0.50 per share
        # Win payout = $0.98, Loss = -$0.50 → reward/risk = 0.96
        entry_price = 0.50
        kelly = quant_evaluation.kelly_fraction
        proposed_size = balance * min(kelly, max_risk_pct, hard_cap_pct)
        final_size_raw = max(min_bet, min(proposed_size, balance * hard_cap_pct))

        # Binary markets: no stop-loss or take-profit (resolves automatically at t=5min)
        stop_loss   = 0.00
        take_profit = 0.98   # max payout per share after 2% fee

        # ── 3. Hard Rejection Gates ───────────────────────────────────────────
        floor_ok   = balance > FLOOR_BALANCE
        signal_ok  = strategy_assessment.signal in ("YES", "NO")
        quality_ok = snapshot.quality_flag == "ok"
        ev         = quant_evaluation.expected_value
        ev_ok      = ev >= 0.01
        conf_ok    = quant_evaluation.confidence > 0.0

        hard_rejected = not (floor_ok and signal_ok and quality_ok and ev_ok and conf_ok)

        reject_reasons = []
        if not floor_ok:   reject_reasons.append(f"balance=${balance:.2f}<floor=${FLOOR_BALANCE}")
        if not signal_ok:  reject_reasons.append(f"signal={strategy_assessment.signal}")
        if not quality_ok: reject_reasons.append(f"quality={snapshot.quality_flag}")
        if not ev_ok:      reject_reasons.append(f"EV={ev:.4f}<0.01")
        if not conf_ok:    reject_reasons.append(f"confidence={quant_evaluation.confidence:.2f}=0")

        if hard_rejected:
            LOGGER.info("[REJECT] %s | %s", snapshot.symbol, " | ".join(reject_reasons))

        execution_decision = "rejected" if hard_rejected else "approved"
        final_size = 0.0 if hard_rejected else final_size_raw

        # Reduce if size is above max_risk_pct but below hard_cap
        if not hard_rejected and proposed_size > balance * max_risk_pct:
            execution_decision = "reduced"

        risk_notes = [
            f"Balance=${balance:.2f} | Tier={tier.label} | Floor=${FLOOR_BALANCE}",
            f"Signal={strategy_assessment.signal} | Quality={snapshot.quality_flag} | EV={ev:.4f}",
            f"Size: proposed=${proposed_size:.4f} final=${final_size:.4f} (cap={max_risk_pct:.1%}/{hard_cap_pct:.0%})",
            f"Paper trading={self.settings.paper_trading}",
        ]
        if reject_reasons:
            risk_notes.append("Reject reasons: " + " | ".join(reject_reasons))

        # Fake risk_plan to satisfy dataclass (binary markets don't use spot SL/TP)
        risk_plan = build_risk_plan(
            account_balance=balance,
            entry_price=entry_price,
            stop_loss_pct=0.50,
            max_risk_per_trade=max_risk_pct,
            win_rate=quant_evaluation.true_probability,
            reward_risk_ratio=0.96,
            kelly_fraction_cap=self.settings.kelly_fraction_cap,
            take_profit_pct=0.96,
            partial_tp_pct=0.50,
        )

        baseline = RiskExecutionDecision(
            execution_decision=execution_decision,
            final_size=final_size,
            stop_loss=stop_loss,
            take_profit=take_profit,
            hedge="none",
            risk_notes=risk_notes,
            risk_plan=risk_plan,
        )

        # Claude review — cannot override a hard rejection
        if self.claude.available:
            try:
                user_msg = self._build_user_message(snapshot, quant_evaluation, strategy_assessment, baseline)
                raw = self.claude.call(self._get_system_prompt(), user_msg)
                decision = self._parse_claude_response(raw, baseline, hard_rejected)
                LOGGER.info(
                    "RiskExecutionAgent Claude result | symbol=%s decision=%s size=%.6f",
                    snapshot.symbol, decision.execution_decision, decision.final_size,
                )
                return decision
            except Exception:
                LOGGER.warning("Claude call failed in RiskExecutionAgent — using deterministic baseline.")

        LOGGER.info(
            "Risk review complete | symbol=%s | decision=%s | final_size=%.6f",
            snapshot.symbol, baseline.execution_decision, baseline.final_size,
        )
        return baseline

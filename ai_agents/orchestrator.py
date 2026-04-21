from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from pathlib import Path

from ai_agents.data_agent import DataAgent, MarketSnapshot
from ai_agents.quant_agent import QuantAgent, QuantEvaluation
from ai_agents.risk_execution_agent import RiskExecutionAgent, RiskExecutionDecision
from ai_agents.strategy_agent import StrategyAgent, StrategyAssessment
from config.settings import Settings, get_settings
from utils.claude_client import ClaudeAgentClient, get_claude_client, parse_float, parse_word


LOGGER = logging.getLogger(__name__)
_PROMPT_FILE = Path(__file__).resolve().parent / "prompts" / "orchestrator.md"


@dataclass(slots=True)
class AgentResponse:
    agent_name: str
    status: str
    content: str
    metadata: dict[str, str]


@dataclass(slots=True)
class OrchestratorResult:
    decision: str
    confidence: float
    summary: str
    responses: list[AgentResponse]


@dataclass(slots=True)
class AILayerBreakdown:
    """Structured per-cycle AI reasoning summary for the dashboard AI Layer panel."""
    ticker: str
    decision: str
    confidence: float
    # Data agent
    data_quality: str
    data_price: float
    # Quant agent
    quant_edge: float
    quant_ev: float
    quant_confidence: float
    quant_true_prob: float
    # Strategy agent
    strategy_signal: str
    strategy_quality: float
    # Risk agent
    risk_decision: str
    risk_size: float
    # Metadata
    at: str = ""


def extract_ai_layer(ticker: str, result: OrchestratorResult) -> AILayerBreakdown:
    """Build an AILayerBreakdown from an OrchestratorResult for the dashboard panel."""

    def _line(content: str, key: str) -> str:
        for ln in content.splitlines():
            stripped = ln.strip()
            if stripped.lower().startswith(key.lower() + ":"):
                return stripped.split(":", 1)[1].strip()
        return "--"

    def _float(content: str, key: str) -> float:
        try:
            return float(_line(content, key))
        except (ValueError, TypeError):
            return 0.0

    data_quality = "unknown"
    data_price   = 0.0
    quant_edge   = 0.0
    quant_ev     = 0.0
    quant_conf   = 0.0
    quant_tprob  = 0.0
    strat_signal = "--"
    strat_qual   = 0.0
    risk_dec     = "--"
    risk_size    = 0.0

    for resp in result.responses:
        c = resp.content
        name = resp.agent_name
        if name == "data_agent":
            data_quality = _line(c, "Quality Flag")
            data_price   = _float(c, "Last Price")
        elif name == "quant_agent":
            quant_edge  = _float(c, "Edge")
            quant_ev    = _float(c, "Expected Value")
            quant_conf  = _float(c, "Confidence")
            quant_tprob = _float(c, "True Probability")
        elif name == "strategy_agent":
            strat_signal = _line(c, "Signal")
            strat_qual   = _float(c, "Setup Quality")
        elif name == "risk_execution_agent":
            risk_dec  = _line(c, "Execution Decision")
            risk_size = _float(c, "Final Size")

    from datetime import UTC, datetime
    return AILayerBreakdown(
        ticker=ticker,
        decision=result.decision,
        confidence=result.confidence,
        data_quality=data_quality,
        data_price=data_price,
        quant_edge=quant_edge,
        quant_ev=quant_ev,
        quant_confidence=quant_conf,
        quant_true_prob=quant_tprob,
        strategy_signal=strat_signal,
        strategy_quality=strat_qual,
        risk_decision=risk_dec,
        risk_size=risk_size,
        at=datetime.now(tz=UTC).strftime("%H:%M:%S"),
    )


class PolyTradeOrchestrator:
    """Coordinate the five-agent decision workflow for PolyTrade Bot."""

    def __init__(self, settings: Settings | None = None, claude: ClaudeAgentClient | None = None) -> None:
        self.settings = settings or get_settings()
        self.prompt_dir = Path(__file__).resolve().parent / "prompts"
        self.claude = claude or get_claude_client(self.settings)
        self.data_agent = DataAgent(settings=self.settings)
        self.quant_agent = QuantAgent(settings=self.settings, claude=self.claude)
        self.strategy_agent = StrategyAgent(settings=self.settings, claude=self.claude)
        self.risk_execution_agent = RiskExecutionAgent(settings=self.settings, claude=self.claude)
        self.prompts = self._load_prompts()
        self._orchestrator_prompt: str | None = None

    def _get_orchestrator_prompt(self) -> str:
        if self._orchestrator_prompt is None:
            self._orchestrator_prompt = _PROMPT_FILE.read_text(encoding="utf-8")
        return self._orchestrator_prompt

    def check_daily_target(self, current_daily_profit_pct: float) -> float:
        """
        Daily Profit Controller
        Returns a risk multiplier based on progress toward the daily 10-20% target.
        - Not reached target (< 10%): 1.2 (Accelerate)
        - Reached target (> 20%): 0.5 (Lock profit)
        """
        if current_daily_profit_pct >= 0.20:
            return 0.5  # Lock profit mode (reduces base 10% to 5%)
        elif current_daily_profit_pct < 0.10:
            return 1.2  # Accelerate to hit target
        return 1.0

    def _build_orchestrator_user_message(
        self,
        objective: str,
        snapshot: MarketSnapshot,
        quant: QuantEvaluation,
        strategy: StrategyAssessment,
        risk: RiskExecutionDecision,
    ) -> str:
        return (
            f"Objective: {objective}\n\n"
            f"Data Agent Summary:\n"
            f"  Symbol: {snapshot.symbol}  Source: {snapshot.source}  Quality: {snapshot.quality_flag}\n"
            f"  Price: {snapshot.last_price:.4f}  Bid: {snapshot.bid:.4f}  Ask: {snapshot.ask:.4f}\n"
            f"  Volume: {snapshot.volume:.2f}  Spread: {snapshot.spread:.4f}\n\n"
            f"Quant Agent Summary:\n"
            f"  Edge: {quant.edge:.4f}  True Prob: {quant.true_probability:.4f}  "
            f"Implied: {quant.implied_probability:.4f}\n"
            f"  EV: {quant.expected_value:.4f}  Kelly: {quant.kelly_fraction:.4f}  "
            f"Confidence: {quant.confidence:.2f}\n\n"
            f"Strategy Agent Summary:\n"
            f"  Signal: {strategy.signal}  Setup Quality: {strategy.setup_quality:.2f}\n"
            f"  Entry: {'; '.join(strategy.entry_conditions[:2])}\n\n"
            f"Risk Agent Summary:\n"
            f"  Decision: {risk.execution_decision}  Size: {risk.final_size:.6f}\n"
            f"  Stop Loss: {risk.stop_loss:.4f}  Take Profit: {risk.take_profit:.4f}\n\n"
            f"System State:\n"
            f"  Paper Trading: {self.settings.paper_trading}  Dry Run: {self.settings.dry_run}\n\n"
            "Synthesize all agent outputs and produce the final orchestrator decision. "
            "Output ONLY the required format — no extra prose."
        )

    def _parse_orchestrator_response(
        self,
        text: str,
        fallback_decision: str,
        fallback_confidence: float,
    ) -> tuple[str, float, str]:
        decision_raw = parse_word(text, "Decision", fallback_decision)
        valid_decisions = {"buy", "sell", "hold", "skip", "rebalance"}
        decision = decision_raw if decision_raw in valid_decisions else fallback_decision
        confidence = parse_float(text, "Confidence", fallback_confidence)
        confidence = min(max(confidence, 0.0), 1.0)
        exec_status_raw = parse_word(text, "Execution Status", "pending")
        exec_status = exec_status_raw if exec_status_raw in {"approved", "rejected", "pending"} else "pending"
        return decision, confidence, exec_status

    def _load_prompts(self) -> dict[str, str]:
        prompt_map: dict[str, str] = {}
        for prompt_file in sorted(self.prompt_dir.glob("*.md")):
            prompt_map[prompt_file.stem] = prompt_file.read_text(encoding="utf-8")
        LOGGER.info("Loaded %s AI prompts from %s", len(prompt_map), self.prompt_dir.as_posix())
        return prompt_map

    def _format_data_agent_response(self, snapshot: MarketSnapshot) -> AgentResponse:
        open_interest = f"{snapshot.open_interest:.2f}" if snapshot.open_interest is not None else "n/a"
        return AgentResponse(
            agent_name="data_agent",
            status="ok",
            content=(
                f"Source: {snapshot.source}\n"
                f"Symbol/Market: {snapshot.symbol}\n"
                f"Timestamp: {snapshot.timestamp_utc}\n"
                f"Last Price: {snapshot.last_price:.2f}\n"
                f"Bid: {snapshot.bid:.2f}\n"
                f"Ask: {snapshot.ask:.2f}\n"
                f"Spread: {snapshot.spread:.4f}\n"
                f"Volume: {snapshot.volume:.2f}\n"
                f"Open Interest: {open_interest}\n"
                f"Quality Flag: {snapshot.quality_flag}\n"
                "Notes:\n"
                + "\n".join(f"- {note}" for note in snapshot.notes)
            ),
            metadata={"provider": "deterministic", "prompt_loaded": str("data_agent" in self.prompts).lower()},
        )

    def _format_quant_agent_response(self, evaluation: QuantEvaluation) -> AgentResponse:
        return AgentResponse(
            agent_name="quant_agent",
            status="ok",
            content=(
                f"True Probability: {evaluation.true_probability:.4f}\n"
                f"Implied Probability: {evaluation.implied_probability:.4f}\n"
                f"Edge: {evaluation.edge:.4f}\n"
                f"Expected Value: {evaluation.expected_value:.4f}\n"
                f"Kelly Fraction: {evaluation.kelly_fraction:.4f}\n"
                f"Recommended Size: {min(evaluation.kelly_fraction, self.settings.kelly_fraction_cap):.4f}\n"
                f"Confidence: {evaluation.confidence:.2f}\n"
                "Model Notes:\n"
                + "\n".join(f"- {note}" for note in evaluation.model_notes)
            ),
            metadata={"provider": "deterministic", "prompt_loaded": str("quant_agent" in self.prompts).lower()},
        )

    def _format_strategy_agent_response(self, assessment: StrategyAssessment) -> AgentResponse:
        return AgentResponse(
            agent_name="strategy_agent",
            status="ok",
            content=(
                f"Signal: {assessment.signal}\n"
                f"Setup Quality: {assessment.setup_quality:.2f}\n"
                "Entry:\n"
                + "\n".join(f"- {condition}" for condition in assessment.entry_conditions)
                + "\nExit:\n"
                + "\n".join(f"- {condition}" for condition in assessment.exit_conditions)
                + "\nInvalidation:\n"
                + "\n".join(f"- {condition}" for condition in assessment.invalidation_conditions)
                + "\nBacktest Notes:\n"
                + "\n".join(f"- {note}" for note in assessment.backtest_notes)
            ),
            metadata={"provider": "deterministic", "prompt_loaded": str("strategy_agent" in self.prompts).lower()},
        )

    def _format_risk_execution_response(self, decision: RiskExecutionDecision) -> AgentResponse:
        return AgentResponse(
            agent_name="risk_execution_agent",
            status="ok",
            content=(
                f"Execution Decision: {decision.execution_decision}\n"
                f"Final Size: {decision.final_size:.6f}\n"
                f"Stop Loss: {decision.stop_loss:.2f}\n"
                f"Take Profit: {decision.take_profit:.2f}\n"
                f"Hedge: {decision.hedge}\n"
                "Risk Notes:\n"
                + "\n".join(f"- {note}" for note in decision.risk_notes)
            ),
            metadata={"provider": "deterministic", "prompt_loaded": str("risk_execution_agent" in self.prompts).lower()},
        )

    def _determine_decision(
        self,
        snapshot: MarketSnapshot,
        quant_evaluation: QuantEvaluation,
        strategy_assessment: StrategyAssessment,
        risk_decision: RiskExecutionDecision,
    ) -> str:
        signal = strategy_assessment.signal

        # Hard stops — skip regardless of signal
        if snapshot.quality_flag != "ok":
            return "skip"
        if signal == "SKIP":
            return "skip"
        if quant_evaluation.confidence == 0.0:
            return "skip"
        if risk_decision.execution_decision == "rejected":
            return "skip"

        # Approved trade — map signal to action
        if risk_decision.execution_decision in ("approved", "reduced"):
            if signal == "YES":
                return "buy"   # buy YES shares
            if signal == "NO":
                return "sell"  # buy NO shares (labeled sell for downstream)

        return "hold"

    def _build_orchestrator_response(
        self,
        objective: str,
        snapshot: MarketSnapshot,
        quant_evaluation: QuantEvaluation,
        strategy_assessment: StrategyAssessment,
        risk_decision: RiskExecutionDecision,
    ) -> AgentResponse:
        decision = self._determine_decision(snapshot, quant_evaluation, strategy_assessment, risk_decision)
        confidence = min(strategy_assessment.setup_quality, quant_evaluation.confidence)
        reasons = [
            f"Objective: {objective}",
            f"Data quality is {snapshot.quality_flag}.",
            f"Quant edge is {quant_evaluation.edge:.4f}.",
            f"Strategy signal is {strategy_assessment.signal}.",
            f"Risk gate returned {risk_decision.execution_decision}.",
        ]
        next_actions = [
            "Keep paper trading enabled until live connectors and tests are in place.",
            "Promote deterministic agent outputs to real provider calls only after validation coverage exists.",
        ]
        execution_status = "approved" if risk_decision.execution_decision == "approved" else "rejected"
        return AgentResponse(
            agent_name="orchestrator",
            status="ok",
            content=(
                f"Decision: {decision}\n"
                f"Confidence: {confidence:.2f}\n"
                "Why:\n"
                + "\n".join(f"- {reason}" for reason in reasons)
                + "\nNext Actions:\n"
                + "\n".join(f"- {action}" for action in next_actions)
                + f"\nExecution Status: {execution_status}"
            ),
            metadata={"provider": "deterministic", "prompt_loaded": str("orchestrator" in self.prompts).lower()},
        )

    def run(self, objective: str, context: dict[str, str] | None = None) -> OrchestratorResult:
        payload = {
            "objective": objective,
            "context": json.dumps(context or {}),
            "paper_trading": str(self.settings.paper_trading),
            "dry_run": str(self.settings.dry_run),
        }
        LOGGER.info("Starting AI orchestrator for objective: %s", objective)

        # Allow caller to override symbol and exchange per-market (e.g. Coinbase 5M markets)
        ctx = context or {}
        symbol   = ctx.get("symbol", self.settings.crypto_pairs[0])
        exchange = ctx.get("exchange", self.settings.crypto_exchange)

        # Build PTB context from orchestrator context for DataAgent oracle injection
        ptb_context: dict[str, float | int | str] | None = None
        if ctx.get("price_to_beat"):
            try:
                ptb_context = {
                    "price_to_beat":    float(ctx["price_to_beat"]),
                    "current_price":    float(ctx.get("current_price", 0.0)),
                    "is_above_ptb":     ctx.get("is_above_ptb", False),
                    "seconds_remaining": int(ctx.get("seconds_remaining", 0)),
                    "price_diff_pct":   float(ctx.get("price_diff_pct", 0.0)),
                }
            except (ValueError, TypeError):
                ptb_context = None

        # Temporarily swap the fetcher exchange if different from settings
        original_exchange = self.data_agent.crypto_fetcher.settings.crypto_exchange
        if exchange != original_exchange:
            self.data_agent.crypto_fetcher.settings.__dict__["crypto_exchange"] = exchange
            LOGGER.info("DataAgent exchange overridden: %s -> %s for %s", original_exchange, exchange, symbol)

        try:
            snapshot = self.data_agent.collect_market_snapshot(
                symbol=symbol, objective=objective, ptb_context=ptb_context
            )
        finally:
            # Always restore original exchange
            if exchange != original_exchange:
                self.data_agent.crypto_fetcher.settings.__dict__["crypto_exchange"] = original_exchange
        # Pass live balance so QuantAgent can apply the correct tiered Kelly cap
        current_balance = float(ctx.get("current_balance", self.settings.account_balance))
        quant_evaluation = self.quant_agent.evaluate_snapshot(snapshot, current_balance=current_balance)
        strategy_assessment = self.strategy_agent.assess_setup(snapshot)
        risk_decision = self.risk_execution_agent.review_trade(
            snapshot=snapshot,
            quant_evaluation=quant_evaluation,
            strategy_assessment=strategy_assessment,
            current_balance=current_balance,
        )
        decision = self._determine_decision(snapshot, quant_evaluation, strategy_assessment, risk_decision)
        confidence = min(strategy_assessment.setup_quality, quant_evaluation.confidence)

        # Claude orchestrator synthesis
        if self.claude.available:
            try:
                user_msg = self._build_orchestrator_user_message(
                    objective, snapshot, quant_evaluation, strategy_assessment, risk_decision
                )
                raw = self.claude.call(self._get_orchestrator_prompt(), user_msg)
                decision, confidence, _ = self._parse_orchestrator_response(raw, decision, confidence)
                LOGGER.info(
                    "Orchestrator Claude result | decision=%s confidence=%.2f", decision, confidence
                )
            except Exception:
                LOGGER.warning("Claude call failed in Orchestrator — using deterministic decision.")

        responses = [
            self._build_orchestrator_response(
                objective=objective,
                snapshot=snapshot,
                quant_evaluation=quant_evaluation,
                strategy_assessment=strategy_assessment,
                risk_decision=risk_decision,
            ),
            self._format_data_agent_response(snapshot),
            self._format_quant_agent_response(quant_evaluation),
            self._format_strategy_agent_response(strategy_assessment),
            self._format_risk_execution_response(risk_decision),
        ]

        summary = {
            "objective": objective,
            "mode": "deterministic_five_agent_pipeline",
            "agents_called": [response.agent_name for response in responses],
            "symbol": symbol,
            "data_quality": snapshot.quality_flag,
            "strategy_signal": strategy_assessment.signal,
            "execution_decision": risk_decision.execution_decision,
            "quant_edge": round(quant_evaluation.edge, 4),
            "context": payload["context"],
        }
        LOGGER.info("AI orchestrator completed with %s agent responses", len(responses))

        return OrchestratorResult(
            decision=decision,
            confidence=confidence,
            summary=json.dumps(summary, indent=2),
            responses=responses,
        )

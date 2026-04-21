from __future__ import annotations

from datetime import UTC, datetime
import unittest
from unittest.mock import patch

import pandas as pd

from ai_agents.data_agent import MarketSnapshot
from ai_agents.orchestrator import PolyTradeOrchestrator
from ai_agents.quant_agent import QuantEvaluation
from ai_agents.risk_execution_agent import RiskExecutionAgent, RiskExecutionDecision
from ai_agents.strategy_agent import StrategyAssessment
from utils.risk_manager import RiskPlan


def _make_snapshot(quality_flag: str = "ok") -> MarketSnapshot:
    return MarketSnapshot(
        symbol="BTC/USDT",
        source="coinbase",
        timestamp_utc=datetime.now(tz=UTC).isoformat().replace("+00:00", "Z"),
        last_price=75000.0,
        bid=74999.0,
        ask=75001.0,
        spread=2.0,
        volume=1_000.0,
        open_interest=None,
        quality_flag=quality_flag,
        notes=[],
        price_to_beat=75000.0,
        candles=pd.DataFrame(
            [
                {
                    "timestamp": datetime.now(tz=UTC),
                    "open": 75000.0,
                    "high": 75100.0,
                    "low": 74900.0,
                    "close": 75000.0,
                    "volume": 10.0,
                }
                for _ in range(120)
            ]
        ),
    )


def _make_quant(edge: float = 0.05, confidence: float = 0.60) -> QuantEvaluation:
    return QuantEvaluation(
        true_probability=0.50 + edge,
        implied_probability=0.50,
        expected_value=max(edge * 0.96, 0.0),
        edge=edge,
        kelly_fraction=0.05,
        reward_risk_ratio=0.96,
        confidence=confidence,
        model_notes=[],
    )


def _make_strategy(signal: str, quality: float = 0.70) -> StrategyAssessment:
    return StrategyAssessment(
        symbol="BTC/USDT",
        signal=signal,
        setup_quality=quality,
        entry_conditions=[],
        exit_conditions=[],
        invalidation_conditions=[],
        backtest_notes=[],
    )


def _make_risk(execution_decision: str) -> RiskExecutionDecision:
    size = 0.05 if execution_decision == "approved" else 0.0
    return RiskExecutionDecision(
        execution_decision=execution_decision,
        final_size=size,
        stop_loss=0.00,
        take_profit=0.98,
        hedge="none",
        risk_notes=[],
        risk_plan=RiskPlan(
            account_balance=8.82,
            entry_price=0.50,
            stop_loss_price=0.00,
            risk_amount=0.05,
            kelly_fraction=0.05,
            capped_fraction=0.005,
            position_size=size,
            notional_size=size,
        ),
    )


class OrchestratorPipelineTests(unittest.TestCase):
    def setUp(self) -> None:
        self.orchestrator = PolyTradeOrchestrator()
        self.snapshot = _make_snapshot()

    def test_orchestrator_returns_five_agent_responses(self) -> None:
        with patch.object(self.orchestrator.data_agent, "collect_market_snapshot", return_value=self.snapshot):
            result = self.orchestrator.run(
                objective="Review BTC setup quality",
                context={"symbol": "BTC/USD", "current_balance": "8.82"},
            )
        self.assertEqual(len(result.responses), 5)
        self.assertEqual(result.responses[0].agent_name, "orchestrator")
        self.assertEqual(result.responses[-1].agent_name, "risk_execution_agent")

    def test_determine_decision_returns_buy_on_yes_approved(self) -> None:
        decision = self.orchestrator._determine_decision(
            self.snapshot,
            _make_quant(edge=0.05),
            _make_strategy(signal="YES"),
            _make_risk(execution_decision="approved"),
        )
        self.assertEqual(decision, "buy")

    def test_determine_decision_returns_sell_on_no_approved(self) -> None:
        decision = self.orchestrator._determine_decision(
            self.snapshot,
            _make_quant(edge=0.05),
            _make_strategy(signal="NO"),
            _make_risk(execution_decision="approved"),
        )
        self.assertEqual(decision, "sell")

    def test_determine_decision_returns_skip_on_skip_signal(self) -> None:
        decision = self.orchestrator._determine_decision(
            self.snapshot,
            _make_quant(edge=-0.02),
            _make_strategy(signal="SKIP"),
            _make_risk(execution_decision="rejected"),
        )
        self.assertEqual(decision, "skip")

    def test_determine_decision_returns_skip_on_rejected_risk(self) -> None:
        decision = self.orchestrator._determine_decision(
            self.snapshot,
            _make_quant(edge=0.05),
            _make_strategy(signal="YES"),
            _make_risk(execution_decision="rejected"),
        )
        self.assertEqual(decision, "skip")

    def test_determine_decision_returns_skip_on_bad_data(self) -> None:
        bad_snapshot = _make_snapshot(quality_flag="anomalous")
        decision = self.orchestrator._determine_decision(
            bad_snapshot,
            _make_quant(edge=0.05),
            _make_strategy(signal="YES"),
            _make_risk(execution_decision="approved"),
        )
        self.assertEqual(decision, "skip")

    def test_run_surfaces_skip_on_skip_signal(self) -> None:
        with (
            patch.object(self.orchestrator.data_agent, "collect_market_snapshot", return_value=self.snapshot),
            patch.object(self.orchestrator.quant_agent, "evaluate_snapshot", return_value=_make_quant(edge=-0.03, confidence=0.0)),
            patch.object(self.orchestrator.strategy_agent, "assess_setup", return_value=_make_strategy(signal="SKIP")),
            patch.object(self.orchestrator.risk_execution_agent, "review_trade", return_value=_make_risk(execution_decision="rejected")),
        ):
            result = self.orchestrator.run(
                objective="Review BTC setup quality",
                context={"symbol": "BTC/USD", "current_balance": "8.82"},
            )
        self.assertEqual(result.decision, "skip")


class RiskExecutionAgentTests(unittest.TestCase):
    def setUp(self) -> None:
        self.agent = RiskExecutionAgent()
        self.snapshot = _make_snapshot()

    def test_review_trade_rejects_skip_signal(self) -> None:
        quant = _make_quant(edge=0.05)
        strategy = _make_strategy(signal="SKIP")
        decision = self.agent.review_trade(self.snapshot, quant, strategy, current_balance=8.82)
        self.assertEqual(decision.execution_decision, "rejected")
        self.assertEqual(decision.final_size, 0.0)

    def test_review_trade_approves_yes_signal_with_positive_ev(self) -> None:
        quant = _make_quant(edge=0.05, confidence=0.60)
        # Set EV > 0.01 manually
        quant = QuantEvaluation(
            true_probability=0.56,
            implied_probability=0.50,
            expected_value=0.05,
            edge=0.06,
            kelly_fraction=0.05,
            reward_risk_ratio=0.96,
            confidence=0.60,
            model_notes=[],
        )
        strategy = _make_strategy(signal="YES", quality=0.75)
        decision = self.agent.review_trade(self.snapshot, quant, strategy, current_balance=8.82)
        self.assertEqual(decision.execution_decision, "approved")
        self.assertGreater(decision.final_size, 0.0)

    def test_review_trade_rejects_below_floor_balance(self) -> None:
        quant = _make_quant(edge=0.10)
        strategy = _make_strategy(signal="YES")
        decision = self.agent.review_trade(self.snapshot, quant, strategy, current_balance=4.99)
        self.assertEqual(decision.execution_decision, "rejected")


if __name__ == "__main__":
    unittest.main()

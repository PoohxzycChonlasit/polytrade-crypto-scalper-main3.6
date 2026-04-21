from __future__ import annotations

import unittest
from unittest.mock import MagicMock, patch

from polymarket.client import OrderReceipt, OrderbookSnapshot, PolymarketClient
from polymarket.gamma_fetcher import GammaMarket
from polymarket.trader import PolymarketTrader, TradeOutcome
from utils.risk_manager import RiskPlan


def _make_gamma_market(market_id: str = "mkt-001", liquidity: float = 5000.0) -> GammaMarket:
    return GammaMarket(
        market_id=market_id,
        question="Will X happen?",
        volume=10000.0,
        liquidity=liquidity,
        end_date_iso="2026-12-31T00:00:00Z",
    )


def _make_orchestrator_result(decision: str, confidence: float = 0.70) -> MagicMock:
    result = MagicMock()
    result.decision = decision
    result.confidence = confidence
    return result


def _make_risk_plan(position_size: float = 0.05) -> RiskPlan:
    return RiskPlan(
        account_balance=10_000.0,
        entry_price=0.50,
        stop_loss_price=0.49,
        risk_amount=100.0,
        kelly_fraction=0.20,
        capped_fraction=0.20,
        position_size=position_size,
        notional_size=position_size * 0.50,
    )


class PolymarketClientStubTests(unittest.TestCase):
    """Unit tests for PolymarketClient that do not require py-clob-client."""

    def test_connect_skips_when_paper_trading(self) -> None:
        client = PolymarketClient()
        trader = PolymarketTrader()
        # Paper trading should not call connect() on the CLOB.
        trader.settings = MagicMock()
        trader.settings.paper_trading = True
        trader._ensure_connected()
        self.assertTrue(trader._connected)

    def test_place_limit_order_raises_on_invalid_side(self) -> None:
        client = PolymarketClient()
        client._client = MagicMock()
        with self.assertRaises(ValueError):
            client.place_limit_order(token_id="tok", price=0.50, size=10.0, side="HOLD")

    def test_place_limit_order_raises_on_zero_price(self) -> None:
        client = PolymarketClient()
        client._client = MagicMock()
        with self.assertRaises(ValueError):
            client.place_limit_order(token_id="tok", price=0.0, size=10.0, side="BUY")

    def test_cancel_order_returns_false_on_exception(self) -> None:
        client = PolymarketClient()
        mock_clob = MagicMock()
        mock_clob.cancel.side_effect = RuntimeError("Network error")
        client._client = mock_clob
        result = client.cancel_order("order-123")
        self.assertFalse(result)


class PolymarketTraderPaperModeTests(unittest.TestCase):
    """Tests for PolymarketTrader in paper-trading mode (no live API calls)."""

    def _make_trader(self) -> PolymarketTrader:
        trader = PolymarketTrader()
        trader.settings = MagicMock()
        trader.settings.paper_trading = True
        trader.settings.account_balance = 10_000.0
        trader.settings.max_risk_per_trade = 0.01
        trader.settings.default_stop_loss_pct = 0.02
        trader.settings.kelly_fraction_cap = 0.25
        trader.settings.crypto_pairs = ["BTC/USDT"]
        return trader

    def test_run_single_cycle_skips_when_no_markets(self) -> None:
        trader = self._make_trader()
        with patch.object(trader.gamma, "fetch_markets", return_value=[]):
            outcomes = trader.run_single_cycle()
        self.assertEqual(outcomes, [])

    def test_run_single_cycle_skips_when_decision_is_hold(self) -> None:
        trader = self._make_trader()
        market = _make_gamma_market()
        orchestrator_result = _make_orchestrator_result("hold")

        with patch.object(trader.gamma, "fetch_markets", return_value=[market]), \
             patch.object(trader.orchestrator, "run", return_value=orchestrator_result):
            outcomes = trader.run_single_cycle()

        self.assertEqual(len(outcomes), 1)
        self.assertTrue(outcomes[0].skipped)
        self.assertIn("hold", outcomes[0].skip_reason)

    def test_run_single_cycle_paper_order_on_buy_decision(self) -> None:
        trader = self._make_trader()
        market = _make_gamma_market()
        orchestrator_result = _make_orchestrator_result("buy", confidence=0.75)

        with patch.object(trader.gamma, "fetch_markets", return_value=[market]), \
             patch.object(trader.orchestrator, "run", return_value=orchestrator_result):
            outcomes = trader.run_single_cycle()

        self.assertEqual(len(outcomes), 1)
        outcome = outcomes[0]
        self.assertFalse(outcome.skipped)
        self.assertIsNotNone(outcome.receipt)
        self.assertEqual(outcome.receipt.status, "paper")
        self.assertTrue(outcome.receipt.order_id.startswith("paper-"))

    def test_run_single_cycle_paper_order_on_sell_decision(self) -> None:
        trader = self._make_trader()
        market = _make_gamma_market()
        orchestrator_result = _make_orchestrator_result("sell", confidence=0.65)

        with patch.object(trader.gamma, "fetch_markets", return_value=[market]), \
             patch.object(trader.orchestrator, "run", return_value=orchestrator_result):
            outcomes = trader.run_single_cycle()

        self.assertEqual(len(outcomes), 1)
        outcome = outcomes[0]
        self.assertFalse(outcome.skipped)
        self.assertEqual(outcome.receipt.side, "SELL")

    def test_run_single_cycle_skips_on_zero_position_size(self) -> None:
        trader = self._make_trader()
        market = _make_gamma_market()
        orchestrator_result = _make_orchestrator_result("buy", confidence=0.50)
        zero_plan = _make_risk_plan(position_size=0.0)

        with patch.object(trader.gamma, "fetch_markets", return_value=[market]), \
             patch.object(trader.orchestrator, "run", return_value=orchestrator_result), \
             patch.object(trader.order_manager, "build_order_plan", return_value=zero_plan):
            outcomes = trader.run_single_cycle()

        self.assertEqual(len(outcomes), 1)
        self.assertTrue(outcomes[0].skipped)
        self.assertIn("zero", outcomes[0].skip_reason.lower())

    def test_run_single_cycle_handles_market_analysis_exception(self) -> None:
        trader = self._make_trader()
        market = _make_gamma_market()

        with patch.object(trader.gamma, "fetch_markets", return_value=[market]), \
             patch.object(trader.orchestrator, "run", side_effect=RuntimeError("AI failure")):
            outcomes = trader.run_single_cycle()

        # Exception is caught internally — cycle returns empty list, not a crash.
        self.assertEqual(outcomes, [])

    def test_select_markets_sorts_by_liquidity(self) -> None:
        trader = self._make_trader()
        low = _make_gamma_market("low", liquidity=100.0)
        high = _make_gamma_market("high", liquidity=9000.0)
        mid = _make_gamma_market("mid", liquidity=3000.0)

        with patch.object(trader.gamma, "fetch_markets", return_value=[low, high, mid]):
            selected = trader._select_markets(top_n=2)

        self.assertEqual(len(selected), 2)
        self.assertEqual(selected[0].market_id, "high")
        self.assertEqual(selected[1].market_id, "mid")

    def test_select_markets_returns_empty_on_fetch_failure(self) -> None:
        trader = self._make_trader()
        with patch.object(trader.gamma, "fetch_markets", side_effect=Exception("timeout")):
            selected = trader._select_markets()
        self.assertEqual(selected, [])


class TradeOutcomeTests(unittest.TestCase):
    def test_skipped_outcome_has_no_receipt(self) -> None:
        outcome = TradeOutcome(
            market_id="mkt-x",
            question="Test?",
            decision="hold",
            confidence=0.40,
            risk_plan=None,
            receipt=None,
            skipped=True,
            skip_reason="Low confidence.",
        )
        self.assertIsNone(outcome.receipt)
        self.assertTrue(outcome.skipped)

    def test_executed_outcome_has_receipt(self) -> None:
        receipt = OrderReceipt(
            order_id="ord-001",
            status="paper",
            token_id="mkt-x",
            price=0.55,
            size=0.05,
            side="BUY",
        )
        outcome = TradeOutcome(
            market_id="mkt-x",
            question="Test?",
            decision="buy",
            confidence=0.70,
            risk_plan=_make_risk_plan(),
            receipt=receipt,
            skipped=False,
            skip_reason="",
        )
        self.assertFalse(outcome.skipped)
        self.assertEqual(outcome.receipt.order_id, "ord-001")


if __name__ == "__main__":
    unittest.main()

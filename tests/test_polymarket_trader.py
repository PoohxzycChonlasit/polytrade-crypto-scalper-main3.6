from __future__ import annotations

import unittest
from types import SimpleNamespace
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


def _make_risk_plan(position_size: float = 0.05) -> RiskPlan:
    return RiskPlan(
        account_balance=10_000.0,
        entry_price=0.50,
        stop_loss_price=0.49,
        take_profit_price=0.53,
        partial_tp_price=0.515,
        risk_amount=100.0,
        kelly_fraction=0.20,
        capped_fraction=0.20,
        position_size=position_size,
        notional_size=position_size * 0.50,
        stop_loss_pct=0.02,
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
        trader.settings = SimpleNamespace(
            paper_trading=True,
            account_balance=10_000.0,
            max_risk_per_trade=0.01,
            default_stop_loss_pct=0.02,
            kelly_fraction_cap=0.25,
            crypto_pairs=["BTC/USDT"],
            bankroll_floor=5.0,
        )
        return trader

    def test_run_single_cycle_skips_when_no_markets(self) -> None:
        trader = self._make_trader()
        with patch.object(trader, "_select_markets", return_value=[]), \
             patch.object(trader, "_ensure_connected", return_value=None), \
             patch.object(trader, "update_dashboard_status", return_value=None):
            outcomes = trader.run_single_cycle()
        self.assertEqual(outcomes, [])

    def test_run_single_cycle_returns_skipped_signal_outcome(self) -> None:
        trader = self._make_trader()
        market = _make_gamma_market()
        skipped = TradeOutcome(
            market_id=market.market_id, question=market.question,
            decision="skip", confidence=0.0, risk_plan=None, receipt=None,
            skipped=True, skip_reason="no_signal: no_strategy_met_threshold",
        )

        with patch.object(trader, "_select_markets", return_value=[market]), \
             patch.object(trader, "_ensure_connected", return_value=None), \
             patch.object(trader, "_analyze_market", return_value=skipped), \
             patch.object(trader, "update_dashboard_status", return_value=None):
            outcomes = trader.run_single_cycle()

        self.assertEqual(len(outcomes), 1)
        self.assertTrue(outcomes[0].skipped)
        self.assertIn("no_signal", outcomes[0].skip_reason)

    def test_submit_order_returns_paper_buy_receipt(self) -> None:
        trader = self._make_trader()

        receipt = trader._submit_order("pm-5m-btc", side="BUY", price=0.51, size=2.0)

        self.assertIsNotNone(receipt)
        self.assertEqual(receipt.status, "paper")
        self.assertEqual(receipt.side, "BUY")
        self.assertTrue(receipt.order_id.startswith("paper-"))

    def test_submit_order_returns_paper_sell_receipt(self) -> None:
        trader = self._make_trader()

        receipt = trader._submit_order("pm-5m-btc", side="SELL", price=0.49, size=2.0)

        self.assertIsNotNone(receipt)
        self.assertEqual(receipt.side, "SELL")

    def test_run_single_cycle_skips_on_zero_position_size_outcome(self) -> None:
        trader = self._make_trader()
        market = _make_gamma_market()
        zero_plan = _make_risk_plan(position_size=0.0)
        skipped = TradeOutcome(
            market_id=market.market_id, question=market.question,
            decision="buy", confidence=0.50, risk_plan=zero_plan, receipt=None,
            skipped=True, skip_reason="Risk plan returned zero position size -- skipping.",
        )

        with patch.object(trader, "_select_markets", return_value=[market]), \
             patch.object(trader, "_ensure_connected", return_value=None), \
             patch.object(trader, "_analyze_market", return_value=skipped), \
             patch.object(trader, "update_dashboard_status", return_value=None):
            outcomes = trader.run_single_cycle()

        self.assertEqual(len(outcomes), 1)
        self.assertTrue(outcomes[0].skipped)
        self.assertIn("zero", outcomes[0].skip_reason.lower())

    def test_run_single_cycle_handles_market_analysis_exception(self) -> None:
        trader = self._make_trader()
        market = _make_gamma_market()

        with patch.object(trader, "_select_markets", return_value=[market]), \
             patch.object(trader, "_ensure_connected", return_value=None), \
             patch.object(trader, "_analyze_market", side_effect=RuntimeError("signal failure")), \
             patch.object(trader, "update_dashboard_status", return_value=None):
            outcomes = trader.run_single_cycle()

        # Exception is caught internally — cycle returns empty list, not a crash.
        self.assertEqual(outcomes, [])

    def test_select_markets_returns_active_btc_market(self) -> None:
        trader = self._make_trader()

        with patch.object(trader.gamma, "get_current_5min_market", return_value=None):
            selected = trader._select_markets(top_n=2)

        self.assertEqual(len(selected), 1)
        self.assertEqual(selected[0].market_id, "pm-5m-btc")

    def test_select_markets_caches_real_token_ids(self) -> None:
        trader = self._make_trader()
        market = SimpleNamespace(yes_token_id="yes-token", no_token_id="no-token")

        with patch.object(trader.gamma, "get_current_5min_market", return_value=market):
            selected = trader._select_markets()

        self.assertEqual(selected[0].market_id, "pm-5m-btc")
        self.assertEqual(trader._real_token_ids["BTC"], ("yes-token", "no-token"))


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

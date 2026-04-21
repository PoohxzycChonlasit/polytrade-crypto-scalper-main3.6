from __future__ import annotations

from datetime import UTC, datetime
import unittest
from unittest.mock import patch

import pandas as pd

from ai_agents.data_agent import DataAgent
from polymarket.gamma_fetcher import GammaMarket


class DataAgentTests(unittest.TestCase):
    def setUp(self) -> None:
        self.agent = DataAgent()
        self.candles = pd.DataFrame(
            [
                {
                    "timestamp": datetime(2026, 4, 16, 9, minute, tzinfo=UTC),
                    "open": 100.0 + minute,
                    "high": 101.0 + minute,
                    "low": 99.0 + minute,
                    "close": 100.5 + minute,
                    "volume": 10_000.0 + minute,
                }
                for minute in range(60)
            ]
        )

    def test_collect_market_snapshot_returns_ok_with_shared_candles(self) -> None:
        with patch.object(self.agent.crypto_fetcher, "fetch_snapshot") as mock_snapshot, patch.object(
            self.agent.crypto_fetcher,
            "fetch_candles",
            return_value=self.candles,
        ), patch.object(
            self.agent.gamma_fetcher,
            "fetch_markets",
            return_value=[GammaMarket("1", "Test market", 123.0, 456.0, "2026-12-31T00:00:00Z")],
        ):
            mock_snapshot.return_value.symbol = "BTC/USDT"
            mock_snapshot.return_value.source = "binance"
            mock_snapshot.return_value.timestamp_utc = datetime.now(tz=UTC).isoformat().replace("+00:00", "Z")
            mock_snapshot.return_value.last_price = 100.0
            mock_snapshot.return_value.bid = 99.9
            mock_snapshot.return_value.ask = 100.1
            mock_snapshot.return_value.spread = 0.2
            mock_snapshot.return_value.volume = 1_000_000.0
            mock_snapshot.return_value.open_interest = None

            snapshot = self.agent.collect_market_snapshot(symbol="BTC/USDT", objective="Test objective")

        self.assertEqual(snapshot.quality_flag, "ok")
        self.assertEqual(len(snapshot.candles), 60)
        self.assertIn("Fetched 60 candles", " ".join(snapshot.notes))
        self.assertIn("Top Gamma market:", " ".join(snapshot.notes))

    def test_collect_market_snapshot_returns_incomplete_when_fetch_fails(self) -> None:
        with patch.object(self.agent.crypto_fetcher, "fetch_snapshot", side_effect=RuntimeError("boom")), patch.object(
            self.agent.gamma_fetcher,
            "fetch_markets",
            return_value=[],
        ):
            snapshot = self.agent.collect_market_snapshot(symbol="BTC/USDT", objective="Test objective")

        self.assertEqual(snapshot.quality_flag, "incomplete")
        self.assertEqual(len(snapshot.candles), 0)
        self.assertIn("Crypto fetch failed: boom", " ".join(snapshot.notes))


if __name__ == "__main__":
    unittest.main()

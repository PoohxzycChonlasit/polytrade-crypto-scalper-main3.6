from __future__ import annotations

from datetime import UTC, datetime, timedelta
import unittest

import pandas as pd

from ai_agents.data_agent import MarketSnapshot
from ai_agents.quant_agent import QuantAgent


class QuantAgentTests(unittest.TestCase):
    def setUp(self) -> None:
        self.agent = QuantAgent()
        base_time = datetime(2026, 4, 16, 0, 0, tzinfo=UTC)
        self.candles = pd.DataFrame(
            [
                {
                    "timestamp": base_time + timedelta(minutes=5 * index),
                    "open": 100.0 + (index * 0.1),
                    "high": 100.5 + (index * 0.1),
                    "low": 99.5 + (index * 0.1),
                    "close": 100.1 + (index * 0.12),
                    "volume": 1_000.0 + (index * 5),
                }
                for index in range(120)
            ]
        )

    def test_evaluate_snapshot_uses_shared_candles(self) -> None:
        snapshot = MarketSnapshot(
            symbol="BTC/USDT",
            source="binance",
            timestamp_utc=datetime.now(tz=UTC).isoformat().replace("+00:00", "Z"),
            last_price=114.0,
            bid=113.9,
            ask=114.1,
            spread=0.2,
            volume=2_000_000.0,
            open_interest=None,
            quality_flag="ok",
            notes=[],
            candles=self.candles,
        )

        evaluation = self.agent.evaluate_snapshot(snapshot)

        self.assertGreaterEqual(evaluation.true_probability, 0.35)
        self.assertLessEqual(evaluation.true_probability, 0.70)
        self.assertTrue(any("shared candle context" in note for note in evaluation.model_notes))

    def test_evaluate_snapshot_returns_neutral_on_bad_quality(self) -> None:
        snapshot = MarketSnapshot(
            symbol="BTC/USDT",
            source="binance",
            timestamp_utc=datetime.now(tz=UTC).isoformat().replace("+00:00", "Z"),
            last_price=0.0,
            bid=0.0,
            ask=0.0,
            spread=0.0,
            volume=0.0,
            open_interest=None,
            quality_flag="incomplete",
            notes=[],
            candles=pd.DataFrame(columns=["timestamp", "open", "high", "low", "close", "volume"]),
        )

        evaluation = self.agent.evaluate_snapshot(snapshot)

        self.assertEqual(evaluation.true_probability, 0.50)
        self.assertEqual(evaluation.edge, 0.0)
        self.assertEqual(evaluation.confidence, 0.10)


if __name__ == "__main__":
    unittest.main()

from __future__ import annotations

from datetime import UTC, datetime, timedelta
import unittest

import pandas as pd

from ai_agents.data_agent import MarketSnapshot
from ai_agents.strategy_agent import StrategyAgent


class StrategyAgentTests(unittest.TestCase):
    def setUp(self) -> None:
        self.agent = StrategyAgent()
        base_time = datetime(2026, 4, 16, 0, 0, tzinfo=UTC)
        rows: list[dict[str, object]] = []
        close = 100.0
        for index in range(120):
            close += 0.3 if index > 100 else 0.1
            rows.append(
                {
                    "timestamp": base_time + timedelta(minutes=5 * index),
                    "open": close - 0.2,
                    "high": close + 0.4,
                    "low": close - 0.5,
                    "close": close,
                    "volume": 200.0 if index < 119 else 800.0,
                }
            )
        self.candles = pd.DataFrame(rows)

    def test_assess_setup_uses_shared_candle_context(self) -> None:
        snapshot = MarketSnapshot(
            symbol="BTC/USDT",
            source="binance",
            timestamp_utc=datetime.now(tz=UTC).isoformat().replace("+00:00", "Z"),
            last_price=float(self.candles.iloc[-1]["close"]),
            bid=float(self.candles.iloc[-1]["close"]) - 0.1,
            ask=float(self.candles.iloc[-1]["close"]) + 0.1,
            spread=0.2,
            volume=1_500_000.0,
            open_interest=None,
            quality_flag="ok",
            notes=[],
            candles=self.candles,
        )

        assessment = self.agent.assess_setup(snapshot)

        self.assertIn(assessment.signal, {"long", "wait", "flat"})
        self.assertTrue(any("shared candle context" in note for note in assessment.backtest_notes))
        self.assertGreaterEqual(assessment.setup_quality, 0.0)
        self.assertLessEqual(assessment.setup_quality, 0.99)

    def test_assess_setup_rejects_bad_quality(self) -> None:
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

        assessment = self.agent.assess_setup(snapshot)

        self.assertEqual(assessment.signal, "wait")
        self.assertEqual(assessment.setup_quality, 0.10)


if __name__ == "__main__":
    unittest.main()

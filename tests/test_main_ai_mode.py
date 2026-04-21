from __future__ import annotations

import io
import json
from datetime import UTC, datetime
import unittest
from unittest.mock import patch

import pandas as pd

import main
from ai_agents.data_agent import MarketSnapshot
from config.settings import get_settings


class MainAiModeTests(unittest.TestCase):
    def test_run_ai_mode_prints_valid_json(self) -> None:
        snapshot = MarketSnapshot(
            symbol="BTC/USDT",
            source="binance",
            timestamp_utc=datetime.now(tz=UTC).isoformat().replace("+00:00", "Z"),
            last_price=100.0,
            bid=99.9,
            ask=100.1,
            spread=0.2,
            volume=1_000_000.0,
            open_interest=None,
            quality_flag="ok",
            notes=["mocked snapshot"],
            price_to_beat=100.0,
            candles=pd.DataFrame(
                [
                    {
                        "timestamp": datetime.now(tz=UTC),
                        "open": 100.0,
                        "high": 101.0,
                        "low": 99.0,
                        "close": 100.0,
                        "volume": 1_000.0,
                    }
                    for _ in range(120)
                ]
            ),
        )
        orchestrator = main.PolyTradeOrchestrator()

        with patch.object(orchestrator.data_agent, "collect_market_snapshot", return_value=snapshot), patch.object(
            main,
            "PolyTradeOrchestrator",
            return_value=orchestrator,
        ), patch("sys.stdout", new_callable=io.StringIO) as stdout:
            exit_code = main.run_ai_mode("Test objective")

        payload = json.loads(stdout.getvalue())
        self.assertEqual(exit_code, 0)
        self.assertIn("decision", payload)
        self.assertEqual(len(payload["responses"]), 5)

    def test_main_ai_orchestrator_mode_returns_zero(self) -> None:
        with patch("sys.argv", ["main.py", "--mode", "ai-orchestrator", "--objective", "Test objective"]), patch.object(
            main,
            "setup_logger",
        ), patch.object(main, "run_ai_mode", return_value=0) as run_ai_mode_mock:
            exit_code = main.main()

        self.assertEqual(exit_code, 0)
        run_ai_mode_mock.assert_called_once_with("Test objective")


if __name__ == "__main__":
    unittest.main()

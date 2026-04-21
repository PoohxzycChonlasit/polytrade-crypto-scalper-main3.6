import argparse
import logging
from pathlib import Path

import numpy as np
import pandas as pd

LOGGER = logging.getLogger(__name__)

# The 7 prominent 5M crypto markets on Polymarket
CRYPTO_ASSETS = ["BTC", "ETH", "SOL", "XRP", "DOGE", "HYPE", "BNB"]

def generate_multi_asset_mock_data(start_date: str, end_date: str, output_dir: Path) -> None:
    LOGGER.info(f"Generating mock Multi-Asset Polymarket data from {start_date} to {end_date}")
    dates = pd.date_range(start=start_date, end=end_date, freq="5min", tz="UTC")
    
    # Removed the MAX_CANDLES cap to support 90-180 days historical backtests
    # as requested (e.g., 180 days = 51,840 candles).
        
    np.random.seed(42)
    output_dir.mkdir(parents=True, exist_ok=True)
    
    for symbol in CRYPTO_ASSETS:
        steps = np.random.normal(loc=0.0, scale=0.015, size=len(dates))
        path = np.cumsum(steps)
        probabilities = 1 / (1 + np.exp(-path))
        noise = np.random.normal(0, 0.005, len(dates))
        probabilities = np.clip(probabilities + noise, 0.01, 0.99)
        
        # Base prices for realism
        bases = {"BTC": 90000, "ETH": 3500, "SOL": 180, "XRP": 1.2, "DOGE": 0.3, "HYPE": 10, "BNB": 600}
        volatilities = {"BTC": 10, "ETH": 5, "SOL": 1.5, "XRP": 0.01, "DOGE": 0.002, "HYPE": 0.5, "BNB": 2.0}
        
        base = bases.get(symbol, 100)
        vol = volatilities.get(symbol, 1.0)
        
        asset_path = np.cumsum(np.random.normal(0, vol, len(dates))) + base
        asset_open = asset_path
        asset_close = asset_path + np.random.normal(0, vol * 0.5, len(dates))
        
        df = pd.DataFrame({
            "date": dates,
            "open": asset_open,
            "close": asset_close,
            "polymarket_implied_probability": probabilities
        })
        
        out_file = output_dir / f"polymarket_mock_data_{symbol}.csv"
        df.to_csv(out_file, index=False)
        LOGGER.info(f"Mock data saved to {out_file} ({len(df)} rows)")

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    parser = argparse.ArgumentParser()
    parser.add_argument("--start", default="2025-01-01", help="Start date (YYYY-MM-DD)")
    parser.add_argument("--end", default="2025-03-01", help="End date (YYYY-MM-DD)")
    parser.add_argument(
        "--output-dir", 
        default="crypto_scalper/backtest_results",
        help="Output CSV directory"
    )
    args = parser.parse_args()
    
    generate_multi_asset_mock_data(args.start, args.end, Path(args.output_dir))

import logging
from pathlib import Path
from typing import Optional, Dict

LOGGER = logging.getLogger(__name__)


class MLPredictor:
    """
    XGBoost Predictor for 5-minute Polymarket outcomes.
    Predicts the probability of YES winning based on market features.
    """

    FEATURES = [
        "momentum_pct",
        "orderbook_imbalance",
        "log_volatility",
        "log_price_strike",
        "time_to_expiry_norm",
        "yes_ask",
        "no_ask",
        "bid_ask_spread",
        "mid_price",
        "cvd_60s_norm",
        "vpin_score",
    ]

    def __init__(self, models_dir: str | Path = "models"):
        self.models_dir = Path(models_dir)
        self.models_dir.mkdir(exist_ok=True)
        self.models: Dict[str, any] = {}
        self.xgboost_available = False

        try:
            import xgboost as xgb
            self.xgboost_available = True
            self.xgb = xgb
            self._load_models()
        except ImportError:
            LOGGER.warning("XGBoost is not installed. ML predictions will be disabled.")
            LOGGER.warning("Run: pip install xgboost")

    def _load_models(self) -> None:
        """Loads trained models for each asset if they exist."""
        if not self.xgboost_available:
            return
        for model_file in self.models_dir.glob("*.json"):
            asset = model_file.stem.upper()
            try:
                booster = self.xgb.Booster()
                booster.load_model(str(model_file))
                self.models[asset] = booster
                LOGGER.info("[MLPredictor] Loaded model for %s from %s", asset, model_file)
            except Exception as exc:
                LOGGER.warning("[MLPredictor] Failed to load model %s: %s", model_file, exc)

    def is_ready(self, asset: str) -> bool:
        """Returns True if a trained model is available for this asset."""
        return self.xgboost_available and asset.upper() in self.models

    def predict_prob_yes(
        self,
        asset: str,
        momentum_pct: float,
        orderbook_imbalance: float,
        log_volatility: float,
        log_price_strike: float,
        time_to_expiry_norm: float,
        yes_ask: float,
        no_ask: float,
        bid_ask_spread: float,
        mid_price: float,
        cvd_60s_norm: float,
        vpin_score: float,
    ) -> Optional[float]:
        """Returns predicted P(YES) in [0, 1], or None if model not ready."""
        if not self.is_ready(asset):
            return None
        try:
            import numpy as np
            features = np.array([[
                momentum_pct, orderbook_imbalance, log_volatility,
                log_price_strike, time_to_expiry_norm, yes_ask, no_ask,
                bid_ask_spread, mid_price, cvd_60s_norm, vpin_score,
            ]], dtype=np.float32)
            dmatrix = self.xgb.DMatrix(features, feature_names=self.FEATURES)
            prob = float(self.models[asset.upper()].predict(dmatrix)[0])
            return max(0.0, min(1.0, prob))
        except Exception as exc:
            LOGGER.warning("[MLPredictor] Prediction failed for %s: %s", asset, exc)
            return None

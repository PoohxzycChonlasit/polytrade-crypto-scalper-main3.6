"""
Realtime counter-momentum signal for Polymarket 5-min markets.

Mirrors _compute_signal() in backtester_5m.py exactly — same thresholds,
same indicator math, same scoring. No AI dependency.

Usage:
    from polymarket.signal import compute_realtime_signal
    result = compute_realtime_signal("BTC")
    # result.side == "YES" | "NO" | "SKIP"
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from datetime import datetime, timezone

import httpx
import pandas as pd

LOGGER = logging.getLogger(__name__)

_CB_URL = "https://api.exchange.coinbase.com/products/{pair}/candles"
_PAIR_MAP = {
    "BTC":  "BTC-USD",
    "ETH":  "ETH-USD",
    "SOL":  "SOL-USD",
    "XRP":  "XRP-USD",
    "DOGE": "DOGE-USD",
    "BNB":  "BNB-USD",
    "HYPE": "HYPE-USD",
}

# ── Strategy parameters (must match backtester_5m.py) ─────────────────────────
_EMA_FAST      = 9
_EMA_SLOW      = 21
_RSI_LEN       = 14
_VOL_BARS      = 20
_MIN_RSI       = 35
_MAX_RSI       = 78
_MIN_VOL_RATIO = 0.4
_MOM_LOWER     = 0.40   # below this: no edge (skip)
_MOM_UPPER     = 1.00   # above this: trend continues, don't fade
_THRESHOLD     = 0.50   # minimum composite score to trade
_WARMUP        = max(_EMA_SLOW, _RSI_LEN, _VOL_BARS) + 5   # = 26 candles

# Validated backtest stats (60-day, 519 trades) — used for Kelly sizing
BACKTEST_WIN_RATE = 0.559
BACKTEST_EDGE     = BACKTEST_WIN_RATE - 0.50   # 0.059


@dataclass
class SignalResult:
    asset:        str
    side:         str    # "YES" | "NO" | "SKIP"
    score:        float  # composite signal score (0.50–0.95)
    momentum_pct: float  # 3-candle price momentum at decision time
    rsi:          float
    vol_ratio:    float
    skip_reason:  str


def _fetch_candles(asset: str, n: int = 100) -> pd.DataFrame:
    """Fetch last n 5-min candles from Coinbase Exchange. One API call, no pagination."""
    pair    = _PAIR_MAP.get(asset.upper(), f"{asset.upper()}-USD")
    url     = _CB_URL.format(pair=pair)
    end_ts  = int(time.time())
    start_ts = end_ts - n * 300

    with httpx.Client(timeout=10.0) as client:
        resp = client.get(url, params={
            "granularity": 300,
            "start": datetime.fromtimestamp(start_ts, tz=timezone.utc).isoformat(),
            "end":   datetime.fromtimestamp(end_ts,   tz=timezone.utc).isoformat(),
        })
        resp.raise_for_status()
        rows = resp.json()

    if not rows:
        return pd.DataFrame()

    df = pd.DataFrame(rows, columns=["time", "low", "high", "open", "close", "volume"])
    df["time"] = df["time"].astype(int)
    return (
        df.sort_values("time")
        .drop_duplicates("time")
        .reset_index(drop=True)
    )


def _build_indicators(df: pd.DataFrame) -> pd.DataFrame:
    """Compute EMA9/21, RSI14, volume_mean20 — identical to backtester_5m._build_indicators()."""
    df = df.copy()
    df["ema_fast"]    = df["close"].ewm(span=_EMA_FAST, adjust=False).mean()
    df["ema_slow"]    = df["close"].ewm(span=_EMA_SLOW, adjust=False).mean()
    df["volume_mean"] = df["volume"].rolling(window=_VOL_BARS).mean()

    delta  = df["close"].diff()
    gains  = delta.clip(lower=0.0)
    losses = -delta.clip(upper=0.0)
    avg_g  = gains.ewm(alpha=1 / _RSI_LEN, adjust=False).mean()
    avg_l  = losses.ewm(alpha=1 / _RSI_LEN, adjust=False).mean()
    rs     = avg_g / avg_l.replace(0.0, 1e-10)
    df["rsi"] = 100.0 - (100.0 / (1.0 + rs))

    return df.dropna().reset_index(drop=True)


def compute_realtime_signal(asset: str) -> SignalResult:
    """
    Fetch recent Coinbase candles and compute counter-momentum signal.

    Logic is identical to backtester_5m._compute_signal() — same momentum
    bounds (0.40–1.00%), same RSI filter (35–78), same volume filter (0.4x mean),
    same score threshold (0.50).

    Returns SignalResult with side="YES"|"NO"|"SKIP".
    """
    try:
        df = _fetch_candles(asset, n=100)
    except Exception as exc:
        LOGGER.warning("[Signal] %s candle fetch failed: %s", asset, exc)
        return SignalResult(
            asset=asset, side="SKIP", score=0.0, momentum_pct=0.0,
            rsi=50.0, vol_ratio=0.0, skip_reason=f"fetch_error:{exc}",
        )

    if len(df) < _WARMUP:
        return SignalResult(
            asset=asset, side="SKIP", score=0.0, momentum_pct=0.0,
            rsi=50.0, vol_ratio=0.0, skip_reason=f"only_{len(df)}_candles",
        )

    df  = _build_indicators(df)
    idx = len(df) - 1

    if idx < 3:
        return SignalResult(
            asset=asset, side="SKIP", score=0.0, momentum_pct=0.0,
            rsi=50.0, vol_ratio=0.0, skip_reason="insufficient_after_indicators",
        )

    row      = df.iloc[idx]
    prev_row = df.iloc[idx - 1]
    prev2_row = df.iloc[idx - 2]

    rsi_val   = float(row["rsi"])
    rsi_ok    = _MIN_RSI <= rsi_val <= _MAX_RSI
    vol_ratio = float(row["volume"] / row["volume_mean"]) if row["volume_mean"] > 0 else 0.0
    vol_ok    = vol_ratio >= _MIN_VOL_RATIO

    # 3-candle momentum — uses candle closes before current window (no look-ahead)
    price_now  = float(row["open"])
    price_3ago = float(df.iloc[idx - 3]["close"])
    momentum_pct = (price_now - price_3ago) / max(price_3ago, 1.0) * 100.0

    prev_bullish  = float(prev_row["close"])  > float(prev_row["open"])
    prev2_bullish = float(prev2_row["close"]) > float(prev2_row["open"])
    consecutive_up   = prev_bullish and prev2_bullish
    consecutive_down = not prev_bullish and not prev2_bullish

    yes_score = 0.0
    no_score  = 0.0
    abs_mom   = abs(momentum_pct)

    if _MOM_LOWER <= abs_mom < _MOM_UPPER:
        if momentum_pct > _MOM_LOWER:
            # Strong up → mean reversion → bet NO
            no_score += 0.50
            if abs_mom > 0.60:             no_score += 0.10
            if consecutive_up:             no_score += 0.15
            if rsi_ok and rsi_val > 60:   no_score += 0.10
            if vol_ok:                     no_score += 0.10
        else:
            # Strong down → mean reversion → bet YES
            yes_score += 0.50
            if abs_mom > 0.60:             yes_score += 0.10
            if consecutive_down:           yes_score += 0.15
            if rsi_ok and rsi_val < 45:   yes_score += 0.10
            if vol_ok:                     yes_score += 0.10

    LOGGER.info(
        "[Signal] %s | mom=%.3f%% yes=%.2f no=%.2f rsi=%.1f vol=%.2f",
        asset, momentum_pct, yes_score, no_score, rsi_val, vol_ratio,
    )

    if yes_score >= _THRESHOLD and yes_score >= no_score:
        return SignalResult(
            asset=asset, side="YES", score=yes_score,
            momentum_pct=momentum_pct, rsi=rsi_val, vol_ratio=vol_ratio, skip_reason="",
        )

    if no_score >= _THRESHOLD and no_score > yes_score:
        return SignalResult(
            asset=asset, side="NO", score=no_score,
            momentum_pct=momentum_pct, rsi=rsi_val, vol_ratio=vol_ratio, skip_reason="",
        )

    return SignalResult(
        asset=asset, side="SKIP", score=max(yes_score, no_score),
        momentum_pct=momentum_pct, rsi=rsi_val, vol_ratio=vol_ratio,
        skip_reason=f"yes={yes_score:.2f}|no={no_score:.2f}|mom={momentum_pct:.3f}%",
    )

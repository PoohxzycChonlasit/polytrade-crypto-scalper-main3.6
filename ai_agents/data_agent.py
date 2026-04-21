from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime

import pandas as pd

from crypto_scalper.market_data import CryptoMarketDataFetcher
from polymarket.gamma_fetcher import GammaFetcher, GammaMarket

from config.settings import Settings, get_settings


LOGGER = logging.getLogger(__name__)


@dataclass(slots=True)
class MarketSnapshot:
    symbol: str
    source: str
    timestamp_utc: str
    last_price: float
    bid: float
    ask: float
    spread: float
    price_to_beat: float
    volume: float
    open_interest: float | None
    quality_flag: str
    notes: list[str]
    candles: pd.DataFrame = field(repr=False)


class DataAgent:
    """Prepare normalized market data snapshots for downstream agents."""

    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or get_settings()
        self.crypto_fetcher = CryptoMarketDataFetcher(settings=self.settings)
        self.gamma_fetcher = GammaFetcher()

    def collect_market_snapshot(
        self,
        symbol: str,
        objective: str,
        ptb_context: dict[str, float | int | str] | None = None,
    ) -> MarketSnapshot:
        """Return a normalized market snapshot with explicit quality flags.
        
        ptb_context: Optional dict injected by PolymarketTrader with:
            {price_to_beat, current_price, is_above_ptb, seconds_remaining, epoch_start_ts}
        """
        notes = [f"Objective received: {objective}"]
        gamma_market = self._fetch_gamma_context()

        # Inject Polymarket oracle context FIRST so agents always see it
        if ptb_context:
            ptb = ptb_context.get("price_to_beat", 0.0)
            cur = ptb_context.get("current_price", 0.0)
            above = ptb_context.get("is_above_ptb", False)
            secs  = ptb_context.get("seconds_remaining", 0)
            diff_pct = ptb_context.get("price_diff_pct", 0.0)
            direction = "ABOVE" if above else "BELOW"
            notes.append(
                f"[POLYMARKET ORACLE] Price To Beat: ${ptb:,.4f} | "
                f"Oracle Price: ${cur:,.4f} ({direction} {abs(diff_pct):.4f}%) | "
                f"{secs}s remaining in round"
            )

        try:
            crypto_snapshot = self.crypto_fetcher.fetch_snapshot(symbol=symbol)
            candles = self.crypto_fetcher.fetch_candles(symbol=symbol, limit=120)
            notes.append(f"Crypto source={crypto_snapshot.source} timestamp={crypto_snapshot.timestamp_utc}")
            notes.append(f"Fetched {len(candles)} candles for {symbol} on timeframe {self.settings.crypto_timeframe}.")

            # Override last_price with oracle price if available (Polymarket is source of truth)
            last_price = crypto_snapshot.last_price
            source = crypto_snapshot.source
            if ptb_context and ptb_context.get("current_price", 0.0) > 0:
                last_price = float(ptb_context["current_price"])
                source = "coinbase_oracle"
                notes.append(f"Price overridden with Polymarket oracle: ${last_price:,.4f}")

            quality_flag = self._assess_quality(
                timestamp_utc=crypto_snapshot.timestamp_utc,
                last_price=last_price,
                bid=crypto_snapshot.bid,
                ask=crypto_snapshot.ask,
                volume=crypto_snapshot.volume,
                candles=candles,
            )

            if gamma_market is not None:
                notes.append(
                    "Top Gamma market: "
                    f"{gamma_market.question} | liquidity={gamma_market.liquidity:.2f} | volume={gamma_market.volume:.2f}"
                )
            else:
                notes.append("Gamma market context unavailable.")

            snapshot = MarketSnapshot(
                symbol=crypto_snapshot.symbol,
                source=source,
                timestamp_utc=crypto_snapshot.timestamp_utc,
                last_price=last_price,
                bid=crypto_snapshot.bid,
                ask=crypto_snapshot.ask,
                spread=crypto_snapshot.spread,
                price_to_beat=ptb_context.get("price_to_beat", 0.0) if ptb_context else 0.0,
                volume=crypto_snapshot.volume,
                open_interest=crypto_snapshot.open_interest,
                quality_flag=quality_flag,
                notes=notes,
                candles=candles,
            )
            LOGGER.info(
                "Data snapshot prepared | symbol=%s | source=%s | quality=%s | candles=%s",
                snapshot.symbol,
                snapshot.source,
                snapshot.quality_flag,
                len(snapshot.candles),
            )
            return snapshot
        except Exception as exc:
            notes.append(f"Crypto fetch failed: {exc}")
            if gamma_market is not None:
                notes.append(
                    "Gamma fallback context: "
                    f"{gamma_market.question} | liquidity={gamma_market.liquidity:.2f} | volume={gamma_market.volume:.2f}"
                )
            else:
                notes.append("Gamma fallback context unavailable.")

            LOGGER.exception("Failed to collect crypto snapshot | symbol=%s", symbol)
            # Use oracle price if available even in fallback
            fallback_price = float(ptb_context.get("current_price", 0.0)) if ptb_context else 0.0
            return MarketSnapshot(
                symbol=symbol,
                source="coinbase_oracle" if fallback_price > 0 else self.settings.crypto_exchange,
                timestamp_utc=datetime.now(tz=UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
                last_price=fallback_price,
                bid=0.0,
                ask=0.0,
                spread=0.0,
                price_to_beat=float(ptb_context.get("price_to_beat", 0.0)) if ptb_context else 0.0,
                volume=0.0,
                open_interest=None,
                quality_flag="incomplete",
                notes=notes,
                candles=pd.DataFrame(columns=["timestamp", "open", "high", "low", "close", "volume"]),
            )

    def _fetch_gamma_context(self) -> GammaMarket | None:
        try:
            markets = self.gamma_fetcher.fetch_markets(limit=1)
        except Exception:
            LOGGER.exception("Failed to fetch Gamma market context.")
            return None
        return markets[0] if markets else None

    def _assess_quality(
        self,
        timestamp_utc: str,
        last_price: float,
        bid: float,
        ask: float,
        volume: float,
        candles: pd.DataFrame,
    ) -> str:
        now = datetime.now(tz=UTC)
        freshness = now - datetime.fromisoformat(timestamp_utc.replace("Z", "+00:00"))
        if freshness.total_seconds() > 180:
            return "stale"
        if min(last_price, bid, ask, volume) <= 0:
            return "incomplete"
        if ask < bid:
            return "anomalous"
        if candles.empty or len(candles) < 50:
            return "incomplete"
        return "ok"

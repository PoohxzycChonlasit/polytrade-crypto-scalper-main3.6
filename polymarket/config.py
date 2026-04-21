from __future__ import annotations

from dataclasses import dataclass

from config.settings import get_settings


@dataclass(slots=True)
class PolymarketConfig:
    host: str
    gamma_url: str
    ws_url: str
    chain_id: int
    funder: str


def get_polymarket_config() -> PolymarketConfig:
    settings = get_settings()
    return PolymarketConfig(
        host=settings.polymarket_host,
        gamma_url=settings.polymarket_gamma_url,
        ws_url=settings.polymarket_ws_url,
        chain_id=settings.polymarket_chain_id,
        funder=settings.polymarket_funder,
    )

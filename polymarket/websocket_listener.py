from __future__ import annotations

import asyncio
import logging

import websockets

from config.settings import get_settings


LOGGER = logging.getLogger(__name__)


class PolymarketWebSocketListener:
    def __init__(self) -> None:
        self.settings = get_settings()

    async def listen(self) -> None:
        LOGGER.info("Connecting to Polymarket WebSocket: %s", self.settings.polymarket_ws_url)
        async with websockets.connect(self.settings.polymarket_ws_url) as websocket:
            async for message in websocket:
                LOGGER.debug("Received Polymarket message: %s", message)

    def run(self) -> None:
        asyncio.run(self.listen())

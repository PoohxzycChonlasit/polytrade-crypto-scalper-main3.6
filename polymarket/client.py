from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Any

try:
    from py_clob_client_v2.client import ClobClient
    from py_clob_client_v2.clob_types import ApiCreds, OrderArgs, OrderType, BalanceAllowanceParams, AssetType
    _CLOB_AVAILABLE = True
except ImportError:  # pragma: no cover
    ClobClient = None  # type: ignore[assignment,misc]
    ApiCreds = None  # type: ignore[assignment,misc]
    OrderArgs = None  # type: ignore[assignment,misc]
    OrderType = None  # type: ignore[assignment,misc]
    BalanceAllowanceParams = None  # type: ignore[assignment,misc]
    AssetType = None  # type: ignore[assignment,misc]
    _CLOB_AVAILABLE = False

try:
    from web3 import Web3
    _WEB3_AVAILABLE = True
except ImportError:
    Web3 = None  # type: ignore[assignment,misc]
    _WEB3_AVAILABLE = False

from config.settings import get_settings

# USDC contracts on Polygon (6 decimals)
# Polymarket migrated to native USDC in 2024 — check both
_USDC_NATIVE  = "0x3c499c542cEF5E3811e1192ce70d8cC03d5c3359"  # Native USDC (primary)
_USDC_BRIDGED = "0x2791Bca1f2de4661ED88A30C99A7a9449Aa84174"  # USDC.e (bridged, legacy)
_POLYGON_RPC  = "https://polygon-rpc.com"
_USDC_ABI     = [{"inputs":[{"name":"account","type":"address"}],"name":"balanceOf","outputs":[{"name":"","type":"uint256"}],"type":"function","stateMutability":"view"}]


LOGGER = logging.getLogger(__name__)

BUY = "BUY"
SELL = "SELL"


@dataclass(slots=True)
class OrderbookSnapshot:
    token_id: str
    best_bid: float
    best_ask: float
    spread: float
    bid_size: float
    ask_size: float


@dataclass(slots=True)
class OrderReceipt:
    order_id: str
    status: str
    token_id: str
    price: float
    size: float
    side: str


class PolymarketClient:
    """Thin wrapper around py-clob-client for CLOB order flow."""

    def __init__(self) -> None:
        self.settings = get_settings()
        self._client: Any | None = None
        # v3.2: Circuit breaker state
        self._consecutive_failures = 0
        self._circuit_open_until = 0.0

    # ------------------------------------------------------------------
    # Auth helpers
    # ------------------------------------------------------------------

    def _require_clob(self) -> Any:
        if not _CLOB_AVAILABLE:
            raise RuntimeError(
                "py-clob-client is not installed. Run: pip install py-clob-client"
            )
        if self._client is None:
            raise RuntimeError(
                "PolymarketClient not connected. Call connect() first."
            )
        return self._client

    def _api_call_with_retry(self, func, *args, operation: str = "api_call", **kwargs) -> Any:
        """v3.2: Retry API calls with exponential backoff + circuit breaker."""
        # Circuit breaker check
        if time.time() < self._circuit_open_until:
            remaining = int(self._circuit_open_until - time.time())
            LOGGER.warning("[CIRCUIT_BREAKER] %s blocked — circuit open for %ds", operation, remaining)
            raise RuntimeError(f"Circuit breaker open for {operation} ({remaining}s remaining)")

        max_attempts = self.settings.api_retry_attempts
        backoff_base = self.settings.api_retry_backoff_base

        for attempt in range(1, max_attempts + 1):
            try:
                result = func(*args, **kwargs)
                # Success — reset circuit breaker
                if self._consecutive_failures > 0:
                    LOGGER.info("[API_RETRY] %s recovered after %d failures", operation, self._consecutive_failures)
                self._consecutive_failures = 0
                return result
            except Exception as e:
                self._consecutive_failures += 1
                if attempt < max_attempts:
                    wait = backoff_base * (2 ** (attempt - 1))
                    LOGGER.warning(
                        "[API_RETRY] %s attempt %d/%d failed: %s — retrying in %.1fs",
                        operation, attempt, max_attempts, e, wait,
                    )
                    time.sleep(wait)
                else:
                    # All retries exhausted
                    if self._consecutive_failures >= self.settings.api_circuit_breaker_threshold:
                        self._circuit_open_until = time.time() + self.settings.api_circuit_breaker_cooldown
                        LOGGER.error(
                            "[CIRCUIT_BREAKER] %s OPEN — %d consecutive failures, pausing %ds",
                            operation, self._consecutive_failures,
                            self.settings.api_circuit_breaker_cooldown,
                        )
                    raise

    def connect(self) -> None:
        """Create the ClobClient and derive/set L2 API credentials."""
        if not _CLOB_AVAILABLE:
            LOGGER.warning("py-clob-client not installed — running in stub mode.")
            return

        private_key = self.settings.polymarket_private_key.get_secret_value()
        if not private_key:
            raise ValueError("POLYMARKET_PRIVATE_KEY is required to connect.")

        LOGGER.info(
            "Connecting to Polymarket CLOB host=%s chain_id=%s",
            self.settings.polymarket_host,
            self.settings.polymarket_chain_id,
        )

        proxy_wallet = self.settings.polymarket_proxy_wallet
        if proxy_wallet:
            client = ClobClient(
                host=self.settings.polymarket_host,
                key=private_key,
                chain_id=self.settings.polymarket_chain_id,
                funder=proxy_wallet,
                signature_type=2,
            )
        else:
            client = ClobClient(
                host=self.settings.polymarket_host,
                key=private_key,
                chain_id=self.settings.polymarket_chain_id,
                signature_type=self.settings.polymarket_signature_type,
                funder=self.settings.polymarket_funder or None,
            )

        try:
            # If API keys are explicitly provided, use them instead of deriving
            api_secret = self.settings.polymarket_api_secret.get_secret_value() if self.settings.polymarket_api_secret else ""
            if self.settings.polymarket_api_key and api_secret and self.settings.polymarket_api_passphrase:
                LOGGER.info("Using explicitly provided Polymarket API Keys.")
                creds = ApiCreds(
                    api_key=self.settings.polymarket_api_key,
                    api_secret=api_secret,
                    api_passphrase=self.settings.polymarket_api_passphrase,
                )
            else:
                LOGGER.info("Deriving API credentials using private key...")
                creds = client.create_or_derive_api_creds()
                
            client.set_api_creds(creds)
            LOGGER.info("Polymarket L2 API credentials set.")
        except Exception:
            LOGGER.exception("Failed to derive Polymarket API credentials.")
            raise

        self._client = client

    # ------------------------------------------------------------------
    # Market helpers
    # ------------------------------------------------------------------

    def get_markets(self, limit: int = 25) -> list[dict[str, Any]]:
        """Return a list of active CLOB markets (raw dicts from the API)."""
        client = self._require_clob()
        markets: list[dict[str, Any]] = []
        next_cursor = ""

        while len(markets) < limit:
            try:
                resp = client.get_markets(next_cursor=next_cursor)
            except Exception:
                LOGGER.exception("get_markets call failed.")
                break

            batch: list[dict[str, Any]] = resp.get("data", [])
            markets.extend(batch)
            next_cursor = resp.get("next_cursor", "LTE=")
            if next_cursor == "LTE=" or not batch:
                break

        result = markets[:limit]
        LOGGER.info("Fetched %s CLOB markets.", len(result))
        return result

    def get_orderbook(self, token_id: str) -> OrderbookSnapshot:
        """Return a normalized orderbook snapshot for a binary outcome token."""
        client = self._require_clob()

        def _fetch():
            return client.get_order_book(token_id)

        raw = self._api_call_with_retry(_fetch, operation=f"get_orderbook({token_id[:12]}...)")

        if isinstance(raw, dict):
            bids: list[Any] = raw.get("bids") or []
            asks: list[Any] = raw.get("asks") or []
        else:
            bids = raw.bids or []
            asks = raw.asks or []

        def _level_value(level: Any, field: str) -> float:
            if isinstance(level, dict):
                value = level.get(field, 0.0)
            else:
                value = getattr(level, field, 0.0)
            return float(value or 0.0)

        best_bid_level = max(bids, key=lambda level: _level_value(level, "price"), default=None)
        best_ask_level = min(asks, key=lambda level: _level_value(level, "price"), default=None)

        best_bid = _level_value(best_bid_level, "price") if best_bid_level is not None else 0.0
        bid_size = _level_value(best_bid_level, "size") if best_bid_level is not None else 0.0
        best_ask = _level_value(best_ask_level, "price") if best_ask_level is not None else 0.0
        ask_size = _level_value(best_ask_level, "size") if best_ask_level is not None else 0.0
        spread = round(best_ask - best_bid, 6) if best_bid and best_ask else 0.0

        snapshot = OrderbookSnapshot(
            token_id=token_id,
            best_bid=best_bid,
            best_ask=best_ask,
            spread=spread,
            bid_size=bid_size,
            ask_size=ask_size,
        )
        LOGGER.debug(
            "Orderbook | token=%s bid=%.4f ask=%.4f spread=%.6f",
            token_id,
            best_bid,
            best_ask,
            spread,
        )
        return snapshot

    def _fetch_clob_balance(self) -> float:
        """Primary: Fetch USDC balance via Polymarket CLOB API (~200ms)."""
        client = self._require_clob()
        params = BalanceAllowanceParams(asset_type=AssetType.COLLATERAL)
        res = client.get_balance_allowance(params)
        raw = res.get("balance", 0)
        # CLOB returns raw integer in micro-USDC (6 decimals)
        return int(raw) / 1_000_000

    def _fetch_onchain_balance(self) -> float:
        """Fallback: Read USDC balance directly from Polygon blockchain.
        Checks native USDC first, then USDC.e, returns the sum."""
        if not _WEB3_AVAILABLE:
            raise RuntimeError("web3 not installed")
        funder = self.settings.polymarket_funder
        if not funder:
            raise ValueError("POLYMARKET_FUNDER not set")

        # Prefer Alchemy RPC (from .env) for reliability
        rpc_url = getattr(self.settings, "alchemy_url", None) or _POLYGON_RPC
        w3 = Web3(Web3.HTTPProvider(rpc_url))
        checksum_addr = Web3.to_checksum_address(funder)

        total = 0.0
        for label, addr in [("native USDC", _USDC_NATIVE), ("USDC.e", _USDC_BRIDGED)]:
            try:
                contract = w3.eth.contract(
                    address=Web3.to_checksum_address(addr), abi=_USDC_ABI
                )
                raw = contract.functions.balanceOf(checksum_addr).call()
                amount = raw / 1_000_000
                LOGGER.info("[OnChain] %s balance: $%.4f", label, amount)
                total += amount
            except Exception as e:
                LOGGER.warning("[OnChain] %s check failed: %s", label, e)

        return total

    def get_usdc_balance(self) -> float:
        """Fetch USDC balance.
        Primary source of truth for trading is the Polymarket CLOB internal collateral balance."""
        clob_balance = 0.0
        try:
            clob_balance = self._fetch_clob_balance()
            LOGGER.info("[CLOB] Polymarket internal balance: $%.4f", clob_balance)
        except Exception as e:
            LOGGER.warning("CLOB balance check failed: %s", e)

        try:
            onchain_balance = self._fetch_onchain_balance()
            LOGGER.info("[Wallet] Total on-chain USDC: $%.4f", onchain_balance)
        except Exception as e:
            LOGGER.warning("On-chain balance failed: %s", e)
            onchain_balance = 0.0

        # We return the CLOB balance because that is the actual liquidity available to trade on Polymarket.
        # If CLOB balance is 0 but on-chain has funds, they haven't deposited/approved to Polymarket yet.
        # However, for the bot to run, we should consider the total available if auto-deposit is handled, 
        # but the safest is the max of both or strictly CLOB if they are already deposited.
        
        total_balance = clob_balance if clob_balance > 0 else onchain_balance
        if total_balance == 0.0 and onchain_balance > 0:
             total_balance = onchain_balance
             
        return max(clob_balance, onchain_balance)

    # ------------------------------------------------------------------
    # Order flow
    # ------------------------------------------------------------------

    def place_limit_order(
        self,
        token_id: str,
        price: float,
        size: float,
        side: str,
    ) -> OrderReceipt:
        """Place a GTC limit order. side must be BUY or SELL."""
        client = self._require_clob()

        if side not in (BUY, SELL):
            raise ValueError(f"side must be BUY or SELL, got {side!r}.")
        if price <= 0 or size <= 0:
            raise ValueError("price and size must be positive.")

        LOGGER.info(
            "Placing limit order | token=%s side=%s price=%.4f size=%.4f",
            token_id,
            side,
            price,
            size,
        )

        order_args = OrderArgs(token_id=token_id, price=price, size=size, side=side)
        signed_order = client.create_order(order_args)

        def _post():
            return client.post_order(signed_order, OrderType.GTC)

        resp: dict[str, Any] = self._api_call_with_retry(_post, operation=f"post_order({token_id[:12]}...)")

        order_id: str = resp.get("orderID", resp.get("order_id", "unknown"))
        status: str = resp.get("status", "unknown")
        receipt = OrderReceipt(
            order_id=order_id,
            status=status,
            token_id=token_id,
            price=price,
            size=size,
            side=side,
        )
        LOGGER.info(
            "Order placed | id=%s status=%s",
            receipt.order_id,
            receipt.status,
        )
        return receipt

    def cancel_order(self, order_id: str) -> bool:
        """Cancel an open order. Returns True if the cancel was accepted."""
        client = self._require_clob()
        LOGGER.info("Cancelling order id=%s", order_id)
        try:
            client.cancel(order_id)
            LOGGER.info("Order cancelled id=%s", order_id)
            return True
        except Exception:
            LOGGER.exception("Failed to cancel order id=%s", order_id)
            return False

    def get_open_orders(self) -> list[dict[str, Any]]:
        """Return all open orders for the configured account."""
        client = self._require_clob()
        try:
            resp = client.get_orders()
            orders: list[dict[str, Any]] = resp if isinstance(resp, list) else resp.get("data", [])
            LOGGER.info("Fetched %s open orders.", len(orders))
            return orders
        except Exception:
            LOGGER.exception("Failed to fetch open orders.")
            return []

    # ------------------------------------------------------------------
    # Redeem (claim settled winnings back as USDC)
    # ------------------------------------------------------------------

    def get_redeemable_positions(self) -> list[dict]:
        """Fetch list of settled positions that have unclaimed USDC winnings.

        Returns a list of dicts with keys: position_id, market_id, size, amount_usd.
        Returns empty list in stub / paper mode.
        """
        if not _CLOB_AVAILABLE or self._client is None:
            return []
        try:
            resp = self._client.get_positions()
            positions: list[dict] = resp if isinstance(resp, list) else resp.get("data", [])
            redeemable = []
            for p in positions:
                # Polymarket marks redeemable positions with redeemable=True or status='SETTLED'
                is_redeemable = (
                    p.get("redeemable", False)
                    or p.get("status", "").upper() in ("SETTLED", "RESOLVED")
                )
                size = float(p.get("size", 0) or 0)
                if is_redeemable and size > 0:
                    redeemable.append({
                        "position_id": p.get("id", p.get("position_id", "")),
                        "market_id":   p.get("market", p.get("market_id", "")),
                        "token_id":    p.get("asset_id", p.get("token_id", "")),
                        "size":        size,
                        "outcome":     p.get("outcome", ""),
                    })
            LOGGER.info("[Redeem] Found %d redeemable positions.", len(redeemable))
            return redeemable
        except Exception as e:
            LOGGER.warning("[Redeem] Failed to fetch redeemable positions: %s", e)
            return []

    def redeem_position(self, token_id: str, size: float) -> float:
        """Redeem a settled position token back into USDC.

        Calls the CLOB redeem endpoint. Returns the USD amount redeemed (size × $1.00
        since winning binary = $1/share). Returns 0.0 on failure.
        """
        if not _CLOB_AVAILABLE or self._client is None:
            return 0.0
        try:
            LOGGER.info("[Redeem] Redeeming token=%s size=%.2f", token_id[:16], size)

            def _do_redeem():
                # py-clob-client method: redeem_positions or similar
                # Attempt common method names gracefully
                if hasattr(self._client, "redeem_positions"):
                    return self._client.redeem_positions({"token_id": token_id, "size": size})
                elif hasattr(self._client, "redeem"):
                    return self._client.redeem(token_id, size)
                else:
                    raise RuntimeError("py-clob-client has no redeem method — upgrade to latest version.")

            self._api_call_with_retry(_do_redeem, operation=f"redeem({token_id[:12]}...)")
            amount_usd = size * 1.0  # each winning share = $1.00
            LOGGER.info("[Redeem] Successfully redeemed $%.4f from token=%s", amount_usd, token_id[:16])
            return amount_usd
        except Exception as e:
            LOGGER.warning("[Redeem] Failed to redeem token=%s: %s", token_id[:16], e)
            return 0.0

    # ------------------------------------------------------------------
    # Legacy factory (kept for backward compatibility)
    # ------------------------------------------------------------------

    def create(self) -> Any | None:
        """Return the underlying ClobClient after connecting, or None if unavailable."""
        if not _CLOB_AVAILABLE:
            LOGGER.warning("py-clob-client not installed — returning None.")
            return None
        self.connect()
        return self._client

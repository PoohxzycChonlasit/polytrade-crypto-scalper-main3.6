from __future__ import annotations

from functools import lru_cache
from typing import Literal

from typing import Any

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict, EnvSettingsSource, DotEnvSettingsSource
from pydantic.fields import FieldInfo


class _CommaListEnvSource(EnvSettingsSource):
    """Extend EnvSettingsSource to accept comma-separated strings for list[str] fields."""

    def decode_complex_value(self, field_name: str, field: FieldInfo, value: Any) -> Any:
        if isinstance(value, str) and not value.strip().startswith("[") and not value.strip().startswith("{"):
            return value
        return super().decode_complex_value(field_name, field, value)


class _CommaListDotEnvSource(DotEnvSettingsSource):
    """Extend DotEnvSettingsSource to accept comma-separated strings for list[str] fields."""

    def decode_complex_value(self, field_name: str, field: FieldInfo, value: Any) -> Any:
        if isinstance(value, str) and not value.strip().startswith("[") and not value.strip().startswith("{"):
            return value
        return super().decode_complex_value(field_name, field, value)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: Any,
        env_settings: Any,
        dotenv_settings: Any,
        file_secret_settings: Any,
    ) -> tuple[Any, ...]:
        # Replace the default sources with our comma-aware versions.
        return (
            init_settings,
            _CommaListEnvSource(settings_cls),
            _CommaListDotEnvSource(settings_cls, dotenv_settings.env_file, dotenv_settings.env_file_encoding),
            file_secret_settings,
        )

    app_name: str = "PolyTrade Bot"
    app_env: Literal["development", "staging", "production"] = "development"
    log_level: str = "INFO"
    log_dir: str = "logs"
    paper_trading: bool = True
    dry_run: bool = True

    telegram_bot_token: SecretStr = Field(default=SecretStr(""))
    telegram_chat_id: SecretStr = Field(default=SecretStr(""))

    claude_api_key: SecretStr = Field(default=SecretStr(""))
    claude_model: str = "claude-sonnet-4-6"
    ai_timeout_seconds: int = 8

    polymarket_host: str = "https://clob.polymarket.com"
    polymarket_gamma_url: str = "https://gamma-api.polymarket.com"
    polymarket_chain_id: int = 137
    polymarket_private_key: SecretStr = Field(default=SecretStr(""))
    polymarket_funder: str = ""
    polymarket_signature_type: int = 0
    polymarket_ws_url: str = "wss://ws-subscriptions-clob.polymarket.com/ws/"
    alchemy_url: str = ""  # Polygon RPC (Alchemy) for on-chain balance queries

    crypto_exchange: Literal["binance", "bybit", "coinbase"] = "binance"
    crypto_timeframe: str = "5m"
    crypto_pairs: list[str] = Field(default_factory=lambda: ["BTC/USDT", "ETH/USDT", "SOL/USDT"])
    crypto_stake_currency: str = "USDT"
    crypto_dry_run: bool = True
    binance_api_key: SecretStr = Field(default=SecretStr(""))
    binance_api_secret: SecretStr = Field(default=SecretStr(""))
    bybit_api_key: SecretStr = Field(default=SecretStr(""))
    bybit_api_secret: SecretStr = Field(default=SecretStr(""))
    coinbase_api_key: SecretStr = Field(default=SecretStr(""))
    coinbase_api_secret: SecretStr = Field(default=SecretStr(""))
    coinbase_api_passphrase: SecretStr = Field(default=SecretStr(""))

    account_balance: float = 10.0
    max_risk_per_trade: float = 0.005       # Tiered: starts at 0.5% for Micro (<$10)
    max_daily_drawdown: float = 0.10        # Hard limit: stop trading if daily loss > 10%
    default_stop_loss_pct: float = 0.04     # Default SL 4% (dynamic per volatility)
    default_take_profit_pct: float = 0.15   # TP 15% (~3.75:1 RR)
    max_open_positions: int = 3
    max_total_exposure: float = 0.30        # Total exposure across all open positions <= 30%
    kelly_fraction_cap: float = 0.25        # Max Kelly fraction cap (Growth tier ceiling)
    daily_profit_target: float = 0.15       # Target 15% / day
    snipe_min_edge: float = 0.30            # Min relative misprice to trigger snipe entry
    stall_exit_seconds: int = 120           # Exit underwater position after N seconds of stall

    # ── Tiered bankroll protection ─────────────────────────────────────────────
    # Safety floor: STOP ALL TRADING if balance drops below this
    bankroll_floor: float = 5.00            # $5.00 hard floor
    max_single_trade_risk: float = 0.03     # Hard cap: never risk > 3% in any single trade

    bankroll_tiers: list[dict[str, Any]] = Field(default_factory=lambda: [
        {"min_balance": 0.0, "max_balance": 10.0, "label": "micro", "description": "Micro Bankroll", "max_risk_pct": 0.005, "kelly_fraction": 0.10, "min_bet": 0.05},
        {"min_balance": 10.0, "max_balance": 100.0, "label": "small", "description": "Small Bankroll", "max_risk_pct": 0.0075, "kelly_fraction": 0.15, "min_bet": 0.10},
        {"min_balance": 100.0, "max_balance": 1000.0, "label": "conservative", "description": "Conservative", "max_risk_pct": 0.010, "kelly_fraction": 0.20, "min_bet": 0.50},
        {"min_balance": 1000.0, "max_balance": 10000.0, "label": "balanced", "description": "Balanced", "max_risk_pct": 0.0125, "kelly_fraction": 0.25, "min_bet": 2.00},
        {"min_balance": 10000.0, "max_balance": float("inf"), "label": "growth", "description": "Growth", "max_risk_pct": 0.015, "kelly_fraction": 0.25, "min_bet": 5.00},
    ])

    @field_validator("crypto_pairs", mode="before")
    @classmethod
    def parse_crypto_pairs(cls, value: object) -> object:
        if isinstance(value, str):
            return [pair.strip() for pair in value.split(",") if pair.strip()]
        return value


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()

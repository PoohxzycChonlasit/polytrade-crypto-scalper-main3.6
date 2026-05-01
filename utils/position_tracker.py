from __future__ import annotations

import json
import logging
import threading
import uuid
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, date, timedelta
from pathlib import Path

from config.settings import Settings, get_settings


LOGGER = logging.getLogger(__name__)


# ------------------------------------------------------------------
# Data classes
# ------------------------------------------------------------------

@dataclass
class Position:
    position_id: str
    symbol: str
    source: str           # "crypto" | "polymarket"
    side: str             # "BUY" | "SELL"
    entry_price: float
    entry_time: str       # ISO UTC
    size: float
    notional_size: float
    stop_loss: float
    take_profit: float
    order_id: str
    status: str = "open"  # open | closed | stopped_out | take_profit_hit
    unrealized_pnl: float = 0.0
    realized_pnl: float = 0.0
    exit_price: float | None = None
    exit_time: str | None = None
    exit_reason: str = ""


@dataclass
class PortfolioSummary:
    account_balance: float
    open_count: int
    total_exposure: float
    total_exposure_pct: float
    unrealized_pnl: float
    daily_realized_pnl: float
    daily_drawdown_pct: float
    peak_equity: float
    max_open_positions: int
    max_total_exposure: float
    max_daily_drawdown: float
    positions: list[Position] = field(default_factory=list)


# ------------------------------------------------------------------
# Tracker
# ------------------------------------------------------------------

class PositionTracker:
    """Thread-safe tracker for open and closed positions.

    Responsibilities:
    - Enforce max open positions, max total exposure, daily drawdown.
    - Update unrealized PnL from live price ticks.
    - Auto-flag positions that hit stop-loss or take-profit.
    - Persist state to a JSON file so it survives restarts.
    """

    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or get_settings()
        self._lock = threading.Lock()
        self._positions: dict[str, Position] = {}
        self._daily_realized_pnl: float = 0.0
        self._peak_equity: float = self.settings.account_balance
        self._day_key: str = date.today().isoformat()

    # ------------------------------------------------------------------
    # Risk gate
    # ------------------------------------------------------------------

    def can_open(self, notional_size: float) -> tuple[bool, str]:
        """Return (True, '') if a new position can be opened, else (False, reason)."""
        with self._lock:
            open_positions = [p for p in self._positions.values() if p.status == "open"]

            if len(open_positions) >= self.settings.max_open_positions:
                return False, (
                    f"Max open positions reached ({len(open_positions)}/{self.settings.max_open_positions})."
                )

            current_exposure = sum(p.notional_size for p in open_positions)
            new_exposure = current_exposure + notional_size
            max_exposure = self.settings.account_balance * self.settings.max_total_exposure
            if new_exposure > max_exposure:
                return False, (
                    f"Total exposure would exceed limit: "
                    f"{new_exposure:.2f} > {max_exposure:.2f} "
                    f"({self.settings.max_total_exposure:.0%} of balance)."
                )

            current_equity = self.settings.account_balance + self._daily_realized_pnl
            drawdown = (self._peak_equity - current_equity) / self._peak_equity if self._peak_equity > 0 else 0.0
            if drawdown >= self.settings.max_daily_drawdown:
                return False, (
                    f"Daily drawdown limit hit: {drawdown:.2%} >= {self.settings.max_daily_drawdown:.2%}."
                )

            return True, ""

    # ------------------------------------------------------------------
    # Open / close
    # ------------------------------------------------------------------

    def open_position(
        self,
        symbol: str,
        source: str,
        side: str,
        entry_price: float,
        size: float,
        stop_loss: float,
        take_profit: float,
        order_id: str = "",
    ) -> Position:
        """Register a new open position and return it."""
        self._reset_day_if_needed()
        if source == "crypto" and side == "SELL" and stop_loss < entry_price < take_profit:
            stop_loss, take_profit = take_profit, stop_loss
        notional = size * entry_price
        position = Position(
            position_id=str(uuid.uuid4())[:8],
            symbol=symbol,
            source=source,
            side=side,
            entry_price=entry_price,
            entry_time=datetime.now(tz=UTC).isoformat().replace("+00:00", "Z"),
            size=size,
            notional_size=notional,
            stop_loss=stop_loss,
            take_profit=take_profit,
            order_id=order_id,
            status="open",
        )
        with self._lock:
            self._positions[position.position_id] = position
        LOGGER.info(
            "Position opened | id=%s symbol=%s side=%s price=%.4f size=%.6f notional=%.2f",
            position.position_id, symbol, side, entry_price, size, notional,
        )
        return position

    def close_position(
        self,
        position_id: str,
        exit_price: float,
        reason: str = "manual",
    ) -> Position | None:
        """Close a position and record realized PnL."""
        with self._lock:
            position = self._positions.get(position_id)
            if position is None or position.status != "open":
                LOGGER.warning("close_position: id=%s not found or already closed.", position_id)
                return None

            if position.side == "BUY":
                realized = (exit_price - position.entry_price) * position.size
            else:
                realized = (position.entry_price - exit_price) * position.size

            position.exit_price = exit_price
            position.exit_time = datetime.now(tz=UTC).isoformat().replace("+00:00", "Z")
            position.realized_pnl = round(realized, 6)
            position.unrealized_pnl = 0.0
            position.exit_reason = reason
            position.status = reason if reason in {"stopped_out", "take_profit_hit"} else "closed"

            self._daily_realized_pnl += realized
            current_equity = self.settings.account_balance + self._daily_realized_pnl
            if current_equity > self._peak_equity:
                self._peak_equity = current_equity

        LOGGER.info(
            "Position closed | id=%s symbol=%s realized_pnl=%.4f reason=%s",
            position_id, position.symbol, position.realized_pnl, reason,
        )
        return position

    # ------------------------------------------------------------------
    # Price update (called from realtime feed or polling)
    # ------------------------------------------------------------------

    def update_price(self, symbol: str, current_price: float) -> list[Position]:
        """Update unrealized PnL for all open positions matching symbol.

        Returns a list of positions that triggered stop-loss or take-profit.
        Caller is responsible for submitting the actual close orders.
        """
        triggered: list[Position] = []
        with self._lock:
            for position in self._positions.values():
                if position.status != "open" or position.symbol != symbol:
                    continue

                if position.side == "BUY":
                    position.unrealized_pnl = round(
                        (current_price - position.entry_price) * position.size, 6
                    )
                    hit_sl = current_price <= position.stop_loss
                    hit_tp = current_price >= position.take_profit
                else:
                    position.unrealized_pnl = round(
                        (position.entry_price - current_price) * position.size, 6
                    )
                    hit_sl = current_price >= position.stop_loss
                    hit_tp = current_price <= position.take_profit

                if hit_sl:
                    LOGGER.warning(
                        "Stop-loss triggered | id=%s symbol=%s price=%.4f sl=%.4f",
                        position.position_id, symbol, current_price, position.stop_loss,
                    )
                    triggered.append(position)
                elif hit_tp:
                    LOGGER.info(
                        "Take-profit triggered | id=%s symbol=%s price=%.4f tp=%.4f",
                        position.position_id, symbol, current_price, position.take_profit,
                    )
                    triggered.append(position)

        # Auto-close triggered positions
        for position in triggered:
            if position.side == "BUY":
                reason = "stopped_out" if current_price <= position.stop_loss else "take_profit_hit"
            else:
                reason = "stopped_out" if current_price >= position.stop_loss else "take_profit_hit"
            self.close_position(position.position_id, current_price, reason=reason)

        return triggered

    # ------------------------------------------------------------------
    # Binary Options (Polymarket)
    # ------------------------------------------------------------------

    def update_polymarket_unrealized(self, symbol: str, is_above_ptb: bool) -> None:
        """Update unrealized PnL for binary options by marking them at 0.95 or 0.05."""
        mark_price = 0.95 if is_above_ptb else 0.05
        with self._lock:
            for position in self._positions.values():
                if position.status != "open" or position.symbol != symbol:
                    continue

                if position.side == "BUY":
                    position.unrealized_pnl = round((mark_price - position.entry_price) * position.size, 6)
                else:
                    position.unrealized_pnl = round((0.95 - mark_price - position.entry_price) * position.size, 6)

    def settle_expired_binaries(self, symbol: str, is_above_ptb: bool) -> None:
        """Settle open binary positions at 1.0 or 0.0 based on outcome."""
        to_settle: list[Position] = []
        with self._lock:
            for position in self._positions.values():
                if position.status == "open" and position.symbol == symbol:
                    to_settle.append(position)
                    
        for position in to_settle:
            if position.side == "BUY":
                settlement_price = 1.0 if is_above_ptb else 0.0
            else:
                settlement_price = 0.0 if is_above_ptb else 1.0
                
            self.close_position(position.position_id, exit_price=settlement_price, reason="binary_settled")

    # ------------------------------------------------------------------
    # Queries
    # ------------------------------------------------------------------

    def get_stalled_positions(
        self,
        stall_seconds: int,
        current_prices: dict[str, float],
    ) -> list[Position]:
        """Return open BUY positions that are underwater and older than stall_seconds."""
        now = datetime.now(tz=UTC)
        threshold = timedelta(seconds=stall_seconds)
        stalled: list[Position] = []
        with self._lock:
            for pos in self._positions.values():
                if pos.status != "open" or pos.side != "BUY":
                    continue
                current_price = current_prices.get(pos.symbol)
                if current_price is None or current_price >= pos.entry_price:
                    continue
                try:
                    entry_dt = datetime.fromisoformat(pos.entry_time.replace("Z", "+00:00"))
                except ValueError:
                    continue
                if (now - entry_dt) > threshold:
                    stalled.append(pos)
        if stalled:
            LOGGER.warning("Stalled positions | count=%s threshold=%ss", len(stalled), stall_seconds)
        return stalled

    def open_positions(self) -> list[Position]:
        with self._lock:
            return [p for p in self._positions.values() if p.status == "open"]

    def closed_positions(self) -> list[Position]:
        with self._lock:
            return [p for p in self._positions.values() if p.status != "open"]

    def get_position(self, position_id: str) -> Position | None:
        with self._lock:
            return self._positions.get(position_id)

    def summary(self) -> PortfolioSummary:
        self._reset_day_if_needed()
        with self._lock:
            open_pos = [p for p in self._positions.values() if p.status == "open"]
            total_exposure = sum(p.notional_size for p in open_pos)
            unrealized_pnl = sum(p.unrealized_pnl for p in open_pos)
            current_equity = self.settings.account_balance + self._daily_realized_pnl
            drawdown = (
                (self._peak_equity - current_equity) / self._peak_equity
                if self._peak_equity > 0 else 0.0
            )
            return PortfolioSummary(
                account_balance=self.settings.account_balance,
                open_count=len(open_pos),
                total_exposure=total_exposure,
                total_exposure_pct=total_exposure / self.settings.account_balance if self.settings.account_balance > 0 else 0.0,
                unrealized_pnl=unrealized_pnl,
                daily_realized_pnl=self._daily_realized_pnl,
                daily_drawdown_pct=drawdown,
                peak_equity=self._peak_equity,
                max_open_positions=self.settings.max_open_positions,
                max_total_exposure=self.settings.max_total_exposure,
                max_daily_drawdown=self.settings.max_daily_drawdown,
                positions=list(open_pos),
            )

    # ------------------------------------------------------------------
    # Persistence
    # ------------------------------------------------------------------

    def save_state(self, path: Path) -> None:
        """Persist all positions and daily stats to a JSON file."""
        path.parent.mkdir(parents=True, exist_ok=True)
        with self._lock:
            payload = {
                "day_key": self._day_key,
                "daily_realized_pnl": self._daily_realized_pnl,
                "peak_equity": self._peak_equity,
                "positions": [asdict(p) for p in self._positions.values()],
            }
        path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        LOGGER.debug("Position state saved to %s", path)

    def load_state(self, path: Path) -> None:
        """Load persisted positions and daily stats from a JSON file."""
        if not path.exists():
            LOGGER.info("No state file at %s — starting fresh.", path)
            return
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            saved_day = payload.get("day_key", "")
            today = date.today().isoformat()
            with self._lock:
                if saved_day == today:
                    self._daily_realized_pnl = float(payload.get("daily_realized_pnl", 0.0))
                    self._peak_equity = float(payload.get("peak_equity", self.settings.account_balance))
                else:
                    LOGGER.info("New trading day — resetting daily PnL and drawdown.")
                self._day_key = today
                self._positions = {
                    p["position_id"]: Position(**p)
                    for p in payload.get("positions", [])
                }
            LOGGER.info("Loaded %s positions from %s", len(self._positions), path)
        except Exception:
            LOGGER.exception("Failed to load position state from %s", path)

    # ------------------------------------------------------------------
    # Internal
    # ------------------------------------------------------------------

    def _reset_day_if_needed(self) -> None:
        today = date.today().isoformat()
        if today != self._day_key:
            LOGGER.info("New trading day %s — resetting daily PnL.", today)
            with self._lock:
                self._day_key = today
                self._daily_realized_pnl = 0.0
                self._peak_equity = max(
                    self._peak_equity,
                    self.settings.account_balance,
                )

from __future__ import annotations

import logging
from dataclasses import dataclass

from utils.risk_manager import (
    RiskPlan,
    SafeBetResult,
    build_risk_plan,
    calculate_safe_bet_size,
    get_bankroll_tier,
    FLOOR_BALANCE,
)


LOGGER = logging.getLogger(__name__)


@dataclass(slots=True)
class OrderRequest:
    market_id: str
    side: str
    entry_price: float
    win_rate: float
    reward_risk_ratio: float
    edge: float = 0.0          # model_prob - entry_price (used for tiered sizing)
    price_to_beat: float = 0.0 # for log display


class PolymarketOrderManager:
    def __init__(
        self,
        account_balance: float,
        max_risk_per_trade: float,
        stop_loss_pct: float,
        kelly_fraction_cap: float,
    ) -> None:
        self.account_balance   = account_balance
        self.max_risk_per_trade = max_risk_per_trade
        self.stop_loss_pct     = stop_loss_pct
        self.kelly_fraction_cap = kelly_fraction_cap

    def build_order_plan(self, request: OrderRequest) -> RiskPlan:
        """
        Build a RiskPlan using tiered safe-bet sizing.

        If the balance is above the floor and edge is positive, uses
        calculate_safe_bet_size() for tiered Kelly sizing.
        Falls back to legacy build_risk_plan() when edge is unavailable.
        """
        balance = self.account_balance
        tier    = get_bankroll_tier(balance)

        LOGGER.info(
            "Building order plan | market=%s side=%s | balance=$%.2f tier=%s",
            request.market_id, request.side, balance, tier.description,
        )

        # Floor guard
        if balance < FLOOR_BALANCE:
            LOGGER.warning(
                "[FLOOR BREACH] Balance $%.2f < floor $%.2f -- order plan returns zero size",
                balance, FLOOR_BALANCE,
            )
            return build_risk_plan(
                account_balance=balance,
                entry_price=request.entry_price,
                stop_loss_pct=self.stop_loss_pct,
                max_risk_per_trade=0.0001,   # effectively zero
                win_rate=max(request.win_rate, 0.501),
                reward_risk_ratio=request.reward_risk_ratio,
                kelly_fraction_cap=0.001,
            )

        # Tiered sizing path (preferred)
        edge = request.edge if request.edge > 0 else max(request.win_rate - request.entry_price, 0.0)
        bet: SafeBetResult = calculate_safe_bet_size(
            bankroll=balance,
            edge=edge,
            entry_price=request.entry_price,
            price_to_beat=request.price_to_beat,
        )

        # Emit the required log line
        LOGGER.info(bet.log_line())

        if not bet.can_place():
            reason = "floor breach" if bet.floor_breach else f"below min bet ${tier.min_bet:.2f}"
            LOGGER.warning(
                "[SKIP] %s | market=%s | cost=$%.4f min=$%.2f",
                reason, request.market_id, bet.cost_to_enter, tier.min_bet,
            )
            # Return a plan with zero size so caller can skip
            return build_risk_plan(
                account_balance=balance,
                entry_price=request.entry_price,
                stop_loss_pct=self.stop_loss_pct,
                max_risk_per_trade=0.0001,
                win_rate=max(request.win_rate, 0.501),
                reward_risk_ratio=request.reward_risk_ratio,
                kelly_fraction_cap=0.001,
            )

        # Convert SafeBetResult into RiskPlan (legacy structure expected by trader.py)
        stop_loss_price   = request.entry_price * (1 - self.stop_loss_pct)
        take_profit_price = request.entry_price * (1 + 0.06)
        partial_tp_price  = request.entry_price * (1 + 0.03)

        return RiskPlan(
            account_balance  = balance,
            entry_price      = request.entry_price,
            stop_loss_price  = stop_loss_price,
            take_profit_price= take_profit_price,
            partial_tp_price = partial_tp_price,
            risk_amount      = bet.cost_to_enter,
            kelly_fraction   = bet.full_kelly,
            capped_fraction  = bet.applied_risk_pct,
            position_size    = bet.shares,        # number of shares
            notional_size    = bet.cost_to_enter, # dollars spent
            stop_loss_pct    = self.stop_loss_pct,
        )

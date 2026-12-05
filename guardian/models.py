"""Core domain models for HardStop Risk Guardian."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Optional

from pydantic import BaseModel, Field


class GuardianState(str, Enum):
    """Lifecycle states for a trading day's guardian session."""

    SETUP = "SETUP"  # Pre-market / pre-lock: rules editable
    LOCKED = "LOCKED"  # Armed & locked for today: only tightening allowed
    BREACHED_LOCKED = "BREACHED_LOCKED"  # Hard stop triggered: locked until next day 08:00 IST


class RiskRules(BaseModel):
    """Daily risk parameters enforced by HardStop."""

    sl_per_lot: float = Field(gt=0, description="Max allowed loss per single option lot (INR)")
    daily_loss_limit: float = Field(gt=0, description="Hard MTM drawdown ceiling for the day (INR)")
    max_trades_per_day: int = Field(ge=1, description="Hard cap on executed entry trades per day")
    max_lots_per_trade: int = Field(default=1, ge=1, description="Max allowed lots per position/trade (1 per 25k)")
    auto_lock_at_open: bool = Field(default=True, description="Auto-lock at 09:15 IST")
    block_averaging_down: bool = Field(
        default=True,
        description="Auto-exit if user adds quantity to an already losing position",
    )


class SessionSnapshot(BaseModel):
    """Persisted daily session state."""

    session_date: str  # YYYY-MM-DD (IST guardian day, rolls over at 08:00 IST)
    state: GuardianState = GuardianState.SETUP
    rules: RiskRules
    trades_used: int = 0
    locked_at: Optional[str] = None
    breached_at: Optional[str] = None
    breach_reason: Optional[str] = None
    warned_50: bool = False
    warned_80: bool = False
    broker_name: str = "kotak_neo"
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""


@dataclass
class Position:
    """Normalized open option position from a BrokerAdapter."""

    symbol: str
    exchange: str = "NFO"
    product: str = "NRML"
    quantity: int = 0  # Positive for long, negative for short
    lot_size: int = 1
    avg_price: float = 0.0
    ltp: float = 0.0
    unrealized_pnl: float = 0.0
    realized_pnl: float = 0.0

    @property
    def num_lots(self) -> float:
        if self.lot_size <= 0:
            return float(abs(self.quantity))
        return abs(self.quantity) / self.lot_size

    @property
    def is_open(self) -> bool:
        return self.quantity != 0


@dataclass
class Order:
    """Normalized order record from a BrokerAdapter."""

    order_id: str
    symbol: str
    side: str  # BUY / SELL
    quantity: int
    status: str  # OPEN / PENDING / COMPLETE / CANCELLED / REJECTED
    order_type: str = "MARKET"
    filled_qty: int = 0
    price: float = 0.0
    timestamp: Optional[datetime] = None


@dataclass
class OrderResult:
    """Result of an order placement / square-off action."""

    success: bool
    order_id: str = ""
    symbol: str = ""
    quantity: int = 0
    exit_price: float = 0.0
    message: str = ""
    raw: dict = field(default_factory=dict)

"""Abstract BrokerAdapter interface and in-memory MockBrokerAdapter."""

from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import datetime
from typing import Awaitable, Callable, Optional
from zoneinfo import ZoneInfo

from guardian.models import Order, OrderResult, Position

IST = ZoneInfo("Asia/Kolkata")


class BrokerAdapter(ABC):
    """Clean boundary between HardStop Risk Guardian and any broker API."""

    name: str = "base"

    @abstractmethod
    async def connect(self, credentials: dict) -> bool:
        """Authenticate and establish session with the broker."""

    @abstractmethod
    async def disconnect(self) -> None:
        """Close WebSocket / HTTP sessions cleanly."""

    @abstractmethod
    def is_connected(self) -> bool:
        """Return True if broker session is active and healthy."""

    @abstractmethod
    async def get_positions(self) -> list[Position]:
        """Fetch current day's open/closed positions."""

    @abstractmethod
    async def get_orders(self) -> list[Order]:
        """Fetch current day's order book."""

    @abstractmethod
    async def get_daily_mtm(self) -> float:
        """Compute total daily MTM (realized + unrealized)."""

    async def get_balance(self) -> Optional[float]:
        """Fetch available cash/margin balance in INR, if supported."""
        return None

    @abstractmethod
    async def cancel_all_open_orders(self) -> list[str]:
        """Cancel all pending/open orders. Returns list of cancelled order IDs."""

    @abstractmethod
    async def square_off_position(self, position: Position) -> OrderResult:
        """Immediately exit an open position at MARKET."""

    @abstractmethod
    async def place_order(
        self,
        symbol: str,
        side: str,
        quantity: int,
        order_type: str = "MARKET",
        price: float = 0.0,
        exchange: str = "nse_fo",
        product: str = "NRML",
    ) -> OrderResult:
        """Place a BUY or SELL order with the broker."""

    async def square_off_all(self) -> list[OrderResult]:
        """Cancel open orders and square off every open position at MARKET."""
        results: list[OrderResult] = []
        for pos in await self.get_positions():
            if pos.is_open:
                results.append(await self.square_off_position(pos))
        return results

    async def start_stream(self, on_update: Optional[Callable[[], Awaitable[None]]] = None) -> None:
        """Optional WebSocket stream hook; adapters without WS rely on REST polling."""
        return None


class MockBrokerAdapter(BrokerAdapter):
    """Deterministic in-memory broker for unit tests and local dry-runs."""

    name = "mock"

    def __init__(self) -> None:
        self._connected = False
        self.positions: dict[str, Position] = {}
        self.orders: list[Order] = []
        self.cancelled_order_ids: list[str] = []
        self.square_off_calls: list[OrderResult] = []
        self._order_seq = 1000
        self.realized_pnl_override: Optional[float] = None
        self.balance_override: Optional[float] = None

    async def get_balance(self) -> Optional[float]:
        return self.balance_override

    async def connect(self, credentials: dict) -> bool:
        self._connected = True
        return True

    async def disconnect(self) -> None:
        self._connected = False

    def is_connected(self) -> bool:
        return self._connected

    # --- Test / simulation helpers ---
    def set_position(self, pos: Position) -> None:
        self.positions[pos.symbol] = pos

    def add_order(self, order: Order) -> None:
        self.orders.append(order)

    def clear(self) -> None:
        self.positions.clear()
        self.orders.clear()
        self.cancelled_order_ids.clear()
        self.square_off_calls.clear()
        self.realized_pnl_override = None

    # --- BrokerAdapter implementation ---
    async def get_positions(self) -> list[Position]:
        return list(self.positions.values())

    async def get_orders(self) -> list[Order]:
        return list(self.orders)

    async def get_daily_mtm(self) -> float:
        if self.realized_pnl_override is not None:
            unrealized = sum(p.unrealized_pnl for p in self.positions.values())
            return self.realized_pnl_override + unrealized
        return sum(p.unrealized_pnl + p.realized_pnl for p in self.positions.values())

    async def cancel_all_open_orders(self) -> list[str]:
        cancelled: list[str] = []
        for o in self.orders:
            if o.status.upper() in {"OPEN", "PENDING", "TRIGGER PENDING", "VALIDATION PENDING"}:
                o.status = "CANCELLED"
                cancelled.append(o.order_id)
                self.cancelled_order_ids.append(o.order_id)
        return cancelled

    async def square_off_position(self, position: Position) -> OrderResult:
        if not position.is_open:
            return OrderResult(success=True, symbol=position.symbol, message="Already flat")

        self._order_seq += 1
        oid = f"MOCK-EXIT-{self._order_seq}"
        exit_side = "SELL" if position.quantity > 0 else "BUY"
        qty = abs(position.quantity)
        exit_price = position.ltp or position.avg_price

        # Book unrealized PnL into realized PnL and flatten
        pos_ref = self.positions.get(position.symbol)
        if pos_ref is not None:
            pos_ref.realized_pnl += pos_ref.unrealized_pnl
            pos_ref.unrealized_pnl = 0.0
            pos_ref.quantity = 0

        self.orders.append(
            Order(
                order_id=oid,
                symbol=position.symbol,
                side=exit_side,
                quantity=qty,
                status="COMPLETE",
                order_type="MARKET",
                filled_qty=qty,
                price=exit_price,
                timestamp=datetime.now(IST),
            )
        )
        res = OrderResult(
            success=True,
            order_id=oid,
            symbol=position.symbol,
            quantity=qty,
            exit_price=exit_price,
            message=f"Squared off {qty} {position.symbol} @ {exit_price}",
        )
        self.square_off_calls.append(res)
        return res

    async def place_order(
        self,
        symbol: str,
        side: str,
        quantity: int,
        order_type: str = "MARKET",
        price: float = 0.0,
        exchange: str = "nse_fo",
        product: str = "NRML",
    ) -> OrderResult:
        self._order_seq += 1
        oid = f"MOCK-ORD-{self._order_seq}"
        norm_side = side.upper()
        signed_qty = quantity if norm_side == "BUY" else -quantity
        exec_price = price if price > 0 else 100.0

        existing = self.positions.get(symbol)
        if existing:
            existing.quantity += signed_qty
            existing.ltp = exec_price
        else:
            self.positions[symbol] = Position(
                symbol=symbol,
                exchange=exchange,
                product=product,
                quantity=signed_qty,
                lot_size=quantity,
                avg_price=exec_price,
                ltp=exec_price,
            )
        self.orders.append(
            Order(
                order_id=oid,
                symbol=symbol,
                side=norm_side,
                quantity=quantity,
                status="COMPLETE",
                order_type=order_type,
                filled_qty=quantity,
                price=exec_price,
                timestamp=datetime.now(IST),
            )
        )
        return OrderResult(
            success=True,
            order_id=oid,
            symbol=symbol,
            quantity=quantity,
            exit_price=exec_price,
            message=f"{norm_side} {quantity} {symbol} @ {exec_price}",
        )

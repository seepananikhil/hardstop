"""Order cancellation, market exit & post-breach guard enforcement."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Optional

from guardian.adapters.base import BrokerAdapter
from guardian.engine.state_lock import StateLockManager
from guardian.models import Order, OrderResult, Position

if TYPE_CHECKING:
    from guardian.notifications.telegram_bot import TelegramNotifier

logger = logging.getLogger("hardstop.enforcer")


class RiskEnforcer:
    """Executes broker-side cancellations, market exits, and post-breach locks."""

    def __init__(
        self,
        broker: BrokerAdapter,
        state_lock: StateLockManager,
        notifier: Optional[TelegramNotifier] = None,
    ) -> None:
        self.broker = broker
        self.state_lock = state_lock
        self.notifier = notifier
        self.enforcer_order_ids: set[str] = set()

    async def square_off_per_lot_sl(
        self, position: Position, allowed_loss: float, remaining_risk: float
    ) -> OrderResult:
        """Square off a single position that breached its dynamic SL_per_lot * num_lots."""
        snap = self.state_lock.get_snapshot()
        lots = position.num_lots
        pnl = position.unrealized_pnl
        res = await self.broker.square_off_position(position)
        if res.order_id:
            self.enforcer_order_ids.add(res.order_id)

        self.state_lock.db.log_event(
            snap.session_date,
            "PER_LOT_SL_TRIGGERED",
            f"Lots={lots:.2f}, AllowedLoss=₹{allowed_loss:.2f}, PnL=₹{pnl:.2f}, Exit={res.exit_price:.2f}",
            symbol=position.symbol,
        )
        if self.notifier:
            await self.notifier.send_per_lot_sl_alert(
                snap=snap,
                symbol=position.symbol,
                lots=lots,
                exit_price=res.exit_price,
                pnl=pnl,
                remaining_risk=remaining_risk,
            )
        return res

    async def square_off_averaging_down(self, position: Position) -> OrderResult:
        """Auto-exit a losing position whose quantity was increased (averaging down)."""
        snap = self.state_lock.get_snapshot()
        lots = position.num_lots
        res = await self.broker.square_off_position(position)
        if res.order_id:
            self.enforcer_order_ids.add(res.order_id)

        self.state_lock.db.log_event(
            snap.session_date,
            "AVERAGING_DOWN_BLOCKED",
            f"Auto-exited {lots:.2f} lots @ {res.exit_price:.2f} (added to losing position)",
            symbol=position.symbol,
        )
        if self.notifier:
            await self.notifier.send_custom_alert(
                snap,
                f"🚫 *AVERAGING DOWN BLOCKED*\nSymbol: `{position.symbol}`\n"
                f"Auto-exited `{lots:.2f}` lots @ ₹{res.exit_price:.2f} because quantity was added to a losing position.",
            )
        return res

    async def square_off_max_lots(self, position: Position, max_lots: int) -> OrderResult:
        """Auto-exit a position that exceeds Max Lots Per Trade."""
        snap = self.state_lock.get_snapshot()
        lots = position.num_lots
        res = await self.broker.square_off_position(position)
        if res.order_id:
            self.enforcer_order_ids.add(res.order_id)

        self.state_lock.db.log_event(
            snap.session_date,
            "MAX_LOTS_EXCEEDED",
            f"Auto-exited {lots:.2f} lots @ ₹{res.exit_price:.2f} (exceeded Max {max_lots} lots/trade)",
            symbol=position.symbol,
        )
        if self.notifier:
            await self.notifier.send_custom_alert(
                snap,
                f"🛑 *MAX LOTS PER TRADE EXCEEDED*\nSymbol: `{position.symbol}`\n"
                f"Position `{lots:.2f}` lots exceeded limit `{max_lots}` lots. Auto-exited @ ₹{res.exit_price:.2f}.",
            )
        return res

    async def trigger_hard_stop(
        self, reason: str, final_pnl: Optional[float] = None
    ) -> list[OrderResult]:
        """Global Hard Stop Sequence:
        1. Cancel all pending open orders.
        2. Square off all open option positions at MARKET.
        3. Transition guardian state to BREACHED_LOCKED for the rest of the day.
        4. Send Telegram HARD STOP TRIGGERED alert.
        """
        cancelled = await self.broker.cancel_all_open_orders()
        results = await self.broker.square_off_all()
        for r in results:
            if r.order_id:
                self.enforcer_order_ids.add(r.order_id)

        if final_pnl is None:
            final_pnl = await self.broker.get_daily_mtm()

        snap = self.state_lock.mark_breached_locked(reason)
        self.state_lock.db.log_event(
            snap.session_date,
            "HARD_STOP_EXECUTED",
            f"Reason={reason}; CancelledOrders={len(cancelled)}; SquaredOff={len(results)}; FinalPnL=₹{final_pnl:.2f}",
        )
        if self.notifier:
            await self.notifier.send_hard_stop_alert(
                snap=snap,
                reason=reason,
                squared_off=results,
                final_pnl=final_pnl,
            )
        return results

    async def enforce_post_breach_guard(
        self, positions: list[Position], orders: list[Order]
    ) -> bool:
        """While BREACHED_LOCKED, cancel any new open orders and square off any new positions."""
        snap = self.state_lock.get_snapshot()
        open_orders = [
            o
            for o in orders
            if o.status.upper() in {"OPEN", "PENDING", "TRIGGER PENDING", "VALIDATION PENDING"}
        ]
        open_positions = [p for p in positions if p.is_open]

        if not open_orders and not open_positions:
            return False

        cancelled = await self.broker.cancel_all_open_orders() if open_orders else []
        exited: list[OrderResult] = []
        for pos in open_positions:
            res = await self.broker.square_off_position(pos)
            if res.order_id:
                self.enforcer_order_ids.add(res.order_id)
            exited.append(res)

        details = f"Post-breach guard triggered: cancelled {len(cancelled)} orders, squared off {len(exited)} positions."
        self.state_lock.db.log_event(snap.session_date, "POST_BREACH_GUARD", details)
        if self.notifier:
            await self.notifier.send_post_breach_warning(snap, details)
        return True

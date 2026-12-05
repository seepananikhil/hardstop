"""Sub-second MTM, SL-per-lot, Max-Trades, and Averaging-Down evaluation loop."""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Awaitable, Callable, Optional

from guardian.adapters.base import BrokerAdapter
from guardian.engine.enforcer import RiskEnforcer
from guardian.engine.state_lock import StateLockManager
from guardian.models import GuardianState, Position

if TYPE_CHECKING:
    from guardian.notifications.telegram_bot import TelegramNotifier

logger = logging.getLogger("hardstop.monitor")


class GuardianMonitor:
    """Independent risk evaluation loop decoupled from UI and trading engine."""

    def __init__(
        self,
        broker: BrokerAdapter,
        state_lock: StateLockManager,
        enforcer: RiskEnforcer,
        notifier: Optional[TelegramNotifier] = None,
        poll_interval: float = 0.5,
        on_tick: Optional[Callable[[], Awaitable[None]]] = None,
    ) -> None:
        self.broker = broker
        self.state_lock = state_lock
        self.enforcer = enforcer
        self.notifier = notifier
        self.poll_interval = poll_interval
        self.on_tick = on_tick
        self._running = False
        self._task: Optional[asyncio.Task] = None
        self._last_positions: dict[str, tuple[int, float]] = {}  # symbol -> (qty, unrealized_pnl)
        self.last_mtm: float = 0.0
        self.last_positions: list[Position] = []

    def set_broker(self, broker: BrokerAdapter) -> None:
        self.broker = broker
        self.enforcer.broker = broker
        self._last_positions.clear()

    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._task = asyncio.create_task(self._run_loop())

    async def stop(self) -> None:
        self._running = False
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass

    async def _run_loop(self) -> None:
        while self._running:
            try:
                await self.evaluate_once()
                if self.on_tick:
                    await self.on_tick()
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.exception("GuardianMonitor tick error: %s", exc)
            await asyncio.sleep(self.poll_interval)

    async def evaluate_once(self) -> None:
        """Run one deterministic evaluation pass against live broker state."""
        if not self.broker.is_connected():
            return

        snap, newly_auto_locked = self.state_lock.check_auto_lock_at_open()
        if newly_auto_locked and self.notifier:
            await self.notifier.send_armed_alert(snap)

        positions = await self.broker.get_positions()
        orders = await self.broker.get_orders()
        daily_mtm = await self.broker.get_daily_mtm()

        self.last_positions = positions
        self.last_mtm = daily_mtm

        # 1. Post-breach guard: reject/square-off any activity while BREACHED_LOCKED
        if snap.state == GuardianState.BREACHED_LOCKED:
            await self.enforcer.enforce_post_breach_guard(positions, orders)
            return

        # 2. Track newly executed entry orders & auto-lock on first trade
        for order in orders:
            if (
                order.status.upper() == "COMPLETE"
                and order.order_id
                and order.order_id not in self.enforcer.enforcer_order_ids
            ):
                was_setup = snap.state == GuardianState.SETUP
                snap, is_new = self.state_lock.record_trade_if_new(
                    order.order_id, order.symbol, order.side, order.quantity
                )
                if is_new and was_setup and snap.state == GuardianState.LOCKED and self.notifier:
                    await self.notifier.send_armed_alert(snap)

        # 3. Max Trades Per Day check
        if snap.trades_used > snap.rules.max_trades_per_day:
            await self.enforcer.trigger_hard_stop(
                reason=f"Max Trades Per Day exceeded ({snap.trades_used}/{snap.rules.max_trades_per_day})",
                final_pnl=daily_mtm,
            )
            return

        # 4. Global Daily Loss Limit check (Hard Stop)
        if daily_mtm <= -snap.rules.daily_loss_limit:
            await self.enforcer.trigger_hard_stop(
                reason=f"Daily Loss Limit breached (MTM ₹{daily_mtm:.2f} <= -₹{snap.rules.daily_loss_limit:.2f})",
                final_pnl=daily_mtm,
            )
            return

        # 5. Proactive 50% & 80% Drawdown Warnings
        if daily_mtm < 0 and snap.rules.daily_loss_limit > 0:
            drawdown_pct = (-daily_mtm / snap.rules.daily_loss_limit) * 100.0
            if drawdown_pct >= 80.0 and not snap.warned_80:
                self.state_lock.mark_drawdown_warned(80)
                if self.notifier:
                    await self.notifier.send_drawdown_warning(
                        snap, 80, daily_mtm, snap.rules.daily_loss_limit
                    )
            elif drawdown_pct >= 50.0 and not snap.warned_50:
                self.state_lock.mark_drawdown_warned(50)
                if self.notifier:
                    await self.notifier.send_drawdown_warning(
                        snap, 50, daily_mtm, snap.rules.daily_loss_limit
                    )

        # 6. Per-position checks: Max Lots Per Trade, Block Averaging Down & Dynamic SL Per Lot
        for pos in positions:
            if not pos.is_open:
                self._last_positions.pop(pos.symbol, None)
                continue

            if pos.num_lots > snap.rules.max_lots_per_trade:
                await self.enforcer.square_off_max_lots(pos, snap.rules.max_lots_per_trade)
                self._last_positions.pop(pos.symbol, None)
                continue

            prev = self._last_positions.get(pos.symbol)
            if snap.rules.block_averaging_down and prev is not None:
                prev_qty, prev_pnl = prev
                if abs(prev_qty) > 0 and prev_pnl < 0 and abs(pos.quantity) > abs(prev_qty):
                    await self.enforcer.square_off_averaging_down(pos)
                    self._last_positions.pop(pos.symbol, None)
                    continue

            allowed_loss = snap.rules.sl_per_lot * pos.num_lots
            if allowed_loss > 0 and pos.unrealized_pnl <= -allowed_loss:
                remaining_risk = max(0.0, snap.rules.daily_loss_limit + daily_mtm)
                await self.enforcer.square_off_per_lot_sl(pos, allowed_loss, remaining_risk)
                self._last_positions.pop(pos.symbol, None)
                continue

            self._last_positions[pos.symbol] = (pos.quantity, pos.unrealized_pnl)

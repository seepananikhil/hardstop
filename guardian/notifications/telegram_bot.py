"""Proactive Telegram alerts and /status, /panic command handlers.

Note: Strictly NO /reset or /unlock command exists in this bot.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Awaitable, Callable, Optional

import httpx

from guardian.models import OrderResult, SessionSnapshot

logger = logging.getLogger("hardstop.telegram")


class TelegramNotifier:
    """Async Telegram Bot API client for alerts and /status, /panic polling."""

    def __init__(
        self,
        get_status_text: Optional[Callable[[], Awaitable[str]]] = None,
        on_panic: Optional[Callable[[], Awaitable[str]]] = None,
    ) -> None:
        self._get_status_text = get_status_text
        self._on_panic = on_panic
        self._poll_task: Optional[asyncio.Task] = None
        self._running = False
        self._last_update_id = 0
        self._token = ""
        self._chat_id = ""

    def configure(self, bot_token: str, chat_id: str) -> None:
        self._token = bot_token.strip()
        self._chat_id = chat_id.strip()

    async def send_message(
        self, text: str, bot_token: Optional[str] = None, chat_id: Optional[str] = None
    ) -> bool:
        token = (bot_token or self._token).strip()
        cid = (chat_id or self._chat_id).strip()
        if not token or not cid:
            return False

        url = f"https://api.telegram.org/bot{token}/sendMessage"
        try:
            async with httpx.AsyncClient(timeout=6.0) as client:
                resp = await client.post(
                    url,
                    json={"chat_id": cid, "text": text, "parse_mode": "Markdown"},
                )
                return resp.status_code == 200
        except Exception as exc:
            logger.warning("Telegram send_message failed: %s", exc)
            return False

    async def send_test_ping(self, bot_token: str, chat_id: str) -> bool:
        self.configure(bot_token, chat_id)
        return await self.send_message(
            "🛡️ *HardStop Risk Guardian*\nTest ping successful! Alerts are active.",
            bot_token=bot_token,
            chat_id=chat_id,
        )

    async def send_armed_alert(self, snap: SessionSnapshot) -> None:
        msg = (
            "🔒 *HARDSTOP ARMED & LOCKED*\n"
            f"Session: `{snap.session_date}`\n"
            f"• SL Per Lot: `₹{snap.rules.sl_per_lot:,.0f}`\n"
            f"• Daily Loss Limit: `₹{snap.rules.daily_loss_limit:,.0f}`\n"
            f"• Max Trades/Day: `{snap.rules.max_trades_per_day}`\n"
            f"• Block Averaging Down: `{'ON' if snap.rules.block_averaging_down else 'OFF'}`\n"
            "_No resets or limit increases permitted until 08:00 IST tomorrow._"
        )
        await self.send_message(msg, snap.telegram_bot_token, snap.telegram_chat_id)

    async def send_drawdown_warning(
        self, snap: SessionSnapshot, pct: int, current_mtm: float, limit: float
    ) -> None:
        remaining = max(0.0, limit + current_mtm)
        msg = (
            f"⚠️ *{pct}% DRAWDOWN WARNING*\n"
            f"Current MTM: `₹{current_mtm:,.2f}`\n"
            f"Daily Loss Limit: `₹{limit:,.2f}`\n"
            f"Remaining Risk Buffer: `₹{remaining:,.2f}`"
        )
        await self.send_message(msg, snap.telegram_bot_token, snap.telegram_chat_id)

    async def send_per_lot_sl_alert(
        self,
        snap: SessionSnapshot,
        symbol: str,
        lots: float,
        exit_price: float,
        pnl: float,
        remaining_risk: float,
    ) -> None:
        msg = (
            "✂️ *PER-LOT SL TRIGGERED*\n"
            f"Contract: `{symbol}`\n"
            f"Lots Exited: `{lots:.2f}` @ `₹{exit_price:,.2f}`\n"
            f"Position P&L: `₹{pnl:,.2f}`\n"
            f"Remaining Daily Risk: `₹{remaining_risk:,.2f}`"
        )
        await self.send_message(msg, snap.telegram_bot_token, snap.telegram_chat_id)

    async def send_hard_stop_alert(
        self,
        snap: SessionSnapshot,
        reason: str,
        squared_off: list[OrderResult],
        final_pnl: float,
    ) -> None:
        lines = [
            "🚨 *HARD STOP TRIGGERED — ACCOUNT LOCKED*",
            f"Reason: _{reason}_",
            f"Final Day P&L: `₹{final_pnl:,.2f}`",
        ]
        if squared_off:
            lines.append("\n*Squared-Off Positions:*")
            for res in squared_off:
                lines.append(
                    f"• `{res.symbol}`: Qty `{res.quantity}` @ `₹{res.exit_price:,.2f}` ({'OK' if res.success else res.message})"
                )
        lines.append("\n🔒 Account is *BREACHED_LOCKED* until 08:00 IST tomorrow.")
        await self.send_message("\n".join(lines), snap.telegram_bot_token, snap.telegram_chat_id)

    async def send_post_breach_warning(self, snap: SessionSnapshot, details: str) -> None:
        msg = (
            "🛑 *POST-BREACH ORDER BLOCKED*\n"
            f"{details}\n"
            "Account remains locked until 08:00 IST tomorrow."
        )
        await self.send_message(msg, snap.telegram_bot_token, snap.telegram_chat_id)

    async def send_custom_alert(self, snap: SessionSnapshot, text: str) -> None:
        await self.send_message(text, snap.telegram_bot_token, snap.telegram_chat_id)

    # --- Command polling (/status, /panic only) ---
    async def start_polling(self) -> None:
        if self._running:
            return
        self._running = True
        self._poll_task = asyncio.create_task(self._poll_loop())

    async def stop_polling(self) -> None:
        self._running = False
        if self._poll_task and not self._poll_task.done():
            self._poll_task.cancel()
            try:
                await self._poll_task
            except asyncio.CancelledError:
                pass

    async def _poll_loop(self) -> None:
        while self._running:
            if not self._token or not self._chat_id:
                await asyncio.sleep(2.0)
                continue
            try:
                url = f"https://api.telegram.org/bot{self._token}/getUpdates"
                async with httpx.AsyncClient(timeout=10.0) as client:
                    resp = await client.get(
                        url,
                        params={"offset": self._last_update_id + 1, "timeout": 5},
                    )
                if resp.status_code == 200:
                    data = resp.json()
                    for upd in data.get("result", []):
                        self._last_update_id = max(self._last_update_id, int(upd["update_id"]))
                        await self._handle_update(upd)
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.debug("Telegram poll error: %s", exc)
            await asyncio.sleep(1.5)

    async def _handle_update(self, update: dict) -> None:
        msg = update.get("message") or {}
        chat_id = str((msg.get("chat") or {}).get("id", ""))
        text = str(msg.get("text", "")).strip()
        if not chat_id or chat_id != self._chat_id:
            return

        cmd = text.split()[0].lower() if text else ""
        if cmd == "/status" and self._get_status_text:
            reply = await self._get_status_text()
            await self.send_message(reply)
        elif cmd == "/panic" and self._on_panic:
            reply = await self._on_panic()
            await self.send_message(reply)
        elif cmd in {"/reset", "/unlock"}:
            await self.send_message(
                "🚫 *Action Forbidden*: HardStop enforces a strict No-Reset rule. Rules cannot be reset or unlocked mid-day."
            )

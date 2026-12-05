"""Anti-tamper daily lock & IST day-rollover logic.

Strict No-Reset Rule:
- Once locked (manually, at 09:15 IST, or upon first trade), there is NO reset,
  unlock, or limit increase until the next trading day's reset window (08:00 IST).
- While LOCKED (not BREACHED_LOCKED), rules can only be tightened (lowered).
- While BREACHED_LOCKED, no rule changes or trades are permitted.
"""

from __future__ import annotations

from datetime import datetime, time, timedelta
from typing import Callable, Optional
from zoneinfo import ZoneInfo

from guardian.models import GuardianState, RiskRules, SessionSnapshot
from guardian.storage.database import GuardianDatabase

IST = ZoneInfo("Asia/Kolkata")
DAILY_RESET_HOUR_IST = 8  # 08:00 IST daily rollover window
MARKET_OPEN_TIME_IST = time(9, 15)
MARKET_CLOSE_TIME_IST = time(15, 30)


class RuleLooseningError(PermissionError):
    """Raised when attempting to loosen/increase limits after daily lock."""


class SessionLockedError(PermissionError):
    """Raised when attempting to modify a BREACHED_LOCKED session."""


def get_guardian_session_date(now: Optional[datetime] = None) -> str:
    """Return the active IST guardian session date (YYYY-MM-DD).

    The daily reset window is 08:00 IST. Any time before 08:00 IST still belongs
    to the previous day's guardian session so overnight/early-morning restarts
    cannot bypass a lock before 08:00 IST.
    """
    current = (now or datetime.now(IST)).astimezone(IST)
    shifted = current - timedelta(hours=DAILY_RESET_HOUR_IST)
    return shifted.date().isoformat()


class StateLockManager:
    """Manages persistent daily session state with strict no-reset enforcement."""

    def __init__(
        self,
        db: GuardianDatabase,
        clock: Optional[Callable[[], datetime]] = None,
    ) -> None:
        self.db = db
        self._clock = clock or (lambda: datetime.now(IST))

    def now_ist(self) -> datetime:
        return self._clock().astimezone(IST)

    def get_snapshot(self) -> SessionSnapshot:
        session_date = get_guardian_session_date(self.now_ist())
        return self.db.get_or_create_session(session_date)

    def update_rules(self, new_rules: RiskRules) -> SessionSnapshot:
        """Update rules in SETUP, or tighten-only in LOCKED. Rejects any loosening."""
        snap = self.get_snapshot()

        if snap.state == GuardianState.BREACHED_LOCKED:
            raise SessionLockedError(
                "Session is BREACHED_LOCKED until 08:00 IST tomorrow. No changes permitted."
            )

        if snap.state == GuardianState.LOCKED:
            cur = snap.rules
            if new_rules.sl_per_lot > cur.sl_per_lot:
                raise RuleLooseningError(
                    f"Cannot increase SL Per Lot ({cur.sl_per_lot} -> {new_rules.sl_per_lot}) once locked."
                )
            if new_rules.daily_loss_limit > cur.daily_loss_limit:
                raise RuleLooseningError(
                    f"Cannot increase Daily Loss Limit ({cur.daily_loss_limit} -> {new_rules.daily_loss_limit}) once locked."
                )
            if new_rules.max_trades_per_day > cur.max_trades_per_day:
                raise RuleLooseningError(
                    f"Cannot increase Max Trades Per Day ({cur.max_trades_per_day} -> {new_rules.max_trades_per_day}) once locked."
                )
            if new_rules.max_lots_per_trade > cur.max_lots_per_trade:
                raise RuleLooseningError(
                    f"Cannot increase Max Lots Per Trade ({cur.max_lots_per_trade} -> {new_rules.max_lots_per_trade}) once locked."
                )
            if cur.block_averaging_down and not new_rules.block_averaging_down:
                raise RuleLooseningError(
                    "Cannot disable Block Averaging Down guardrail once locked."
                )
            if cur.auto_lock_at_open and not new_rules.auto_lock_at_open:
                raise RuleLooseningError(
                    "Cannot disable Auto-Lock at Market Open once locked."
                )

        snap.rules = new_rules
        self.db.save_session(snap)
        self.db.set_config(f"rules_saved:{snap.session_date}", "1")
        self.db.log_event(
            snap.session_date,
            "RULES_UPDATED" if snap.state == GuardianState.SETUP else "RULES_TIGHTENED",
            f"SL/Lot={new_rules.sl_per_lot}, DailyLimit={new_rules.daily_loss_limit}, MaxTrades={new_rules.max_trades_per_day}",
        )
        return snap

    def lock_session(self, reason: str = "Manual lock") -> SessionSnapshot:
        """Transition SETUP -> LOCKED. Idempotent if already LOCKED or BREACHED_LOCKED."""
        snap = self.get_snapshot()
        if snap.state == GuardianState.SETUP:
            snap.state = GuardianState.LOCKED
            snap.locked_at = self.now_ist().isoformat()
            self.db.save_session(snap)
            self.db.log_event(snap.session_date, "SESSION_LOCKED", reason)
        return snap

    def check_auto_lock_at_open(self) -> tuple[SessionSnapshot, bool]:
        """Auto-lock during market hours (09:15-15:30 IST) only after initial rules are saved."""
        snap = self.get_snapshot()
        if snap.state != GuardianState.SETUP or not snap.rules.auto_lock_at_open:
            return snap, False

        if self.db.get_config(f"rules_saved:{snap.session_date}") != "1":
            return snap, False

        now = self.now_ist()
        if MARKET_OPEN_TIME_IST <= now.time() <= MARKET_CLOSE_TIME_IST:
            locked = self.lock_session("Auto-locked at market open (09:15 IST)")
            return locked, True
        return snap, False

    def mark_breached_locked(self, reason: str) -> SessionSnapshot:
        """Transition any state -> BREACHED_LOCKED for the rest of the trading day."""
        snap = self.get_snapshot()
        now_iso = self.now_ist().isoformat()
        if not snap.locked_at:
            snap.locked_at = now_iso
        snap.state = GuardianState.BREACHED_LOCKED
        snap.breached_at = snap.breached_at or now_iso
        snap.breach_reason = snap.breach_reason or reason
        self.db.save_session(snap)
        self.db.log_event(snap.session_date, "BREACHED_LOCKED", reason)
        return snap

    def mark_drawdown_warned(self, level_pct: int) -> None:
        snap = self.get_snapshot()
        if level_pct == 50:
            snap.warned_50 = True
        elif level_pct == 80:
            snap.warned_80 = True
        self.db.save_session(snap)

    def record_trade_if_new(
        self, order_id: str, symbol: str, side: str, quantity: int
    ) -> tuple[SessionSnapshot, bool]:
        """Record an executed entry order and auto-lock if in SETUP."""
        snap = self.get_snapshot()
        is_new = self.db.record_trade_order(
            snap.session_date, order_id, symbol, side, quantity
        )
        if is_new:
            snap = self.get_snapshot()
            if snap.state == GuardianState.SETUP:
                snap = self.lock_session(f"Auto-locked on first trade ({symbol})")
        return snap, is_new

    def set_broker_name(self, broker_name: str) -> SessionSnapshot:
        snap = self.get_snapshot()
        snap.broker_name = broker_name
        self.db.set_config("broker_name", broker_name)
        self.db.save_session(snap)
        return snap

    def set_telegram_config(self, bot_token: str, chat_id: str) -> SessionSnapshot:
        snap = self.get_snapshot()
        snap.telegram_bot_token = bot_token.strip()
        snap.telegram_chat_id = chat_id.strip()
        self.db.set_config("telegram_bot_token", snap.telegram_bot_token)
        self.db.set_config("telegram_chat_id", snap.telegram_chat_id)
        self.db.save_session(snap)
        return snap

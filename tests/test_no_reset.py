"""Verify strict no-reset rule, tightening-only behavior, persistence, and IST 08:00 rollover."""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from guardian.engine.state_lock import (
    RuleLooseningError,
    SessionLockedError,
    StateLockManager,
    get_guardian_session_date,
)
from guardian.models import GuardianState, RiskRules
from guardian.storage.database import GuardianDatabase

IST = ZoneInfo("Asia/Kolkata")


def test_no_reset_and_no_loosening_after_lock(tmp_path):
    db_file = str(tmp_path / "no_reset.db")
    clock_time = datetime(2026, 12, 5, 9, 10, tzinfo=IST)

    db = GuardianDatabase(db_file)
    lock = StateLockManager(db, clock=lambda: clock_time)

    initial = RiskRules(
        sl_per_lot=500.0,
        daily_loss_limit=3000.0,
        max_trades_per_day=3,
        auto_lock_at_open=True,
        block_averaging_down=True,
    )
    lock.update_rules(initial)
    snap = lock.lock_session("Morning lock")
    assert snap.state == GuardianState.LOCKED

    # Attempting to increase SL per lot must be rejected
    with pytest.raises(RuleLooseningError):
        lock.update_rules(initial.model_copy(update={"sl_per_lot": 600.0}))

    # Attempting to increase Daily Loss Limit must be rejected
    with pytest.raises(RuleLooseningError):
        lock.update_rules(initial.model_copy(update={"daily_loss_limit": 4000.0}))

    # Attempting to increase Max Trades Per Day must be rejected
    with pytest.raises(RuleLooseningError):
        lock.update_rules(initial.model_copy(update={"max_trades_per_day": 5}))

    # Attempting to disable block_averaging_down must be rejected
    with pytest.raises(RuleLooseningError):
        lock.update_rules(initial.model_copy(update={"block_averaging_down": False}))

    # Tightening (lowering limits) IS allowed while LOCKED
    tightened = lock.update_rules(
        initial.model_copy(update={"sl_per_lot": 400.0, "daily_loss_limit": 2000.0, "max_trades_per_day": 2})
    )
    assert tightened.rules.sl_per_lot == 400.0
    assert tightened.rules.daily_loss_limit == 2000.0
    assert tightened.rules.max_trades_per_day == 2
    db.close()

    # Simulate process restart: state must remain LOCKED with tightened rules
    db2 = GuardianDatabase(db_file)
    lock2 = StateLockManager(db2, clock=lambda: datetime(2026, 12, 5, 11, 0, tzinfo=IST))
    reloaded = lock2.get_snapshot()
    assert reloaded.state == GuardianState.LOCKED
    assert reloaded.rules.daily_loss_limit == 2000.0

    # Mark BREACHED_LOCKED -> even tightening must be rejected
    lock2.mark_breached_locked("Daily loss limit hit")
    with pytest.raises(SessionLockedError):
        lock2.update_rules(initial.model_copy(update={"sl_per_lot": 200.0}))
    db2.close()


def test_ist_0800_rollover_window():
    # Before 08:00 IST on Dec 6 still belongs to Dec 5 session
    before_reset = datetime(2026, 12, 6, 7, 59, tzinfo=IST)
    after_reset = datetime(2026, 12, 6, 8, 0, tzinfo=IST)
    assert get_guardian_session_date(before_reset) == "2026-12-05"
    assert get_guardian_session_date(after_reset) == "2026-12-06"

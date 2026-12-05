"""Verify dynamic SL scaling by lot size (SL = SL_per_lot * num_lots)."""

from __future__ import annotations

import asyncio
from datetime import datetime
from zoneinfo import ZoneInfo

from guardian.adapters.base import MockBrokerAdapter
from guardian.engine.enforcer import RiskEnforcer
from guardian.engine.monitor import GuardianMonitor
from guardian.engine.state_lock import StateLockManager
from guardian.models import Position, RiskRules
from guardian.storage.database import GuardianDatabase

IST = ZoneInfo("Asia/Kolkata")


def test_dynamic_sl_scaling_by_lot_size(tmp_path):
    db = GuardianDatabase(str(tmp_path / "sl_test.db"))
    lock = StateLockManager(db, clock=lambda: datetime(2026, 12, 5, 9, 30, tzinfo=IST))
    lock.update_rules(
        RiskRules(
            sl_per_lot=500.0,
            daily_loss_limit=5000.0,
            max_trades_per_day=5,
            max_lots_per_trade=5,
            auto_lock_at_open=True,
            block_averaging_down=True,
        )
    )
    lock.lock_session("test")

    broker = MockBrokerAdapter()
    asyncio.run(broker.connect({}))

    # Position A: 3 lots -> allowed SL = 500 * 3 = 1500. Current PnL = -1200 (safe)
    broker.set_position(
        Position(
            symbol="NIFTY26DEC24500CE",
            quantity=75,
            lot_size=25,
            avg_price=120.0,
            ltp=104.0,
            unrealized_pnl=-1200.0,
        )
    )
    # Position B: 2 lots -> allowed SL = 500 * 2 = 1000. Current PnL = -1050 (breached!)
    broker.set_position(
        Position(
            symbol="BANKNIFTY26DEC52000PE",
            quantity=30,
            lot_size=15,
            avg_price=200.0,
            ltp=165.0,
            unrealized_pnl=-1050.0,
        )
    )

    enforcer = RiskEnforcer(broker, lock)
    monitor = GuardianMonitor(broker, lock, enforcer)
    asyncio.run(monitor.evaluate_once())

    positions = {p.symbol: p for p in asyncio.run(broker.get_positions())}
    # Position A must remain open
    assert positions["NIFTY26DEC24500CE"].quantity == 75
    # Position B must be squared off
    assert positions["BANKNIFTY26DEC52000PE"].quantity == 0
    assert len(broker.square_off_calls) == 1
    assert broker.square_off_calls[0].symbol == "BANKNIFTY26DEC52000PE"
    db.close()

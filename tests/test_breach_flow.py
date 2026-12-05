"""Verify full Global Hard Stop square-off, post-breach order rejection, max-trades, and API hooks."""

from __future__ import annotations

import asyncio
from datetime import datetime
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient

from guardian.adapters.base import MockBrokerAdapter
from guardian.engine.enforcer import RiskEnforcer
from guardian.engine.monitor import GuardianMonitor
from guardian.engine.state_lock import StateLockManager
from guardian.models import GuardianState, Order, Position, RiskRules
from guardian.server import GuardianRuntime, create_app
from guardian.storage.database import GuardianDatabase

IST = ZoneInfo("Asia/Kolkata")


def test_global_hard_stop_and_post_breach_guard(tmp_path):
    db = GuardianDatabase(str(tmp_path / "breach.db"))
    lock = StateLockManager(db, clock=lambda: datetime(2026, 12, 5, 10, 0, tzinfo=IST))
    lock.update_rules(
        RiskRules(
            sl_per_lot=2000.0,
            daily_loss_limit=3000.0,
            max_trades_per_day=3,
            max_lots_per_trade=5,
            auto_lock_at_open=True,
            block_averaging_down=True,
        )
    )
    lock.lock_session("Armed")

    broker = MockBrokerAdapter()
    asyncio.run(broker.connect({}))

    # Pending open order + 2 open positions whose combined loss breaches -3000
    broker.add_order(
        Order(order_id="OPEN-1", symbol="NIFTY26DEC24500CE", side="BUY", quantity=50, status="OPEN")
    )
    broker.set_position(
        Position(symbol="NIFTY26DEC24500CE", quantity=50, lot_size=25, avg_price=150.0, ltp=115.0, unrealized_pnl=-1750.0)
    )
    broker.set_position(
        Position(symbol="NIFTY26DEC24400PE", quantity=50, lot_size=25, avg_price=140.0, ltp=110.0, unrealized_pnl=-1500.0)
    )

    enforcer = RiskEnforcer(broker, lock)
    monitor = GuardianMonitor(broker, lock, enforcer)
    asyncio.run(monitor.evaluate_once())

    snap = lock.get_snapshot()
    assert snap.state == GuardianState.BREACHED_LOCKED
    assert "OPEN-1" in broker.cancelled_order_ids
    assert all(p.quantity == 0 for p in asyncio.run(broker.get_positions()))

    # Post-breach guard: user manually opens a new position & pending order -> must be immediately exited/cancelled
    broker.add_order(
        Order(order_id="ROGUE-OPEN", symbol="NIFTY26DEC24600CE", side="BUY", quantity=25, status="PENDING")
    )
    broker.set_position(
        Position(symbol="NIFTY26DEC24600CE", quantity=25, lot_size=25, avg_price=100.0, ltp=98.0, unrealized_pnl=-50.0)
    )
    asyncio.run(monitor.evaluate_once())

    assert "ROGUE-OPEN" in broker.cancelled_order_ids
    positions = {p.symbol: p for p in asyncio.run(broker.get_positions())}
    assert positions["NIFTY26DEC24600CE"].quantity == 0
    db.close()


def test_averaging_down_blocked(tmp_path):
    db = GuardianDatabase(str(tmp_path / "avg_down.db"))
    lock = StateLockManager(db, clock=lambda: datetime(2026, 12, 5, 10, 15, tzinfo=IST))
    lock.update_rules(RiskRules(sl_per_lot=2000.0, daily_loss_limit=5000.0, max_trades_per_day=5, max_lots_per_trade=5, block_averaging_down=True))
    lock.lock_session("Armed")

    broker = MockBrokerAdapter()
    asyncio.run(broker.connect({}))
    enforcer = RiskEnforcer(broker, lock)
    monitor = GuardianMonitor(broker, lock, enforcer)

    # Tick 1: 1 lot losing (-300)
    broker.set_position(
        Position(symbol="NIFTY26DEC24500CE", quantity=25, lot_size=25, avg_price=100.0, ltp=88.0, unrealized_pnl=-300.0)
    )
    asyncio.run(monitor.evaluate_once())
    assert broker.positions["NIFTY26DEC24500CE"].quantity == 25

    # Tick 2: User averages down to 2 lots while still losing -> auto-exit!
    broker.set_position(
        Position(symbol="NIFTY26DEC24500CE", quantity=50, lot_size=25, avg_price=94.0, ltp=86.0, unrealized_pnl=-400.0)
    )
    asyncio.run(monitor.evaluate_once())
    assert broker.positions["NIFTY26DEC24500CE"].quantity == 0
    db.close()


def test_api_no_reset_and_engine_hook(tmp_path):
    rt = GuardianRuntime(db_path=str(tmp_path / "api.db"), poll_interval=10.0)
    app = create_app(rt)
    with TestClient(app) as client:
        # Connect mock broker
        res = client.post("/api/broker/connect", json={"broker": "mock"})
        assert res.status_code == 200

        # Configure and lock rules
        rules = {
            "sl_per_lot": 500,
            "daily_loss_limit": 3000,
            "max_trades_per_day": 2,
            "auto_lock_at_open": True,
            "block_averaging_down": True,
        }
        assert client.post("/api/rules", json=rules).status_code == 200
        assert client.post("/api/lock").status_code == 200

        # Loosening via API must return 403 Forbidden
        loosened = dict(rules, daily_loss_limit=5000)
        assert client.post("/api/rules", json=loosened).status_code == 403

        # Pre-trade check allows trading initially
        chk = client.get("/api/engine/pre-trade-check").json()
        assert chk["allowed"] is True
        assert chk["trades_remaining"] == 2

        # Report 2 trades -> trades_remaining becomes 0 -> pre-trade check blocks 3rd trade
        assert client.post("/api/engine/order-event", json={"order_id": "T1", "symbol": "NIFTY", "side": "BUY", "quantity": 25}).status_code == 200
        assert client.post("/api/engine/order-event", json={"order_id": "T2", "symbol": "NIFTY", "side": "BUY", "quantity": 25}).status_code == 200
        chk2 = client.get("/api/engine/pre-trade-check").json()
        assert chk2["allowed"] is False
        assert chk2["trades_remaining"] == 0

        # Panic locks account
        assert client.post("/api/panic").status_code == 200
        chk3 = client.get("/api/engine/pre-trade-check").json()
        assert chk3["allowed"] is False
        assert chk3["state"] == "BREACHED_LOCKED"

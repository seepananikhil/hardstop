"""SQLite persistence for daily session locks, trade counts, and enforcement logs."""

from __future__ import annotations

import sqlite3
import threading
from datetime import datetime
from typing import Optional
from zoneinfo import ZoneInfo

from guardian.models import GuardianState, RiskRules, SessionSnapshot

IST = ZoneInfo("Asia/Kolkata")

DEFAULT_RULES = RiskRules(
    sl_per_lot=300.0,
    daily_loss_limit=3000.0,
    max_trades_per_day=3,
    max_lots_per_trade=1,
    auto_lock_at_open=True,
    block_averaging_down=True,
)


class GuardianDatabase:
    """Thread-safe SQLite store that persists guardian state across restarts."""

    def __init__(self, db_path: str = "hardstop.db") -> None:
        self.db_path = db_path
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("PRAGMA journal_mode=WAL;")
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS daily_sessions (
                    session_date TEXT PRIMARY KEY,
                    state TEXT NOT NULL,
                    sl_per_lot REAL NOT NULL,
                    daily_loss_limit REAL NOT NULL,
                    max_trades_per_day INTEGER NOT NULL,
                    max_lots_per_trade INTEGER NOT NULL DEFAULT 1,
                    auto_lock_at_open INTEGER NOT NULL,
                    block_averaging_down INTEGER NOT NULL,
                    trades_used INTEGER NOT NULL DEFAULT 0,
                    locked_at TEXT,
                    breached_at TEXT,
                    breach_reason TEXT,
                    warned_50 INTEGER NOT NULL DEFAULT 0,
                    warned_80 INTEGER NOT NULL DEFAULT 0,
                    broker_name TEXT NOT NULL DEFAULT 'kotak_neo',
                    telegram_bot_token TEXT NOT NULL DEFAULT '',
                    telegram_chat_id TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS seen_trade_orders (
                    session_date TEXT NOT NULL,
                    order_id TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    side TEXT NOT NULL,
                    quantity INTEGER NOT NULL,
                    recorded_at TEXT NOT NULL,
                    PRIMARY KEY (session_date, order_id)
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS enforcement_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_date TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    symbol TEXT,
                    details TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS app_config (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )
                """
            )
            cols = {r[1] for r in cur.execute("PRAGMA table_info(daily_sessions)").fetchall()}
            if "max_lots_per_trade" not in cols:
                cur.execute("ALTER TABLE daily_sessions ADD COLUMN max_lots_per_trade INTEGER NOT NULL DEFAULT 1")
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def get_config(self, key: str, default: str = "") -> str:
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM app_config WHERE key = ?", (key,)
            ).fetchone()
            return str(row["value"]) if row else default

    def set_config(self, key: str, value: str) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO app_config (key, value) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (key, value),
            )
            self._conn.commit()

    def get_or_create_session(self, session_date: str) -> SessionSnapshot:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM daily_sessions WHERE session_date = ?",
                (session_date,),
            ).fetchone()
            if row:
                return self._row_to_snapshot(row)

            now_iso = datetime.now(IST).isoformat()
            broker_name = self.get_config("broker_name", "kotak_neo")
            tg_token = self.get_config("telegram_bot_token", "")
            tg_chat = self.get_config("telegram_chat_id", "")

            self._conn.execute(
                """
                INSERT INTO daily_sessions (
                    session_date, state, sl_per_lot, daily_loss_limit,
                    max_trades_per_day, max_lots_per_trade, auto_lock_at_open, block_averaging_down,
                    trades_used, broker_name, telegram_bot_token, telegram_chat_id, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?)
                """,
                (
                    session_date,
                    GuardianState.SETUP.value,
                    DEFAULT_RULES.sl_per_lot,
                    DEFAULT_RULES.daily_loss_limit,
                    DEFAULT_RULES.max_trades_per_day,
                    DEFAULT_RULES.max_lots_per_trade,
                    int(DEFAULT_RULES.auto_lock_at_open),
                    int(DEFAULT_RULES.block_averaging_down),
                    broker_name,
                    tg_token,
                    tg_chat,
                    now_iso,
                ),
            )
            self._conn.commit()
            return self.get_or_create_session(session_date)

    def save_session(self, snapshot: SessionSnapshot) -> None:
        with self._lock:
            now_iso = datetime.now(IST).isoformat()
            self._conn.execute(
                """
                UPDATE daily_sessions SET
                    state = ?,
                    sl_per_lot = ?,
                    daily_loss_limit = ?,
                    max_trades_per_day = ?,
                    max_lots_per_trade = ?,
                    auto_lock_at_open = ?,
                    block_averaging_down = ?,
                    trades_used = ?,
                    locked_at = ?,
                    breached_at = ?,
                    breach_reason = ?,
                    warned_50 = ?,
                    warned_80 = ?,
                    broker_name = ?,
                    telegram_bot_token = ?,
                    telegram_chat_id = ?,
                    updated_at = ?
                WHERE session_date = ?
                """,
                (
                    snapshot.state.value,
                    snapshot.rules.sl_per_lot,
                    snapshot.rules.daily_loss_limit,
                    snapshot.rules.max_trades_per_day,
                    snapshot.rules.max_lots_per_trade,
                    int(snapshot.rules.auto_lock_at_open),
                    int(snapshot.rules.block_averaging_down),
                    snapshot.trades_used,
                    snapshot.locked_at,
                    snapshot.breached_at,
                    snapshot.breach_reason,
                    int(snapshot.warned_50),
                    int(snapshot.warned_80),
                    snapshot.broker_name,
                    snapshot.telegram_bot_token,
                    snapshot.telegram_chat_id,
                    now_iso,
                    snapshot.session_date,
                ),
            )
            self._conn.commit()

    def record_trade_order(
        self, session_date: str, order_id: str, symbol: str, side: str, quantity: int
    ) -> bool:
        """Record an executed entry order idempotently. Returns True if newly recorded."""
        with self._lock:
            existing = self._conn.execute(
                "SELECT 1 FROM seen_trade_orders WHERE session_date = ? AND order_id = ?",
                (session_date, order_id),
            ).fetchone()
            if existing:
                return False

            now_iso = datetime.now(IST).isoformat()
            self._conn.execute(
                """
                INSERT INTO seen_trade_orders (
                    session_date, order_id, symbol, side, quantity, recorded_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (session_date, order_id, symbol, side, quantity, now_iso),
            )
            self._conn.execute(
                "UPDATE daily_sessions SET trades_used = trades_used + 1, updated_at = ? WHERE session_date = ?",
                (now_iso, session_date),
            )
            self._conn.commit()
            return True

    def log_event(
        self, session_date: str, event_type: str, details: str, symbol: Optional[str] = None
    ) -> None:
        with self._lock:
            now_iso = datetime.now(IST).isoformat()
            self._conn.execute(
                """
                INSERT INTO enforcement_events (session_date, event_type, symbol, details, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (session_date, event_type, symbol, details, now_iso),
            )
            self._conn.commit()

    def get_recent_events(self, session_date: str, limit: int = 30) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT event_type, symbol, details, created_at
                FROM enforcement_events
                WHERE session_date = ?
                ORDER BY id DESC
                LIMIT ?
                """,
                (session_date, limit),
            ).fetchall()
            return [dict(r) for r in rows]

    @staticmethod
    def _row_to_snapshot(row: sqlite3.Row) -> SessionSnapshot:
        return SessionSnapshot(
            session_date=row["session_date"],
            state=GuardianState(row["state"]),
            rules=RiskRules(
                sl_per_lot=float(row["sl_per_lot"]),
                daily_loss_limit=float(row["daily_loss_limit"]),
                max_trades_per_day=int(row["max_trades_per_day"]),
                max_lots_per_trade=int(row["max_lots_per_trade"]),
                auto_lock_at_open=bool(row["auto_lock_at_open"]),
                block_averaging_down=bool(row["block_averaging_down"]),
            ),
            trades_used=int(row["trades_used"]),
            locked_at=row["locked_at"],
            breached_at=row["breached_at"],
            breach_reason=row["breach_reason"],
            warned_50=bool(row["warned_50"]),
            warned_80=bool(row["warned_80"]),
            broker_name=row["broker_name"],
            telegram_bot_token=row["telegram_bot_token"],
            telegram_chat_id=row["telegram_chat_id"],
        )

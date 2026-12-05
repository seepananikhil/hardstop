"""Standalone FastAPI Risk Guardian server, WebSocket stream, and Engine Hook API."""

from __future__ import annotations

import os
import sys
import webbrowser
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from guardian.adapters.base import BrokerAdapter, MockBrokerAdapter
from guardian.adapters.kotak_neo import KotakNeoAdapter
from guardian.engine.enforcer import RiskEnforcer
from guardian.engine.monitor import GuardianMonitor
from guardian.engine.state_lock import (
    RuleLooseningError,
    SessionLockedError,
    StateLockManager,
)
from guardian.models import GuardianState, Order, Position, RiskRules
from guardian.notifications.telegram_bot import TelegramNotifier
from guardian.storage.database import GuardianDatabase

load_dotenv()

_BASE_DIR = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent.parent))
UI_DIR = _BASE_DIR / "ui"


class BrokerConnectRequest(BaseModel):
    broker: str = "kotak_neo"
    consumer_key: str = ""
    access_token: str = ""
    session_token: str = ""
    sid: str = ""
    mobile: str = ""
    ucc: str = ""
    mpin: str = ""
    totp: str = ""
    totp_secret: str = ""
    base_url: str = "https://gw-napi.kotaksecurities.com"


class TelegramConfigRequest(BaseModel):
    bot_token: str
    chat_id: str


class EngineOrderEvent(BaseModel):
    order_id: str
    symbol: str
    side: str
    quantity: int
    status: str = "COMPLETE"
    price: float = 0.0


class TradeOrderRequest(BaseModel):
    symbol: str
    side: str  # BUY or SELL
    quantity: int
    lot_size: int = 1
    order_type: str = "MARKET"
    price: float = 0.0
    exchange: str = "nse_fo"
    product: str = "NRML"


class ExitPositionRequest(BaseModel):
    symbol: str


class QuickScalpRequest(BaseModel):
    index: str = "NIFTY"  # NIFTY or SENSEX
    expiry: str = ""  # YYYY-MM-DD
    strike: int
    option_type: str  # CE or PE
    lots: int = 1
    side: str = "BUY"  # BUY or SELL


def _build_kotak_option_symbol(index: str, expiry_yyyy_mm_dd: str, strike: int, opt_type: str) -> tuple[str, str, int]:
    """Build Kotak Neo weekly option symbol, exchange, and default lot size."""
    idx = index.strip().upper()
    is_sx = idx == "SENSEX"
    exchange = "bse_fo" if is_sx else "nse_fo"
    lot_size = 20 if is_sx else 75

    # Format: NIFTY26D0924500CE (YY + 1-9/O/N/D + DD)
    dt = datetime.strptime(expiry_yyyy_mm_dd, "%Y-%m-%d")
    yy = dt.strftime("%y")
    m_map = {10: "O", 11: "N", 12: "D"}
    m_code = m_map.get(dt.month, str(dt.month))
    dd = dt.strftime("%d")
    sym = f"{idx}{yy}{m_code}{dd}{int(strike)}{opt_type.strip().upper()}"
    return sym, exchange, lot_size


def _compute_auto_sized_rules(balance: float, current_rules: RiskRules) -> RiskRules:
    """Compute default rules from account fund: 15% Daily Limit, SL/Lot = Daily Limit / Max Trades, 1 lot per 25k."""
    daily_limit = max(500.0, round(balance * 0.15, -1))
    trades = max(1, int(current_rules.max_trades_per_day))
    sl_per_lot = max(100.0, round((daily_limit / trades), -1))
    max_lots = max(1, int(balance // 25000))
    return current_rules.model_copy(
        update={
            "daily_loss_limit": daily_limit,
            "sl_per_lot": sl_per_lot,
            "max_lots_per_trade": max_lots,
        }
    )


class GuardianRuntime:
    """Holds all live standalone guardian components."""

    def __init__(self, db_path: Optional[str] = None, poll_interval: Optional[float] = None) -> None:
        resolved_db = db_path or os.getenv("HARDSTOP_DB_PATH", "hardstop.db")
        resolved_interval = poll_interval or float(os.getenv("HARDSTOP_POLL_INTERVAL", "0.5"))

        self.db = GuardianDatabase(resolved_db)
        self.state_lock = StateLockManager(self.db)

        default_broker = os.getenv("HARDSTOP_BROKER", "kotak_neo").lower()
        self.broker: BrokerAdapter = (
            MockBrokerAdapter() if default_broker == "mock" else KotakNeoAdapter()
        )

        self.notifier = TelegramNotifier(
            get_status_text=self._telegram_status_text,
            on_panic=self._telegram_panic,
        )
        snap = self.state_lock.get_snapshot()
        tg_token = snap.telegram_bot_token or os.getenv("TELEGRAM_BOT_TOKEN", "")
        tg_chat = snap.telegram_chat_id or os.getenv("TELEGRAM_CHAT_ID", "")
        if tg_token and tg_chat:
            self.notifier.configure(tg_token, tg_chat)

        self.enforcer = RiskEnforcer(self.broker, self.state_lock, self.notifier)
        self.ws_clients: set[WebSocket] = set()
        self.account_balance: Optional[float] = None
        self.rules_customized: bool = False
        self._spot_cache: dict[str, tuple[float, float]] = {}  # index -> (ts, spot)
        self.monitor = GuardianMonitor(
            broker=self.broker,
            state_lock=self.state_lock,
            enforcer=self.enforcer,
            notifier=self.notifier,
            poll_interval=resolved_interval,
            on_tick=self.broadcast_status,
        )

    async def auto_connect_broker(self) -> None:
        """Auto-connect to Kotak Neo on startup if credentials are saved in DB or .env."""
        consumer_key = self.db.get_config("kotak_consumer_key") or os.getenv("KOTAK_CONSUMER_KEY", "")
        mobile = self.db.get_config("kotak_mobile") or os.getenv("KOTAK_MOBILE", "")
        ucc = self.db.get_config("kotak_ucc") or os.getenv("KOTAK_UCC", "")
        mpin = self.db.get_config("kotak_mpin") or os.getenv("KOTAK_MPIN", "")
        totp_secret = self.db.get_config("kotak_totp_secret") or os.getenv("KOTAK_TOTP_SECRET", "")
        access_token = os.getenv("KOTAK_ACCESS_TOKEN", "")
        session_token = os.getenv("KOTAK_SESSION_TOKEN", "")
        sid = os.getenv("KOTAK_SID", "")

        if not (consumer_key and (mobile or ucc) and mpin and totp_secret) and not (session_token or access_token):
            return

        adapter = KotakNeoAdapter()
        ok = await adapter.connect(
            {
                "consumer_key": consumer_key,
                "mobile": mobile,
                "ucc": ucc,
                "mpin": mpin,
                "totp_secret": totp_secret,
                "access_token": access_token,
                "session_token": session_token,
                "sid": sid,
            }
        )
        if ok:
            self.broker = adapter
            self.monitor.set_broker(adapter)
            self.state_lock.set_broker_name("kotak_neo")
            balance = await adapter.get_balance()
            self.account_balance = balance
            snap = self.state_lock.get_snapshot()
            if balance and balance > 0 and snap.state == GuardianState.SETUP and not self.rules_customized:
                self.state_lock.update_rules(_compute_auto_sized_rules(balance, snap.rules))
            await adapter.start_stream(on_update=self.monitor.evaluate_once)

    async def _telegram_status_text(self) -> str:
        status = await self.build_status_payload()
        return (
            "📊 *HARDSTOP LIVE STATUS*\n"
            f"State: `{status['state']}`\n"
            f"Current MTM: `₹{status['current_mtm']:,.2f}`\n"
            f"Remaining Daily Risk: `₹{status['remaining_daily_risk']:,.2f}`\n"
            f"Trades Used: `{status['trades_used']} / {status['rules']['max_trades_per_day']}`"
        )

    async def _telegram_panic(self) -> str:
        await self.enforcer.trigger_hard_stop(reason="Manual /panic triggered via Telegram")
        return "🚨 *PANIC EXECUTED*: All positions squared off, open orders cancelled, account locked until 08:00 IST tomorrow."

    async def build_status_payload(self) -> dict[str, Any]:
        snap = self.state_lock.get_snapshot()
        mtm = self.monitor.last_mtm if self.broker.is_connected() else 0.0
        positions = self.monitor.last_positions if self.broker.is_connected() else []
        unrealized_total = sum(p.unrealized_pnl for p in positions) if self.broker.is_connected() else 0.0
        realized_total = mtm - unrealized_total
        remaining_risk = max(0.0, snap.rules.daily_loss_limit + mtm)

        return {
            "session_date": snap.session_date,
            "state": snap.state.value,
            "account_balance": round(self.account_balance, 2) if self.account_balance is not None else None,
            "broker": {
                "name": self.broker.name,
                "connected": self.broker.is_connected(),
            },
            "rules": snap.rules.model_dump(),
            "trades_used": snap.trades_used,
            "trades_remaining": max(0, snap.rules.max_trades_per_day - snap.trades_used),
            "current_mtm": round(mtm, 2),
            "realized_pnl": round(realized_total, 2),
            "unrealized_pnl": round(unrealized_total, 2),
            "remaining_daily_risk": round(remaining_risk, 2),
            "locked_at": snap.locked_at,
            "breached_at": snap.breached_at,
            "breach_reason": snap.breach_reason,
            "telegram_configured": bool(snap.telegram_bot_token and snap.telegram_chat_id),
            "saved_config": {
                "consumer_key": self.db.get_config("kotak_consumer_key"),
                "mobile": self.db.get_config("kotak_mobile"),
                "ucc": self.db.get_config("kotak_ucc"),
                "has_mpin": bool(self.db.get_config("kotak_mpin")),
                "has_totp_secret": bool(self.db.get_config("kotak_totp_secret")),
                "telegram_chat_id": snap.telegram_chat_id,
                "has_telegram_token": bool(snap.telegram_bot_token),
            },
            "positions": [
                {
                    "symbol": p.symbol,
                    "quantity": p.quantity,
                    "lot_size": p.lot_size,
                    "num_lots": round(p.num_lots, 2),
                    "avg_price": round(p.avg_price, 2),
                    "ltp": round(p.ltp, 2),
                    "unrealized_pnl": round(p.unrealized_pnl, 2),
                    "allowed_sl": round(snap.rules.sl_per_lot * p.num_lots, 2),
                }
                for p in positions
                if p.is_open
            ],
            "events": self.db.get_recent_events(snap.session_date, limit=15),
        }

    async def broadcast_status(self) -> None:
        if not self.ws_clients:
            return
        payload = await self.build_status_payload()
        dead: list[WebSocket] = []
        for ws in list(self.ws_clients):
            try:
                await ws.send_json(payload)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self.ws_clients.discard(ws)


def create_app(runtime: Optional[GuardianRuntime] = None) -> FastAPI:
    rt = runtime or GuardianRuntime()

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        await rt.auto_connect_broker()
        await rt.monitor.start()
        await rt.notifier.start_polling()
        yield
        await rt.monitor.stop()
        await rt.notifier.stop_polling()
        await rt.broker.disconnect()
        rt.db.close()

    app = FastAPI(title="HardStop Risk Guardian", version="1.0.0", lifespan=lifespan)
    app.state.runtime = rt

    if UI_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(UI_DIR)), name="static")

    @app.get("/")
    async def serve_ui():
        index = UI_DIR / "index.html"
        if not index.exists():
            return {"service": "HardStop Risk Guardian", "status": "running"}
        return FileResponse(str(index), headers={"Cache-Control": "no-store"})

    @app.get("/app.js")
    async def serve_app_js():
        js_file = UI_DIR / "app.js"
        if not js_file.exists():
            raise HTTPException(status_code=404, detail="app.js not found")
        return FileResponse(str(js_file), media_type="application/javascript", headers={"Cache-Control": "no-store"})

    @app.get("/api/status")
    async def get_status():
        return await rt.build_status_payload()

    @app.post("/api/broker/connect")
    async def connect_broker(req: BrokerConnectRequest):
        broker_name = req.broker.lower().strip()
        if broker_name == "mock":
            adapter: BrokerAdapter = MockBrokerAdapter()
        elif broker_name == "kotak_neo":
            adapter = KotakNeoAdapter(base_url=req.base_url)
        else:
            raise HTTPException(status_code=400, detail=f"Broker '{req.broker}' is not yet supported.")

        if broker_name == "kotak_neo":
            req_dict = req.model_dump()
            if not req_dict["consumer_key"]:
                req_dict["consumer_key"] = rt.db.get_config("kotak_consumer_key")
            if not req_dict["mobile"]:
                req_dict["mobile"] = rt.db.get_config("kotak_mobile")
            if not req_dict["ucc"]:
                req_dict["ucc"] = rt.db.get_config("kotak_ucc")
            if not req_dict["mpin"]:
                req_dict["mpin"] = rt.db.get_config("kotak_mpin")
            if not req_dict["totp"] and not req_dict["totp_secret"]:
                req_dict["totp_secret"] = rt.db.get_config("kotak_totp_secret")
            ok = await adapter.connect(req_dict)
        else:
            ok = await adapter.connect(req.model_dump())
        if not ok:
            detail = getattr(adapter, "last_error", "") or "Broker authentication failed. Check credentials."
            raise HTTPException(status_code=401, detail=detail)

        await rt.broker.disconnect()
        rt.broker = adapter
        rt.monitor.set_broker(adapter)
        rt.state_lock.set_broker_name(broker_name)

        if broker_name == "kotak_neo":
            if req.consumer_key:
                rt.db.set_config("kotak_consumer_key", req.consumer_key.strip())
            if req.mobile:
                rt.db.set_config("kotak_mobile", req.mobile.strip())
            if req.ucc:
                rt.db.set_config("kotak_ucc", req.ucc.strip())
            if req.mpin:
                rt.db.set_config("kotak_mpin", req.mpin.strip())
            if req.totp_secret:
                rt.db.set_config("kotak_totp_secret", req.totp_secret.strip())

        # Fetch account balance and auto-size default rules if still in SETUP and not yet customized
        balance = await adapter.get_balance()
        rt.account_balance = balance
        snap = rt.state_lock.get_snapshot()
        if balance and balance > 0 and snap.state == GuardianState.SETUP and not rt.rules_customized:
            rt.state_lock.update_rules(_compute_auto_sized_rules(balance, snap.rules))

        await adapter.start_stream(on_update=rt.monitor.evaluate_once)
        await rt.monitor.evaluate_once()
        return {"connected": True, "broker": broker_name, "account_balance": balance}

    @app.post("/api/telegram/config")
    async def configure_telegram(req: TelegramConfigRequest):
        rt.state_lock.set_telegram_config(req.bot_token, req.chat_id)
        rt.notifier.configure(req.bot_token, req.chat_id)
        return {"configured": True}

    @app.post("/api/telegram/test")
    async def test_telegram(req: TelegramConfigRequest):
        rt.state_lock.set_telegram_config(req.bot_token, req.chat_id)
        ok = await rt.notifier.send_test_ping(req.bot_token, req.chat_id)
        if not ok:
            raise HTTPException(status_code=400, detail="Failed to send Telegram test ping. Verify bot token and chat ID.")
        return {"sent": True}

    @app.post("/api/rules")
    async def update_rules(rules: RiskRules):
        try:
            snap = rt.state_lock.update_rules(rules)
            rt.rules_customized = True
            return {"state": snap.state.value, "rules": snap.rules.model_dump()}
        except (RuleLooseningError, SessionLockedError) as exc:
            raise HTTPException(status_code=403, detail=str(exc))

    @app.post("/api/rules/auto-size")
    async def auto_size_rules():
        """Fetch live broker balance and set 15% daily loss limit & 5% SL per lot (SETUP only)."""
        snap = rt.state_lock.get_snapshot()
        if snap.state != GuardianState.SETUP:
            raise HTTPException(status_code=403, detail="Cannot auto-size rules once session is locked.")
        balance = await rt.broker.get_balance()
        if balance is None or balance <= 0:
            raise HTTPException(status_code=400, detail="Broker balance unavailable. Connect Kotak Neo first.")
        rt.account_balance = balance
        updated = rt.state_lock.update_rules(_compute_auto_sized_rules(balance, snap.rules))
        return {"account_balance": balance, "rules": updated.rules.model_dump()}

    @app.post("/api/lock")
    async def lock_rules():
        snap = rt.state_lock.get_snapshot()
        was_setup = snap.state == GuardianState.SETUP
        snap = rt.state_lock.lock_session("Manual lock via UI")
        if was_setup:
            await rt.notifier.send_armed_alert(snap)
        return {"state": snap.state.value, "locked_at": snap.locked_at}

    @app.post("/api/panic")
    async def panic_square_off():
        results = await rt.enforcer.trigger_hard_stop(reason="Manual Panic Square-Off via UI")
        return {
            "state": GuardianState.BREACHED_LOCKED.value,
            "squared_off": len(results),
        }

    # --- Guarded Buy / Sell & 1-Click Exit ---
    @app.post("/api/trade/order")
    async def place_trade_order(req: TradeOrderRequest):
        """Place a BUY or SELL order only if HardStop Risk Rules allow it."""
        if not rt.broker.is_connected():
            raise HTTPException(status_code=400, detail="Broker not connected.")

        snap = rt.state_lock.get_snapshot()
        if snap.state == GuardianState.BREACHED_LOCKED:
            raise HTTPException(status_code=403, detail="Account is BREACHED_LOCKED until 08:00 IST tomorrow.")

        mtm = rt.monitor.last_mtm
        remaining_risk = max(0.0, snap.rules.daily_loss_limit + mtm)
        if remaining_risk <= 0:
            raise HTTPException(status_code=403, detail="Daily loss limit exhausted.")

        if snap.trades_used >= snap.rules.max_trades_per_day:
            raise HTTPException(status_code=403, detail=f"Max trades per day ({snap.rules.max_trades_per_day}) reached.")

        lots = req.quantity / max(1, req.lot_size)
        if lots > snap.rules.max_lots_per_trade:
            raise HTTPException(
                status_code=403,
                detail=f"Order size ({lots:.1f} lots) exceeds Max Lots/Trade ({snap.rules.max_lots_per_trade}).",
            )

        res = await rt.broker.place_order(
            symbol=req.symbol,
            side=req.side,
            quantity=req.quantity,
            order_type=req.order_type,
            price=req.price,
            exchange=req.exchange,
            product=req.product,
        )
        if not res.success:
            raise HTTPException(status_code=400, detail=res.message or "Order rejected by broker.")

        await rt.monitor.evaluate_once()
        return {"success": True, "order_id": res.order_id, "message": res.message}

    @app.post("/api/trade/exit")
    async def exit_open_position(req: ExitPositionRequest):
        """1-click market exit for an open position."""
        if not rt.broker.is_connected():
            raise HTTPException(status_code=400, detail="Broker not connected.")
        positions = await rt.broker.get_positions()
        target = next((p for p in positions if p.is_open and p.symbol == req.symbol), None)
        if not target:
            raise HTTPException(status_code=404, detail=f"No open position found for {req.symbol}.")
        res = await rt.broker.square_off_position(target)
        if res.order_id:
            rt.enforcer.enforcer_order_ids.add(res.order_id)
        await rt.monitor.evaluate_once()
        return {"success": res.success, "order_id": res.order_id, "message": res.message}

    @app.post("/api/trade/quick-scalp")
    async def quick_scalp_order(req: QuickScalpRequest):
        """Fast 1-click NIFTY/SENSEX CE/PE scalp order with HardStop guardrail enforcement."""
        if not rt.broker.is_connected():
            raise HTTPException(status_code=400, detail="Broker not connected.")

        snap = rt.state_lock.get_snapshot()
        if snap.state == GuardianState.BREACHED_LOCKED:
            raise HTTPException(status_code=403, detail="Account is BREACHED_LOCKED until 08:00 IST tomorrow.")

        mtm = rt.monitor.last_mtm
        remaining_risk = max(0.0, snap.rules.daily_loss_limit + mtm)
        if remaining_risk <= 0:
            raise HTTPException(status_code=403, detail="Daily loss limit exhausted.")

        if snap.trades_used >= snap.rules.max_trades_per_day:
            raise HTTPException(status_code=403, detail=f"Max trades per day ({snap.rules.max_trades_per_day}) reached.")

        if req.lots > snap.rules.max_lots_per_trade:
            raise HTTPException(
                status_code=403,
                detail=f"Order size ({req.lots} lots) exceeds Max Lots/Trade ({snap.rules.max_lots_per_trade}).",
            )

        symbol, exchange, lot_size = _build_kotak_option_symbol(
            req.index, req.expiry, req.strike, req.option_type
        )
        qty = req.lots * lot_size
        res = await rt.broker.place_order(
            symbol=symbol,
            side=req.side,
            quantity=qty,
            order_type="MARKET",
            exchange=exchange,
            product="NRML",
        )
        if not res.success:
            raise HTTPException(status_code=400, detail=res.message or "Order rejected by broker.")

        await rt.monitor.evaluate_once()
        return {"success": True, "symbol": symbol, "quantity": qty, "order_id": res.order_id}

    @app.get("/api/market/spot")
    async def get_market_spot(index: str = "NIFTY"):
        """Lightweight live spot & ATM strike lookup (cached 30s)."""
        import time
        import httpx

        idx = index.strip().upper()
        is_sx = idx == "SENSEX"
        step = 100 if is_sx else 50
        now_ts = time.time()
        cached = rt._spot_cache.get(idx)
        if cached and (now_ts - cached[0]) < 30.0:
            spot = cached[1]
            return {"index": idx, "spot": spot, "atm": int(round(spot / step) * step)}

        ticker = "%5EBSESN" if is_sx else "%5ENSEI"
        spot = 0.0
        try:
            async with httpx.AsyncClient(timeout=3.0) as client:
                r = await client.get(
                    f"https://query1.finance.yahoo.com/v8/finance/chart/{ticker}?interval=1d&range=1d",
                    headers={"User-Agent": "Mozilla/5.0"},
                )
                if r.status_code == 200:
                    meta = r.json()["chart"]["result"][0]["meta"]
                    spot = float(meta.get("regularMarketPrice") or meta.get("previousClose") or 0)
        except Exception:
            pass

        if spot > 0:
            rt._spot_cache[idx] = (now_ts, spot)
            atm = int(round(spot / step) * step)
            return {"index": idx, "spot": round(spot, 2), "atm": atm}

        fallback = 82000 if is_sx else 25250
        return {"index": idx, "spot": None, "atm": fallback}

    # --- External Trading Engine Hooks ---
    @app.get("/api/engine/pre-trade-check")
    async def engine_pre_trade_check():
        """Lightweight endpoint for an external trading engine to query before placing orders."""
        snap = rt.state_lock.get_snapshot()
        mtm = rt.monitor.last_mtm if rt.broker.is_connected() else 0.0
        remaining_risk = max(0.0, snap.rules.daily_loss_limit + mtm)
        trades_remaining = max(0, snap.rules.max_trades_per_day - snap.trades_used)

        if snap.state == GuardianState.BREACHED_LOCKED:
            return {
                "allowed": False,
                "state": snap.state.value,
                "reason": snap.breach_reason or "Account is BREACHED_LOCKED until 08:00 IST tomorrow.",
                "remaining_daily_risk": 0.0,
                "trades_remaining": 0,
            }
        if trades_remaining <= 0:
            return {
                "allowed": False,
                "state": snap.state.value,
                "reason": "Max trades per day reached.",
                "remaining_daily_risk": round(remaining_risk, 2),
                "trades_remaining": 0,
            }
        if remaining_risk <= 0:
            return {
                "allowed": False,
                "state": snap.state.value,
                "reason": "Daily loss limit exhausted.",
                "remaining_daily_risk": 0.0,
                "trades_remaining": trades_remaining,
            }
        return {
            "allowed": True,
            "state": snap.state.value,
            "reason": "OK",
            "remaining_daily_risk": round(remaining_risk, 2),
            "trades_remaining": trades_remaining,
        }

    @app.post("/api/engine/order-event")
    async def engine_order_event(event: EngineOrderEvent):
        """Webhook for an external trading engine to report an executed order."""
        snap = rt.state_lock.get_snapshot()
        if snap.state == GuardianState.BREACHED_LOCKED:
            if isinstance(rt.broker, MockBrokerAdapter):
                rt.broker.add_order(
                    Order(
                        order_id=event.order_id,
                        symbol=event.symbol,
                        side=event.side,
                        quantity=event.quantity,
                        status=event.status,
                        price=event.price,
                    )
                )
            await rt.monitor.evaluate_once()
            raise HTTPException(
                status_code=403,
                detail="Order rejected/squared-off: Account is BREACHED_LOCKED.",
            )

        if event.status.upper() == "COMPLETE":
            was_setup = snap.state == GuardianState.SETUP
            snap, is_new = rt.state_lock.record_trade_if_new(
                event.order_id, event.symbol, event.side, event.quantity
            )
            if is_new and was_setup and snap.state == GuardianState.LOCKED:
                await rt.notifier.send_armed_alert(snap)

        return {"state": snap.state.value, "trades_used": snap.trades_used}

    @app.websocket("/ws")
    async def websocket_endpoint(websocket: WebSocket):
        await websocket.accept()
        rt.ws_clients.add(websocket)
        try:
            await websocket.send_json(await rt.build_status_payload())
            while True:
                await websocket.receive_text()
        except WebSocketDisconnect:
            rt.ws_clients.discard(websocket)
        except Exception:
            rt.ws_clients.discard(websocket)

    return app


app = create_app()

if __name__ == "__main__":
    import threading
    import uvicorn

    host = os.getenv("HARDSTOP_HOST", "127.0.0.1")
    port = int(os.getenv("HARDSTOP_PORT", "8765"))
    if getattr(sys, "frozen", False):
        threading.Timer(1.5, lambda: webbrowser.open(f"http://{host}:{port}")).start()
    uvicorn.run(app, host=host, port=port, reload=False)

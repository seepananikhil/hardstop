"""Kotak Neo Trade API & WebSocket adapter implementation.

Supports:
- Session-token / OAuth2 bearer authentication (consumer_key, access_token, session_token, sid)
- REST endpoints for positions, order book, order placement (MARKET exit), and order cancellation
- WebSocket feed hook with automatic 1-second REST polling fallback in GuardianMonitor
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import struct
import time
from typing import Awaitable, Callable, Optional

import httpx
import websockets

from guardian.adapters.base import BrokerAdapter
from guardian.models import Order, OrderResult, Position

logger = logging.getLogger("hardstop.kotak_neo")


def generate_totp(secret: str, interval: int = 30, digits: int = 6) -> str:
    """Generate a standard RFC 6238 6-digit TOTP from a Base32 secret."""
    cleaned = secret.strip().replace(" ", "").upper()
    pad = (-len(cleaned)) % 8
    key = base64.b32decode(cleaned + ("=" * pad), casefold=True)
    counter = int(time.time()) // interval
    msg = struct.pack(">Q", counter)
    digest = hmac.new(key, msg, hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    code = (struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF) % (10**digits)
    return str(code).zfill(digits)


class KotakNeoAdapter(BrokerAdapter):
    """Kotak Neo API & WebSocket implementation of BrokerAdapter."""

    name = "kotak_neo"

    def __init__(self, base_url: str = "https://gw-napi.kotaksecurities.com") -> None:
        self.base_url = base_url.rstrip("/")
        self.consumer_key: str = ""
        self.access_token: str = ""
        self.session_token: str = ""
        self.sid: str = ""
        self.ws_url: str = "wss://mlhsm.kotaksecurities.com"
        self._connected: bool = False
        self.last_error: str = ""
        self._path_prefix: str = "/Orders/2.0"
        self._client: Optional[httpx.AsyncClient] = None
        self._ws_task: Optional[asyncio.Task] = None

    def _ep(self, quick_path: str) -> str:
        """Build endpoint path without duplicating /Orders/2.0 if base_url already includes it."""
        if self.base_url.endswith("/Orders/2.0"):
            return quick_path
        return f"{self._path_prefix}{quick_path}"

    def _headers(self, form: bool = False) -> dict[str, str]:
        headers = {
            "Accept": "application/json",
        }
        if not form:
            headers["Content-Type"] = "application/json"
        if self.access_token:
            headers["Authorization"] = f"Bearer {self.access_token}"
        elif self.consumer_key:
            headers["Authorization"] = self.consumer_key
        if self.session_token:
            headers["Auth"] = self.session_token
        if self.sid:
            headers["Sid"] = self.sid
        if self.consumer_key:
            headers["neo-fin-key"] = "neotradeapi"
        return headers

    async def connect(self, credentials: dict) -> bool:
        self.consumer_key = str(credentials.get("consumer_key", "")).strip()
        self.access_token = str(credentials.get("access_token", "")).strip()
        self.session_token = str(credentials.get("session_token", "")).strip()
        self.sid = str(credentials.get("sid", "")).strip()
        mobile = str(credentials.get("mobile", "")).strip()
        ucc = str(credentials.get("ucc", "")).strip()
        mpin = str(credentials.get("mpin", "")).strip()
        totp_raw = str(credentials.get("totp", "")).strip()
        totp_secret = str(credentials.get("totp_secret", "")).strip()

        if totp_secret:
            totp = generate_totp(totp_secret)
        elif totp_raw and not (totp_raw.isdigit() and len(totp_raw) == 6):
            totp = generate_totp(totp_raw)
        else:
            totp = totp_raw
        if credentials.get("base_url"):
            self.base_url = str(credentials["base_url"]).rstrip("/")

        if self._client is None:
            self._client = httpx.AsyncClient(base_url=self.base_url, timeout=6.0)

        auth_header = f"Bearer {self.access_token}" if self.access_token else self.consumer_key
        self.last_error = ""

        # Kotak Neo TOTP + MPIN login flow (mis.kotaksecurities.com)
        if not self.session_token and (mobile or ucc) and mpin and totp and auth_header:
            try:
                totp_payload = {"totp": totp}
                if mobile:
                    totp_payload["mobileNumber"] = mobile
                if ucc:
                    totp_payload["ucc"] = ucc

                async with httpx.AsyncClient(timeout=15.0) as auth_client:
                    totp_resp = await auth_client.post(
                        "https://mis.kotaksecurities.com/login/1.0/tradeApiLogin",
                        headers={
                            "Authorization": auth_header,
                            "neo-fin-key": "neotradeapi",
                            "Content-Type": "application/json",
                        },
                        json=totp_payload,
                    )
                    if totp_resp.status_code != 200:
                        self.last_error = f"Kotak tradeApiLogin failed ({totp_resp.status_code}): {totp_resp.text[:200]}"
                        logger.warning(self.last_error)
                        self._connected = False
                        return False

                    data = totp_resp.json().get("data", {})
                    view_token = data.get("token", "")
                    view_sid = data.get("sid", "")
                    val_resp = await auth_client.post(
                        "https://mis.kotaksecurities.com/login/1.0/tradeApiValidate",
                        headers={
                            "Authorization": auth_header,
                            "Auth": view_token,
                            "Sid": view_sid,
                            "neo-fin-key": "neotradeapi",
                            "Content-Type": "application/json",
                        },
                        json={"mpin": mpin},
                    )
                    if val_resp.status_code != 200:
                        self.last_error = f"Kotak tradeApiValidate failed ({val_resp.status_code}): {val_resp.text[:200]}"
                        logger.warning(self.last_error)
                        self._connected = False
                        return False

                    tdata = val_resp.json().get("data", {})
                    self.session_token = str(tdata.get("token", "")).strip()
                    self.sid = str(tdata.get("sid", "")).strip()
                    if tdata.get("baseUrl"):
                        self.base_url = str(tdata["baseUrl"]).rstrip("/")
                        await self._client.aclose()
                        self._client = httpx.AsyncClient(base_url=self.base_url, timeout=15.0)
            except Exception as exc:
                self.last_error = f"Kotak Neo TOTP login error: {repr(exc)}"
                logger.warning(self.last_error)
                self._connected = False
                return False

        if not (self.session_token or self.access_token):
            self.last_error = self.last_error or "Missing Consumer Key, Mobile/UCC, MPIN, or TOTP."
            self._connected = False
            return False

        # Verify session by fetching positions (auto-detect /Orders/2.0 prefix vs root)
        try:
            resp = await self._client.get(self._ep("/quick/user/positions"), headers=self._headers())
            if resp.status_code == 404 and self._path_prefix != "":
                alt = await self._client.get("/quick/user/positions", headers=self._headers())
                if alt.status_code != 404:
                    self._path_prefix = ""
                    resp = alt
            if resp.status_code in (200, 204):
                self._connected = True
                return True
            logger.warning("Kotak Neo auth check returned status %s: %s", resp.status_code, resp.text)
            self._connected = resp.status_code < 500 and resp.status_code not in (401, 403)
            return self._connected
        except Exception as exc:
            self.last_error = f"Kotak Neo connection error: {repr(exc)}"
            logger.error(self.last_error)
            self._connected = bool(self.session_token and self.sid)
            return self._connected

    async def disconnect(self) -> None:
        self._connected = False
        if self._ws_task and not self._ws_task.done():
            self._ws_task.cancel()
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    def is_connected(self) -> bool:
        return self._connected

    async def get_positions(self) -> list[Position]:
        if not self._client or not self._connected:
            return []
        try:
            resp = await self._client.get(self._ep("/quick/user/positions"), headers=self._headers())
            if resp.status_code != 200:
                return []
            payload = resp.json()
            raw_list = payload.get("data", []) if isinstance(payload, dict) else []
            positions: list[Position] = []
            for item in raw_list:
                buy_qty = int(float(item.get("flBuyQty", 0) or 0))
                sell_qty = int(float(item.get("flSellQty", 0) or 0))
                net_qty = buy_qty - sell_qty
                lot_size = int(float(item.get("lotSz", 1) or 1))
                buy_amt = float(item.get("buyAmt", 0) or 0)
                sell_amt = float(item.get("sellAmt", 0) or 0)
                ltp = float(item.get("ltp", 0) or 0)
                avg_price = (buy_amt / buy_qty) if net_qty > 0 and buy_qty > 0 else (
                    (sell_amt / sell_qty) if net_qty < 0 and sell_qty > 0 else 0.0
                )
                realized = float(item.get("realizedPnl", 0) or 0)
                unrealized = float(item.get("unrealizedPnl", 0) or 0)
                if unrealized == 0.0 and net_qty != 0 and ltp > 0 and avg_price > 0:
                    unrealized = (ltp - avg_price) * net_qty
                positions.append(
                    Position(
                        symbol=str(item.get("trdSym") or item.get("sym") or ""),
                        exchange=str(item.get("exSeg", "nse_fo")),
                        product=str(item.get("prod", "NRML")),
                        quantity=net_qty,
                        lot_size=lot_size,
                        avg_price=avg_price,
                        ltp=ltp,
                        unrealized_pnl=unrealized,
                        realized_pnl=realized,
                    )
                )
            return positions
        except Exception as exc:
            logger.warning("Kotak Neo get_positions failed: %s", exc)
            return []

    async def get_orders(self) -> list[Order]:
        if not self._client or not self._connected:
            return []
        try:
            resp = await self._client.get(self._ep("/quick/user/orders"), headers=self._headers())
            if resp.status_code != 200:
                return []
            payload = resp.json()
            raw_list = payload.get("data", []) if isinstance(payload, dict) else []
            orders: list[Order] = []
            for item in raw_list:
                status_raw = str(item.get("ordSt", "")).upper()
                orders.append(
                    Order(
                        order_id=str(item.get("nOrdNo", "")),
                        symbol=str(item.get("trdSym", "")),
                        side="BUY" if str(item.get("trnsTp", "B")).upper().startswith("B") else "SELL",
                        quantity=int(float(item.get("qty", 0) or 0)),
                        status=status_raw,
                        order_type=str(item.get("prcTp", "MKT")),
                        filled_qty=int(float(item.get("fldQty", 0) or 0)),
                        price=float(item.get("avgPrc", 0) or item.get("prc", 0) or 0),
                    )
                )
            return orders
        except Exception as exc:
            logger.warning("Kotak Neo get_orders failed: %s", exc)
            return []

    async def get_daily_mtm(self) -> float:
        positions = await self.get_positions()
        return sum(p.unrealized_pnl + p.realized_pnl for p in positions)

    async def get_balance(self) -> Optional[float]:
        """Fetch available cash/margin balance from Kotak Neo limits endpoint."""
        if not self._client or not self._connected:
            return None
        try:
            resp = await self._client.post(
                self._ep("/quick/user/limits"),
                headers=self._headers(form=True),
                data={"jData": json.dumps({"seg": "ALL", "exch": "ALL", "prod": "ALL"})},
            )
            if resp.status_code != 200:
                logger.warning("Kotak Neo get_balance status %s: %s", resp.status_code, resp.text[:200])
                return None
            payload = resp.json()
            if not isinstance(payload, dict):
                return None
            sources = [payload]
            data_field = payload.get("data")
            if isinstance(data_field, dict):
                sources.insert(0, data_field)
            elif isinstance(data_field, list) and data_field and isinstance(data_field[0], dict):
                sources.insert(0, data_field[0])
            for src in sources:
                for key in ("Net", "net", "Cash", "cash", "AvailableMargin", "availableMargin", "MarginAvailable", "CollateralValue"):
                    val = src.get(key)
                    if val is not None and str(val).strip() != "":
                        return float(val)
            logger.warning("Kotak Neo get_balance keys not found in: %s", str(payload)[:300])
            return None
        except Exception as exc:
            logger.debug("Kotak Neo get_balance failed: %s", exc)
            return None

    async def cancel_all_open_orders(self) -> list[str]:
        if not self._client or not self._connected:
            return []
        cancelled: list[str] = []
        for order in await self.get_orders():
            if order.status in {"OPEN", "PENDING", "TRIGGER PENDING", "AFTER MARKET ORDER REQ RECEIVED"}:
                try:
                    resp = await self._client.post(
                        self._ep("/quick/order/cancel"),
                        headers=self._headers(form=True),
                        data={"jData": json.dumps({"on": order.order_id, "am": "NO"})},
                    )
                    if resp.status_code == 200:
                        cancelled.append(order.order_id)
                except Exception as exc:
                    logger.error("Failed to cancel Kotak order %s: %s", order.order_id, exc)
        return cancelled

    async def square_off_position(self, position: Position) -> OrderResult:
        if not position.is_open:
            return OrderResult(success=True, symbol=position.symbol, message="Already flat")
        if not self._client or not self._connected:
            return OrderResult(success=False, symbol=position.symbol, message="Broker not connected")

        exit_side = "S" if position.quantity > 0 else "B"
        qty = str(abs(position.quantity))
        jdata = {
            "am": "NO",
            "dq": "0",
            "es": position.exchange,
            "mp": "0",
            "pc": position.product,
            "pf": "N",
            "pr": "0",
            "pt": "MKT",
            "qt": qty,
            "rt": "DAY",
            "tp": "0",
            "ts": position.symbol,
            "tt": exit_side,
        }
        try:
            resp = await self._client.post(
                self._ep("/quick/order/rule/ms/place"),
                headers=self._headers(form=True),
                data={"jData": json.dumps(jdata)},
            )
            data = resp.json() if resp.status_code == 200 else {}
            ok = resp.status_code == 200 and str(data.get("stat", "")).lower() in {"ok", "success", ""}
            return OrderResult(
                success=ok,
                order_id=str(data.get("nOrdNo", "")),
                symbol=position.symbol,
                quantity=int(qty),
                exit_price=position.ltp,
                message=str(data.get("stCode", resp.status_code)),
                raw=data if isinstance(data, dict) else {},
            )
        except Exception as exc:
            logger.error("Kotak Neo square_off_position failed for %s: %s", position.symbol, exc)
            return OrderResult(success=False, symbol=position.symbol, message=str(exc))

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
        if not self._client or not self._connected:
            return OrderResult(success=False, symbol=symbol, message="Broker not connected")

        tt = "B" if side.upper() == "BUY" else "S"
        pt = "L" if order_type.upper() == "LIMIT" else "MKT"
        jdata = {
            "am": "NO",
            "dq": "0",
            "es": exchange,
            "mp": "0",
            "pc": product,
            "pf": "N",
            "pr": str(price) if pt == "L" else "0",
            "pt": pt,
            "qt": str(quantity),
            "rt": "DAY",
            "tp": "0",
            "ts": symbol.strip().upper(),
            "tt": tt,
        }
        try:
            resp = await self._client.post(
                self._ep("/quick/order/rule/ms/place"),
                headers=self._headers(form=True),
                data={"jData": json.dumps(jdata)},
            )
            data = resp.json() if resp.status_code == 200 else {}
            ok = resp.status_code == 200 and str(data.get("stat", "")).lower() in {"ok", "success", ""}
            msg = str(data.get("errMsg") or data.get("stCode") or resp.text[:160])
            return OrderResult(
                success=ok,
                order_id=str(data.get("nOrdNo", "")),
                symbol=symbol,
                quantity=quantity,
                exit_price=price,
                message=msg,
                raw=data if isinstance(data, dict) else {},
            )
        except Exception as exc:
            logger.error("Kotak Neo place_order failed for %s: %s", symbol, exc)
            return OrderResult(success=False, symbol=symbol, message=str(exc))

    async def start_stream(self, on_update: Optional[Callable[[], Awaitable[None]]] = None) -> None:
        """Connect to Kotak Neo WebSocket feed; falls back to REST polling if WS disconnects."""
        if not self.session_token or not self.sid:
            return

        async def _ws_loop() -> None:
            while self._connected:
                try:
                    async with websockets.connect(self.ws_url) as ws:
                        auth_msg = json.dumps(
                            {
                                "type": "cn",
                                "Authorization": self.session_token,
                                "Sid": self.sid,
                                "source": "WEB",
                            }
                        )
                        await ws.send(auth_msg)
                        async for _msg in ws:
                            if not self._connected:
                                break
                            if on_update:
                                await on_update()
                except asyncio.CancelledError:
                    break
                except Exception as exc:
                    logger.debug("Kotak Neo WS reconnecting after error (REST fallback active): %s", exc)
                    await asyncio.sleep(2.0)

        self._ws_task = asyncio.create_task(_ws_loop())

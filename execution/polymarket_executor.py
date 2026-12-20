"""The application constructs only MockPolymarket. SDK clients are supplied explicitly."""

import asyncio
from decimal import Decimal
from typing import TYPE_CHECKING

import httpx

from core.models import now_ms
from execution.risk_manager import SHARES
from execution.state_machine import Operation, Signal, State

if TYPE_CHECKING:
    from polymarket import AsyncSecureClient


class PolymarketExecutor:
    def __init__(self, client: "AsyncSecureClient", http: httpx.AsyncClient, *, allow_orders=False):
        self.client = client
        self.http = http
        self.allow_orders = allow_orders

    async def balance(self):
        account = await self.client.get_balance_allowance(asset_type="COLLATERAL")
        return Decimal(account.balance) / 1_000_000

    async def trading_available(self):
        response = await self.http.get("https://polymarket.com/api/geoblock", timeout=5)
        response.raise_for_status()
        return response.json().get("blocked") is False and not await self.client.get_closed_only_mode()

    async def quote(self, market_id: str, token: str, limit: Decimal):
        market, book = await asyncio.gather(
            self.client.get_market(id=market_id), self.client.get_order_book(asset_id=token)
        )
        if not market.condition_id or market.condition_id != book.condition_id or str(book.asset_id) != token:
            raise ValueError("Market mismatch")
        if not market.state.accepting_orders or market.state.closed or not market.state.active:
            raise ValueError("Market unavailable")
        schedule = market.trading.fee_schedule
        if market.trading.fees_enabled is False:
            fee = Decimal(0)
        elif schedule and schedule.exponent == 1 and schedule.rate >= 0:
            fee = schedule.rate
        else:
            raise ValueError("Unknown fee")
        volume = sum((level.size for level in book.asks if level.price <= limit), Decimal(0))
        return book, volume, fee

    async def buy(self, market_id: str, token: str, limit: Decimal, size: Decimal, max_fee: Decimal):
        if not self.allow_orders or not await self.trading_available():
            raise PermissionError("Order submission disabled")
        book, volume, fee = await self.quote(market_id, token, limit)
        if not 0 < limit < 1 or size <= 0 or size < book.min_order_size or size > volume or fee > max_fee:
            raise ValueError("Price, liquidity or fee outside limits")
        if size * limit * (1 + fee * (1 - limit)) > await self.balance():
            raise ValueError("Insufficient balance")
        # Never retry a submission on a timeout. Reconcile by order id first.
        return await self.client.place_limit_order(asset_id=token, price=limit, size=size, side="BUY")

    async def status(self, order_id: str):
        order = await self.client.get_order(order_id=order_id)
        state = order.status
        if 0 < order.size_matched < order.original_size:
            state = State.PARTIALLY_FILLED
        return state, order.size_matched, order.original_size - order.size_matched

    async def cancel(self, order_id: str):
        if not self.allow_orders:
            raise PermissionError("Order management disabled")
        return await self.client.cancel_order(order_id=order_id)


class MockPolymarket:
    def __init__(self, journal):
        self.journal = journal
        self.connected = True
        self.orders = {}

    async def balance(self):
        return (await self.journal("funds"))["poly"]

    async def quote(self, signal: Signal):
        if not self.connected:
            raise ConnectionError("Mock API disconnected")
        return {"asks": [(signal.ask, signal.volume)], "fee": signal.fee, "exponent": signal.exponent}

    async def status(self, order_id):
        leg = self.orders[order_id]
        return leg.state, leg.filled, SHARES - leg.filled

    async def cancel(self, order_id):
        leg = self.orders[order_id]
        if leg.state not in ("PENDING", State.PARTIALLY_FILLED):
            return False
        leg.state = "CANCELLED"
        leg.confirmed_ms = now_ms()
        return True

    async def submit(self, op: Operation):
        if op.id in self.orders:
            raise RuntimeError("Duplicate order")
        leg = op.poly
        self.orders[op.id] = leg
        leg.state = "PENDING"
        leg.sent_ms = now_ms()
        await asyncio.sleep(0.015)
        if op.signal.scenario == "disconnect" or not self.connected:
            self.connected = False
            raise ConnectionError("Mock API disconnected")
        if leg.state == "CANCELLED":
            leg.state, leg.reason = "REJECTED", "Заявка отменена"
            return
        leg.price = op.signal.ask
        leg.filled = SHARES / 2 if op.signal.scenario == "partial" else SHARES
        leg.state = "FILLED" if leg.filled == SHARES else State.PARTIALLY_FILLED
        leg.confirmed_ms = now_ms()

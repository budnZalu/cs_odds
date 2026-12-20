import asyncio
import logging
import time
from math import ceil

from core.models import now_ms
from execution.risk_manager import PAYOUT, SHARES, validate
from execution.state_machine import State

log = logging.getLogger("scanner.execution")


async def coordinate(engine, op):
    start = time.perf_counter()
    if not await engine.journal("insert", op):
        return
    page = None
    reserved = False
    refunds = [0, 0]
    try:
        op.advance(State.VALIDATING)
        funds = await engine.journal("funds")
        if reason := engine.blocked(op.signal):
            op.reason = reason
            op.advance(State.REJECTED)
            return
        quote = await engine.poly.quote(op.signal)
        if (op.signal.ask, op.signal.volume) not in quote["asks"] or quote["fee"] != op.signal.fee:
            op.reason = "Стакан или комиссия изменились"
            op.advance(State.REJECTED)
            return
        op.reason = validate(op, funds, engine.runtime.settings.min_ask_size)
        if op.reason:
            op.advance(State.REJECTED)
            return
        book = engine.books[op.signal.bookmaker]
        page = await book.prepare(op, funds["book"])
        op.advance(State.READY)
        if not op.signal.demo:
            event, market, _, _ = op.signal.key.split("/")
            key = int(event), int(market)
            rows = await engine.runtime.store("_board_rows", now_ms(), *key)
            if engine.running:
                engine.observe({key: rows})
        op.reason = engine.blocked(op.signal)
        if op.reason:
            op.advance(State.REJECTED)
            return
        op.advance(State.PENDING)
        await engine.journal("save", op, -op.poly_cost, -op.book_cost)
        reserved = True
        engine.notify()
        if reason := engine.blocked(op.signal):
            op.reason = reason
            op.advance(State.REJECTED)
            refunds = [op.poly_cost, op.book_cost]
            return

        async def submit(leg, execute):
            if reason := engine.blocked(op.signal):
                leg.state, leg.reason = "REJECTED", reason
                return
            try:
                await asyncio.wait_for(execute(), 6)
            except Exception as exc:  # noqa: BLE001 - never resubmit a leg without confirmation.
                leg.state = "UNKNOWN"
                leg.reason = f"Нет подтверждения · {type(exc).__name__}"
                engine.trip(leg.reason)
            await engine.journal("save", op.model_copy(deep=True))
            engine.notify()

        results = await asyncio.gather(
            submit(op.poly, lambda: engine.poly.submit(op)),
            submit(op.book, lambda: book.submit(op, page)),
            return_exceptions=True,
        )
        for result in results:
            if isinstance(result, Exception):
                raise result
        op.reason = " · ".join(leg.reason for leg in (op.poly, op.book) if leg.reason)
        if op.poly.state == "REJECTED":
            refunds[0] = op.poly_cost
        if op.book.state == "REJECTED":
            refunds[1] = op.book_cost
        if "UNKNOWN" in (op.poly.state, op.book.state):
            op.advance(State.UNKNOWN)
        elif op.poly.state == State.PARTIALLY_FILLED:
            op.advance(State.PARTIALLY_FILLED)
            refunds[0] = op.poly_cost - ceil(op.poly_cost * op.poly.filled / SHARES)
            op.reason = "Частичное исполнение Polymarket" + (" · " + op.reason if op.reason else "")
        elif op.poly.state == op.book.state == "FILLED":
            op.advance(State.COMPLETED)
            # Settle the two-outcome simulation at the lower guaranteed nominal payout.
            payout = min(PAYOUT, int(op.book_cost * op.book.price))
            op.pnl = payout - op.book_cost - op.poly_cost
            refunds = [op.poly_cost + op.pnl, op.book_cost]
        elif op.poly.filled or op.book.filled:
            op.advance(State.UNHEDGED)
        else:
            op.advance(State.REJECTED)
        if op.state != State.COMPLETED:
            if op.state != State.REJECTED:
                engine.trip(op.reason)
            await engine.browser.screenshot(page, op.id)
    except Exception as exc:
        op.state = State.UNKNOWN if reserved else State.FAILED
        op.reason = f"Ошибка исполнения · {type(exc).__name__}"
        engine.trip(op.reason)
        log.exception("Operation %s", op.id)
        if page:
            await engine.browser.screenshot(page, op.id)
    finally:
        op.latency_ms = round((time.perf_counter() - start) * 1000, 2)
        for leg in (op.poly, op.book):
            if leg.state == "WAITING":
                leg.state = "NOT_SENT"
        if op.reason:
            log.warning("%s %s %s", op.id, op.state, op.reason)
        await engine.journal("save", op, *refunds)

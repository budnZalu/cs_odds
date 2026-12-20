import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

from config.settings import Settings
from core.models import now_ms
from core.runtime import Runtime
from execution.logger import latency_stats
from execution.simulator import example
from execution.state_machine import Operation, State
from tests.conftest import update


def test_backend_spread_swapped_and_stale(repo):
    at = now_ms()
    repo.ingest(
        [
            update(at=at, prices=(0.103, 0.999)),
            update("pari", at, prices=(1 / 0.895, 4), home="Spirit", away="NAVI"),
        ]
    )
    row = repo.board()["rows"][0]
    assert row["spreads"][0]["percent"] == pytest.approx(0.2)
    assert row["spreads"][0]["opponent"] == "Team Spirit"
    assert repo._board_rows(at + 100_000)[0]["spreads"][0]["stale"]
    repo.ingest([update("pari", at + 1, status="live", home="Spirit", away="NAVI")])
    assert not repo.board()["rows"][0]["spreads"]


def test_recover_unknown_and_no_replay(settings):
    async def case():
        runtime = Runtime(settings)
        await runtime.start()
        signal = example("pari", "success")
        op = Operation(signal=signal, state=State.PENDING)
        assert await runtime.engine.journal("insert", op)
        await runtime.stop()
        runtime = Runtime(settings)
        await runtime.start()
        try:
            snap = await runtime.engine.snapshot()
            assert snap["history"][0]["state"] == "UNKNOWN" and not snap["running"]
            assert not await runtime.engine.journal("insert", Operation(signal=signal))
        finally:
            await runtime.stop()

    asyncio.run(case())


async def exercise(settings, samples):
    runtime = Runtime(settings)
    await runtime.start()
    engine = runtime.engine
    engine.browser.diagnostics = settings.db_path.parent

    async def execute(scenario, book="pari"):
        await engine.start()
        signal = example(book, scenario)
        assert engine.offer(signal)
        assert not engine.offer(signal)
        await asyncio.wait_for(engine.queue.join(), 15)
        result = (await engine.snapshot())["history"][0]
        assert result["signal"]["key"] == signal.key
        return result

    try:
        assert (await engine.snapshot())["funds"]["book"] == 5000000
        times = []
        for i in range(samples):
            op = await execute("success", ("pari", "marathon", "melbet")[i % 3])
            assert op["state"] == "COMPLETED" and op["pnl"] == 8800, op
            assert op["book"]["confirmed_ms"] >= op["book"]["sent_ms"]
            assert op["poly"]["filled"] == 10
            times.append(op["latency_ms"])
        print("Chromium, ms", samples, latency_stats(times))
        assert (await engine.snapshot())["funds"]["poly"] == 5000000 + 8800 * samples
        await runtime.write([update(), update("pari")])
        await engine.queue.join()
        from_feed = (await engine.snapshot())["history"][0]
        assert not from_feed["signal"]["demo"] and from_feed["state"] == "COMPLETED"
        await runtime.write([update(), update("pari")])
        await engine.queue.join()
        assert (await engine.snapshot())["stats"]["total"] == samples + 1
        for scenario in ("change", "reject", "suspend"):
            op = await execute(scenario)
            assert op["state"] == "UNHEDGED" and op["book"]["state"] == "REJECTED"
            assert not engine.running
        assert (await execute("liquidity"))["state"] == "REJECTED"
        partial = await execute("partial")
        assert partial["state"] == "PARTIALLY_FILLED"
        assert await engine.poly.status(partial["id"]) == ("PARTIALLY_FILLED", 5, 5)
        assert not await engine.poly.cancel(from_feed["id"])
        assert (await execute("disconnect"))["state"] == "UNKNOWN"
        assert not engine.running
        await engine.start()
        await engine.browser.browser.close()
        assert not engine.running
        assert (await execute("success"))["state"] == "COMPLETED"
        assert engine.offer(example("pari", "success"))
        await engine.stop(True)
        assert not engine.running and not engine.browser.connected
        assert (await engine.snapshot())["stats"]["total"] == samples + 8
        assert not engine.offer(example("pari", "success"))
        assert list(settings.db_path.parent.glob("coupon-*.png"))
    finally:
        await runtime.stop()


def test_browser_simulation(settings):
    asyncio.run(exercise(settings.model_copy(update={"playwright_headless": True}), 3))


def test_risk_limits_and_fees():
    from execution.risk_manager import validate

    funds = {"poly": 5000000, "book": 5000000}
    signal = example("pari", "success")
    for changes in (
        {"rules_match": False},
        {"expires_ms": 1},
        {"fee": None},
        {"exponent": 2},
        {"volume": 0},
        {"fee": 0.9},
        {"token": ""},
    ):
        op = Operation(signal=signal.model_copy(update=changes))
        assert validate(op, funds, 1)
    assert validate(Operation(signal=signal), {"book": 1, "poly": 1}, 1)


def test_sdk_adapter_with_fake_transport():
    from decimal import Decimal
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    import httpx
    from polymarket import AsyncSecureClient

    from execution.polymarket_executor import PolymarketExecutor

    async def case():
        client = AsyncMock(spec=AsyncSecureClient)
        client.get_closed_only_mode.return_value = False
        client.get_balance_allowance.return_value = SimpleNamespace(balance=100000000)
        client.get_market.return_value = SimpleNamespace(
            condition_id="abc",
            state=SimpleNamespace(accepting_orders=True, closed=False, active=True),
            trading=SimpleNamespace(
                fees_enabled=True, fee_schedule=SimpleNamespace(rate=Decimal(".05"), exponent=1)
            ),
        )
        client.get_order_book.return_value = SimpleNamespace(
            condition_id="abc",
            asset_id="1",
            min_order_size=1,
            asks=[
                SimpleNamespace(price=Decimal(".4"), size=10),
                SimpleNamespace(price=Decimal(".5"), size=20),
            ],
        )
        client.get_order.return_value = SimpleNamespace(status="LIVE", size_matched=4, original_size=10)
        transport = httpx.MockTransport(lambda req: httpx.Response(200, json={"blocked": False}))
        async with httpx.AsyncClient(transport=transport) as http:
            executor = PolymarketExecutor(client, http)
            args = ("market", "1", Decimal(".4"), Decimal(10), Decimal(".05"))
            with pytest.raises(PermissionError):
                await executor.buy(*args)
            client.place_limit_order.assert_not_called()
            executor = PolymarketExecutor(client, http, allow_orders=True)
            await executor.buy(*args)
            client.place_limit_order.assert_awaited_once()
            assert await executor.status("oid") == ("PARTIALLY_FILLED", 4, 6)
            await executor.cancel("oid")
            client.cancel_order.assert_awaited_once_with(order_id="oid")
            client.get_closed_only_mode.return_value = True
            with pytest.raises(PermissionError):
                await executor.buy(*args)

    asyncio.run(case())


def test_dashboard_controls_and_websocket(settings):
    import socket

    import uvicorn
    from playwright.async_api import async_playwright, expect

    from api.app import create_app

    async def case():
        app = create_app(settings.model_copy(update={"playwright_headless": True}))
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            server = uvicorn.Server(uvicorn.Config(app, log_level="error", ws="websockets-sansio"))
            task = asyncio.create_task(server.serve(sockets=[sock]))
            try:
                async with asyncio.timeout(10):
                    while not server.started:
                        if task.done():
                            await task
                        await asyncio.sleep(0.01)
                async with async_playwright() as pw:
                    browser = await pw.chromium.launch()
                    page = await browser.new_page()
                    page.set_default_timeout(6000)
                    errors = []
                    page.on("pageerror", lambda exc: errors.append(str(exc)))
                    await page.goto(f"http://127.0.0.1:{sock.getsockname()[1]}/")
                    await page.get_by_role("link", name="Автоматизация").click()
                    await page.locator("#auto-start").click()
                    await expect(page.locator("#auto-state")).to_have_text("Симуляция запущена")
                    await page.locator("#auto-demo").click()
                    await expect(page.locator("#auto-rows")).to_contain_text("COMPLETED")
                    await expect(page.locator("#auto-pnl")).to_contain_text("88")
                    await page.locator("#auto-emergency").click()
                    await expect(page.locator("#auto-browser")).to_have_text("Отключён")
                    await expect(page.locator("#auto-state")).to_have_text("Экстренная остановка")
                    await page.reload()
                    await expect(page.locator("#auto-rows")).to_contain_text("COMPLETED")
                    assert not errors
                    await browser.close()
            finally:
                server.should_exit = True
                await task

    asyncio.run(case())


if __name__ == "__main__":
    with TemporaryDirectory() as folder:
        asyncio.run(exercise(Settings(collect=False, db_path=Path(folder) / "benchmark.sqlite"), 100))

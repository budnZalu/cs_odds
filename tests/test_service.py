import asyncio
import csv
from io import StringIO
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from api.app import create_app
from collectors.polymarket import Polymarket
from config.settings import Settings
from core.models import now_ms
from notifications.telegram import Telegram
from tests.conftest import update


def test_http_paths_export_review_and_book(settings):
    async def case():
        app = create_app(settings)
        async with app.router.lifespan_context(app):
            runtime = app.state.runtime
            at = now_ms()
            pm = update(at=at)
            first = pm.quotes[0].model_copy(update={"asks": ((0.4, 10),), "bids": ((0.39, 3),)})
            await runtime.write(
                [
                    pm.model_copy(update={"quotes": (first, pm.quotes[1])}),
                    update("pinnacle", at, start_ms=pm.event.start_ms + 3_600_000),
                ]
            )
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://local"
            ) as c:
                for path in ("/", "/static/app.js", "/static/style.css", "/api/archive", "/openapi.json"):
                    assert (await c.get(path)).status_code == 200
                board = (await c.get("/api/board")).json()
                assert {source["name"] for source in board["sources"]} == {
                    "polymarket", "pinnacle", "fonbet", "betboom", "winline", "pari", "melbet", "marathon",
                }
                assert board["review_count"] == 1
                rid = board["reviews"][0]["id"]
                assert (await c.post(f"/api/reviews/{rid}", json={"approve": True})).status_code == 200
                assert (await c.post(f"/api/reviews/{rid}", json={"approve": True})).status_code == 404
                current = (await c.get("/api/board")).json()["rows"]
                assert len(current) == 2 and current[0]["comparisons"]
                event = current[0]["event_id"]
                assert len((await c.get(f"/api/events/{event}")).json()["history"]) == 4
                assert (await c.get("/api/events/999")).status_code == 404
                assert (await c.get("/api/orderbook/0")).json()["asks"] == [[0.4, 10.0]]
                result = (await c.get("/api/export", params={"format": "json", "event_id": event})).json()
                assert len(result) == 4 and result[0]["home"] == "NAVI"
                exported = (await c.get("/api/export?format=csv")).text.lstrip("\ufeff")
                assert len(list(csv.DictReader(StringIO(exported)))) == 4
                assert (await c.get("/api/export?format=x")).status_code == 422
                assert (await c.get("/api/archive?q=unknown")).json()["total"] == 0

    asyncio.run(case())


def test_telegram_dedup_without_external_delivery(repo, settings):
    async def case():
        async def store(method, *args):
            return getattr(repo, method)(*args)

        notifier = Telegram(
            settings.model_copy(
                update={
                    "telegram_chat": "test",
                    "telegram_token": Settings(telegram_token="example").telegram_token,
                }
            ),
            store,
        )
        messages = []

        def handler(request):
            messages.append(request.content)
            return httpx.Response(200, json={"ok": True})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            task = asyncio.create_task(notifier.run(client))
            try:
                for attempt in range(2):
                    notifier.offer("gap", "fixture", "Синтетическая проверка")
                    notifier.offer("gap", "fixture", "Дубль")
                    await asyncio.wait_for(notifier.queue.join(), 1)
                assert len(messages) == 1
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    asyncio.run(case())


def test_websocket_reconnect_requires_fresh_snapshot(fixture_json, settings, monkeypatch):
    async def case():
        import json

        from collectors import polymarket as module

        p = Polymarket()
        p.catalog = module.instruments(fixture_json("gamma")[0])
        token = next(iter(p.catalog))
        at = now_ms()

        def snap(price):
            return {
                "event_type": "book",
                "asset_id": token,
                "bids": [],
                "asks": [{"price": price, "size": 5}],
                "timestamp": at,
            }

        delta = {
            "event_type": "price_change",
            "timestamp": at,
            "price_changes": [{"asset_id": token, "side": "SELL", "price": ".1", "size": 5}],
        }
        sessions = [[snap(".48")], [delta, snap(".52")]]
        connected = 0

        async def fake_sleep(_):
            return None

        class Socket:
            async def __aenter__(self):
                nonlocal connected
                self.messages = iter(sessions[connected])
                connected += 1
                return self

            async def __aexit__(self, *args):
                pass

            async def send(self, message):
                assert token in message

            async def recv(self):
                frame = next(self.messages, None)
                if frame is None:
                    if connected == 1:
                        raise ConnectionError()
                    raise asyncio.CancelledError
                return json.dumps(frame)

        monkeypatch.setattr(module, "connect", lambda *a, **k: Socket())
        monkeypatch.setattr(module.asyncio, "sleep", fake_sleep)
        sink = SimpleNamespace(settings=settings, write=AsyncMock(), status=AsyncMock())
        with pytest.raises(asyncio.CancelledError):
            await p.stream(sink, [token], 0)
        observed = [arg.args[0][0].quotes[0].ask for arg in sink.write.await_args_list]
        assert observed == [0.48, 0.52] and connected == 2

    asyncio.run(case())

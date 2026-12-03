import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from collectors.base import error_text, retry_delay
from collectors.polymarket import Book, Polymarket, instruments
from core.models import now_ms


def test_gamma_versions_outcome_alignment_and_scope(fixture_json):
    first, second = fixture_json("gamma")
    for event in (first, second):
        parsed = instruments(event)
        assert len(parsed) == 4 and {i.market.number for i in parsed.values()} == {0, 1}
        assert all(
            i.market.condition_id and i.market.terms and i.market.fee_rate == 0.05 for i in parsed.values()
        )
        assert len(instruments(event | {"ended": True})) == 0
        assert not instruments(event | {"sport": {"sport": "lol"}})
    m = first["markets"][0].copy()
    import json

    ids, outcomes = json.loads(m["clobTokenIds"]), json.loads(m["outcomes"])
    m.update(clobTokenIds=json.dumps(ids[::-1]), outcomes=json.dumps(outcomes[::-1]))
    assert instruments(first | {"markets": [m]})[ids[0]].side == 0
    second["markets"][0].pop("clobTokenIds")
    assert len(instruments(second)) == 4


def test_real_books_and_last_trade_are_independent(fixture_json, settings):
    async def case():
        poly = Polymarket()
        poly.catalog = instruments(fixture_json("gamma")[0])
        trades = fixture_json("last_trades")
        ids = {x["token_id"] for x in trades}
        poly.catalog = {k: v for k, v in poly.catalog.items() if k in ids}

        def handler(request):
            return httpx.Response(200, json=fixture_json("books") if request.url.path == "/books" else trades)

        sink = SimpleNamespace(settings=settings, write=AsyncMock())
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            await poly.snapshot(client, sink)
        received = {u.market.token_ids[q.side]: q for u in sink.write.await_args.args[0] for q in u.quotes}
        assert len(received) == 2
        for trade in trades:
            q = received[trade["token_id"]]
            assert q.last == float(trade["price"]) and q.decimal == 1 / q.ask
            assert q.bid == max(v[0] for v in q.bids) and q.ask == min(v[0] for v in q.asks)
            assert q.source_ms and q.book_received_ms

    asyncio.run(case())


def test_book_deltas_remove_levels_and_reject_reorder():
    b = Book()
    at = now_ms()
    change = {"side": "SELL", "price": ".5", "size": "0"}
    assert not b.delta(change, at, at)
    b.snapshot(
        {"timestamp": at, "bids": [], "asks": [{"price": ".5", "size": 8}, {"price": ".6", "size": 1}]}, at
    )
    assert b.delta(change, at + 1, at + 1)
    assert b.quote(0, at + 1, 10).ask == 0.6
    assert not b.delta(change | {"price": ".6"}, at, at + 2)
    assert b.delta(change | {"price": ".6"}, at + 2, at + 2)
    assert b.quote(0, at + 2, 10).decimal is None


def test_websocket_preserves_quote_age_and_resolves(fixture_json):
    p = Polymarket()
    p.catalog = instruments(fixture_json("gamma")[0])
    token = next(iter(p.catalog))
    at = now_ms()
    snap = {
        "event_type": "book",
        "asset_id": token,
        "bids": [],
        "asks": [{"price": ".51", "size": "20"}],
        "timestamp": at,
    }
    p.apply_frame(snap, at, 5)
    tick = p.apply_frame(
        {"event_type": "last_trade_price", "asset_id": token, "price": ".49", "timestamp": at + 10},
        at + 10,
        5,
    )[0]
    assert tick.quotes[0].book_received_ms == at and tick.quotes[0].last == 0.49
    stop = p.apply_frame(
        {"event_type": "market_resolved", "assets_ids": [token], "timestamp": at + 11}, at + 11, 5
    )
    assert not stop[0].quotes[0].active
    assert not p.apply_frame(snap, at + 12, 5)


def test_pagination_discovery(fixture_json):
    async def case():
        first, second = fixture_json("gamma")
        paths = []

        def handler(r):
            paths.append(r.url.path)
            if r.url.path == "/sports":
                return httpx.Response(200, json=[{"sport": "cs2", "primaryTagId": 100780}])
            assert r.url.params["tag_id"] == "100780"
            page = (
                {"events": [second]}
                if "after_cursor" in r.url.params
                else {"events": [first], "next_cursor": "page2"}
            )
            return httpx.Response(200, json=page)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            assert len(await Polymarket().discover(client)) == 8
        assert paths.count("/events/keyset") == 2

    asyncio.run(case())


def test_secret_redaction_and_retry_after():
    response = httpx.Response(
        429,
        request=httpx.Request("GET", "https://example.test/?apiKey=test-secret"),
        headers={"Retry-After": "9"},
    )
    with pytest.raises(httpx.HTTPStatusError) as err:
        response.raise_for_status()
    assert error_text(err.value) == "HTTP 429" and retry_delay(err.value, 2) == 9

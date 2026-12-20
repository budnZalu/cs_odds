import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from collectors.base import error_text, retry_delay
from collectors.polymarket import Book, Polymarket, instruments
from core.models import now_ms
from tests.conftest import update


@pytest.fixture
def tennis_event():
    return {
        "id": "tennis-1",
        "sport": {"sport": "utr"},
        "tags": [{"slug": "tennis"}],
        "title": "UTR: Noble Renfrow vs. Kanan Gasimov",
        "startTime": now_ms() + 3_600_000,
        "teams": [
            {"name": "Kanan Gasimov", "ordering": "away"},
            {"name": "Noble Renfrow", "ordering": "home"},
        ],
        "markets": [
            {
                "id": "tennis-market",
                "conditionId": "tennis-condition",
                "active": True,
                "acceptingOrders": True,
                "enableOrderBook": True,
                "sportsMarketType": "moneyline",
                "groupItemTitle": None,
                "outcomes": '["Kanan Gasimov", "Noble Renfrow"]',
                "version": "v2",
                "positionIds": ["111", "222"],
            }
        ],
    }


def test_tennis_market_scope(tennis_event):
    for league in ("utr", "atp", "itf", "wta", "wta-doubles", "atp-doubles", None):
        parsed = instruments(tennis_event | {"sport": {"sport": league}})
        assert parsed["222"].event.sport == "tennis" and parsed["222"].market.number == 0
        assert parsed["222"].side == 0 and parsed["111"].side == 1
    market = tennis_event["markets"][0]
    for change in (
        {"sportsMarketType": "tennis_first_set_winner"},
        {"sportsMarketType": "child_moneyline", "groupItemTitle": "Map 1 Winner"},
        {"groupItemTitle": "Set 1 Winner"},
        {"outcomes": ["Yes", "No"]},
        {"acceptingOrders": False},
    ):
        assert not instruments(tennis_event | {"markets": [market | change]})


@pytest.mark.parametrize("poly_first", [False, True])
def test_tennis_ask_and_opposite_book_on_board(repo, tennis_event, poly_first):
    poly = Polymarket()
    poly.catalog = instruments(tennis_event)
    at = now_ms()
    updates = []
    for token, asks in (("111", []), ("222", [{"price": ".46", "size": "30"}])):
        frame = {"event_type": "book", "asset_id": token, "timestamp": at, "bids": [], "asks": asks}
        updates.extend(poly.apply_frame(frame, at, 5))
    book = update(
        "pari",
        at,
        sport="tennis",
        home="Kanan Gasimov",
        away="Noble Renfrow",
        tournament="UTR PTT Nashville Men 03",
        start_ms=tennis_event["startTime"],
    )
    repo.ingest(updates + [book] if poly_first else [book] + updates)
    rows = {r["outcome"]: r for r in repo.board()["rows"]}
    row = rows["Noble Renfrow"]
    assert row["tournament"] == book.event.tournament
    assert row["quotes"]["polymarket"]["ask"] == 0.46
    assert row["spreads"][0]["opponent"] == "Kanan Gasimov"
    assert row["spreads"][0]["percent"] == pytest.approx(100 * (1 - 0.46 - 1 / 1.9))
    assert rows["Kanan Gasimov"]["quotes"]["polymarket"]["ask"] is None
    assert not rows["Kanan Gasimov"]["spreads"]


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


def test_pagination_discovery(fixture_json, tennis_event):
    async def case():
        first, second = fixture_json("gamma")
        paths = []

        def handler(r):
            paths.append(r.url.path)
            if r.url.path == "/sports":
                return httpx.Response(200, json=[{"sport": "cs2", "primaryTagId": 100780}])
            if r.url.path == "/tags/slug/tennis":
                return httpx.Response(200, json={"id": "864"})
            if r.url.params["tag_id"] == "864":
                assert "after_cursor" not in r.url.params
                return httpx.Response(200, json={"events": [tennis_event]})
            assert r.url.params["tag_id"] == "100780"
            page = (
                {"events": [second]}
                if "after_cursor" in r.url.params
                else {"events": [first], "next_cursor": "page2"}
            )
            return httpx.Response(200, json=page)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            catalog = await Polymarket().discover(client)
            assert len(catalog) == 10 and catalog["111"].event.sport == "tennis"
        assert paths.count("/events/keyset") == 3

    asyncio.run(case())


def test_tennis_discovery_failure_keeps_previous_books(fixture_json, tennis_event):
    async def case():
        poly = Polymarket()
        poly.tags = {"tennis": 864, "cs2": 100780}
        poly.catalog = instruments(tennis_event)

        def handler(request):
            if request.url.params["tag_id"] == "864":
                return httpx.Response(503)
            return httpx.Response(200, json={"events": [fixture_json("gamma")[0]]})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            catalog = await poly.discover(client)
            assert len(catalog) == 6 and catalog["111"] == poly.catalog["111"]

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

import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from pydantic import SecretStr, ValidationError

from collectors.api_sport import ApiSport, RestPause, metadata
from collectors.betboom import BetBoom
from collectors.pari import Pari
from core.models import now_ms
from database.models import connect
from database.quota import DAY_MS, reserve
from tests.conftest import FIXTURES, update


@pytest.fixture
def match():
    return json.loads((FIXTURES / "api_sport_pari.json").read_text())


def make_sink(repo):
    async def store(method, *args):
        return getattr(repo, method)(*args)

    return SimpleNamespace(
        settings=repo.settings.model_copy(update={"api_sport_key": SecretStr("example")}),
        store=store,
        write=AsyncMock(),
        status=AsyncMock(),
    )


def test_two_way_winner(match):
    m = metadata(match)
    board = match["oddsBk"]["pari"]
    at = now_ms()
    u = Pari().parse(m, board, at, False)
    assert (u.event.home, u.event.away) == ("ex-ASTRAL", "Spectre Esports")
    assert u.event.best_of is None and u.market.number == 0
    assert [(q.side, q.decimal) for q in u.quotes] == [(0, 1.55), (1, 2.3)]
    assert u.quotes[0].received_ms == at and u.quotes[0].source_ms < u.quotes[0].provider_ms
    assert BetBoom().parse(m, None, at, False) is None
    assert Pari().parse(m | {"category": {"id": 1}}, board, at, True) is None

    result = board["markets"]["result"]
    result["stakes"]["w1"]["suspended"] = True
    assert [q.active for q in Pari().parse(m, board, at, True).quotes] == [False, True]
    result["stakeKeys"].append("x")
    assert Pari().parse(m, board, at, False) is None
    assert not any(q.active for q in Pari().parse(m, board, at, True).quotes)
    result["stakeKeys"].remove("x")
    board["isBettingActive"] = False
    assert not any(q.active for q in Pari().parse(m, board, at, True).quotes)
    board["isBettingActive"] = True
    del result["stakes"]["w1"]
    assert [q.decimal for q in BetBoom().parse(m, board, at, True).quotes] == [None, 2.3]
    assert not any(q.active for q in BetBoom().parse(m, {}, at, True).quotes)


def test_one_shared_request_per_page_and_stage(repo, match):
    async def case():
        seen = []
        both = deepcopy(match)
        both["oddsBk"]["betboom"] = both["oddsBk"]["pari"] | {"slug": "betboom"}

        def handler(req):
            params = req.url.params
            assert req.url.host == "api.api-sport.ru" and req.headers["authorization"] == "example"
            assert "example" not in str(req.url)
            assert params["bookmaker_ids"] == "betboom,pari" and params["category_ids"] == "1572"
            stage, p = params["status"], int(params["page"])
            seen.append((stage, p))
            rows = [both] if p == 1 and stage == "notstarted" else []
            return httpx.Response(
                200, json={"matches": rows, "totalPages": 2 if stage == "notstarted" else 1}
            )

        sink = make_sink(repo)
        scanner = ApiSport([BetBoom(), Pari()])
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            await scanner.poll(client, sink)
        assert seen == [("notstarted", 1), ("notstarted", 2), ("inprogress", 1)]
        assert scanner.desired == {both["id"]}
        assert {u.event.source for u in sink.write.await_args.args[0]} == {"betboom", "pari"}
        assert {s["rest_quota"]["used"] for s in repo.sources() if "rest_quota" in s} == {3}

    asyncio.run(case())


def test_absent_key_quota_and_retry_after(repo):
    async def case():
        scanner = ApiSport([BetBoom(), Pari()])
        sink = make_sink(repo)
        sink.settings = repo.settings
        client = AsyncMock()
        await scanner.run(client, sink)
        assert [c.args[1] for c in sink.status.await_args_list] == ["disabled", "disabled"]
        client.get.assert_not_awaited()
        sink = make_sink(repo)
        called = []

        def handler(request):
            called.append(request)
            return httpx.Response(429, headers={"Retry-After": "120"})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            with pytest.raises(RestPause) as err:
                await scanner.page(client, sink, "notstarted", 1)
            assert err.value.seconds == 120
            with pytest.raises(RestPause):
                await scanner.page(client, sink, "inprogress", 1)
        assert 0 < repo.reserve_api_sport() <= 120000 and len(called) == 1
        assert repo.one("SELECT count(*) FROM api_sport_requests")[0] == 1

    asyncio.run(case())


def test_rolling_limit_across_workers_and_restarts(settings):
    one, two = connect(settings.db_path), connect(settings.db_path)
    at = now_ms()
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = [
                pool.submit(lambda db: [reserve(db, 100, at) for _ in range(60)], db) for db in (one, two)
            ]
            waits = [w for result in outcomes for w in result.result()]
        assert waits.count(0) == 100 and waits.count(DAY_MS) == 20
    finally:
        one.close()
        two.close()
    with pytest.raises(ValidationError):
        type(settings)(api_sport_daily_limit=101)
    db = connect(settings.db_path)
    try:
        assert reserve(db, 100, at + DAY_MS - 1) == 1
        assert reserve(db, 100, at + DAY_MS) == 0
        assert reserve(db, 0, at + DAY_MS) == DAY_MS
    finally:
        db.close()


def test_websocket_book_replacement_order_stage_and_delete(repo, match):
    async def case():
        sink = make_sink(repo)
        scanner = ApiSport([BetBoom(), Pari()])
        identity = match["id"]
        scanner.desired.add(identity)
        context = {"sportSlug": "esports", "matchId": identity, "timestamp": now_ms()}
        seeded, marks = {}, {}

        async def frame(kind, **kwargs):
            await scanner.frame(sink, context | {"type": kind} | kwargs, seeded, marks)

        changes = {"updated": {"oddsBk": {"betboom": match["oddsBk"]["pari"] | {"slug": "betboom"}}}}
        await frame("match_delta", changes=changes)
        sink.write.assert_not_awaited()
        await frame("match_snapshot", data=match)
        assert list(scanner.counts.values()) == [2]
        await frame("match_delta", changes=changes)
        assert [u.event.source for u in sink.write.await_args.args[0]] == ["betboom"]
        assert scanner.counts == {(identity, "betboom"): 2, (identity, "pari"): 2}
        count = sink.write.await_count
        await frame("match_delta", changes={"updated": {"homeScore": 1}})
        await frame(
            "match_delta", timestamp=context["timestamp"] - 1, changes={"updated": {"oddsBk": {"pari": {}}}}
        )
        assert count == sink.write.await_count
        await frame("match_delta", changes={"updated": {"status": "inprogress"}})
        assert set(scanner.counts.values()) == {0}
        await frame("match_deleted")
        assert identity not in scanner.desired and not seeded

    asyncio.run(case())


def test_old_feed_is_archived_without_hiding_active_book(repo):
    p = update()
    old = update("pinnacle", start_ms=p.event.start_ms)
    new = update("pari", start_ms=p.event.start_ms)
    repo.ingest([p, old, new])
    repo.retire_book_events(["pinnacle"], [old.event.external_id], False)
    rows = repo.board()["rows"]
    assert rows and all("pari" in r["quotes"] and "pinnacle" not in r["quotes"] for r in rows)
    assert len(repo.listed_books(["pari"])) == 1 and not repo.listed_books(["pinnacle"])
    assert repo.one("SELECT count(*) FROM quote_view WHERE source='pinnacle'")[0] == 2

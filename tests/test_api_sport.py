import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from pydantic import SecretStr, ValidationError

from api.app import create_app
from collectors.api_sport import ApiSport, RestPause, metadata
from collectors.betboom import BetBoom
from collectors.pari import Pari
from collectors.polymarket import Polymarket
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


def test_manual_start_restores_subscriptions_without_rest(repo):
    async def case():
        repo.ingest([update("pari", external_id="api-sport/tennis/123", sport="tennis")])
        scanner = ApiSport([Pari()], "tennis")
        scanner.stream = AsyncMock()
        client = AsyncMock()
        sink = make_sink(repo)
        await scanner.run(client, sink)
        client.get.assert_not_awaited()
        scanner.stream.assert_awaited_once_with(sink)
        assert scanner.desired == {123} and scanner.stages == {123: "prematch"}
        assert repo.api_sport_quota()["used"] == 0

    asyncio.run(case())


def test_quiet_socket_reports_initial_prices(repo, match, monkeypatch):
    async def case():
        scanner = ApiSport([Pari()])
        scanner.desired.add(match["id"])
        sink = make_sink(repo)
        messages = iter([
            {"type": "connected"}, {"type": "subscribed"},
            {"type": "match_snapshot", "sportSlug": "esports", "matchId": match["id"], "data": match},
        ])

        class Socket:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                pass

            async def send(self, message):
                pass

            async def recv(self):
                if message := next(messages, None):
                    return json.dumps(message)
                scanner.last_report -= 16
                scanner.desired.clear()
                raise TimeoutError

        monkeypatch.setattr("collectors.api_sport.connect", lambda *args, **kwargs: Socket())
        scanner.targets_changed.wait = AsyncMock(side_effect=asyncio.CancelledError)
        with pytest.raises(asyncio.CancelledError):
            await scanner.stream(sink)
        assert sink.status.await_args.args[1] == "online"
        assert sink.status.await_args.args[2].endswith("линии 2")

    asyncio.run(case())


def test_manual_refresh_preserves_failed_and_partial_stages(repo, match):
    async def case():
        sink = make_sink(repo)
        scanner = ApiSport([Pari()])
        scanner.desired = {11, 12}
        scanner.stages = {11: "prematch", 12: "live"}
        seen = []

        def handler(req):
            seen.append((req.url.params["status"], req.url.params["page"]))
            if req.url.params["status"] == "notstarted":
                return httpx.Response(200, json={"matches": [match], "totalPages": 4})
            return httpx.Response(503)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            results = await scanner.refresh_reserved(client, sink)
        assert sorted(seen) == [("inprogress", "1"), ("notstarted", "1")]
        assert results[0]["total_pages"] == 4 and results[1]["error"] == "HTTP 503"
        assert scanner.desired == {11, 12, match["id"]}

    asyncio.run(case())


@pytest.mark.parametrize("fail_live", [False, True])
def test_manual_refresh_http_and_budget(settings, monkeypatch, match, fail_live):
    async def case():
        monkeypatch.setattr(Polymarket, "run", AsyncMock())
        monkeypatch.setattr(ApiSport, "stream", AsyncMock())
        config = settings.model_copy(update={
            "api_sport_key": SecretStr("fake-key"), "collect": True, "api_sport_daily_limit": 7,
        })
        app = create_app(config)
        seen = []
        started, release = asyncio.Event(), asyncio.Event()

        async def handler(request):
            params = request.url.params
            stage = params["status"]
            sport = request.url.path.split("/")[2]
            assert params["page"] == "1"
            assert params.get("category_ids") == ("1572" if sport == "esports" else None)
            seen.append((sport, stage))
            if len(seen) == 1:
                started.set()
                await release.wait()
            if fail_live and (sport, stage) == ("tennis", "inprogress"):
                return httpx.Response(503)
            raw = match | {
                "id": match["id"] + int(stage == "inprogress"),
                "status": stage, "startTimestamp": now_ms() // 1000,
            }
            return httpx.Response(200, json={"matches": [raw], "totalPages": 3})

        async with app.router.lifespan_context(app):
            runtime = app.state.runtime
            await runtime.client.aclose()
            runtime.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://local") as c:
                path = "/api/api-sport/refresh"
                body = {"scope": "all"}
                old = {"sport": "tennis", "status": "live", "page": 1}
                assert (await c.post(path, json=old)).status_code == 422
                assert (await c.post(path, json=body, headers={"Origin": "http://other"})).status_code == 403
                assert (await c.get("/api/board")).json()["api_sport"]["used"] == 0
                assert not seen
                task = asyncio.create_task(c.post(path, json=body))
                await asyncio.wait_for(started.wait(), 2)
                assert (await c.post(path, json=body)).status_code == 409
                release.set()
                response = await task
                assert response.status_code == 200 and response.json()["quota"]["used"] == 4
                assert sorted(seen) == [
                    ("esports", "inprogress"), ("esports", "notstarted"),
                    ("tennis", "inprogress"), ("tennis", "notstarted"),
                ]
                results = response.json()["results"]
                assert len(results) == 4 and sum("error" in r for r in results) == int(fail_live)
                assert sum(r.get("matches", 0) for r in results) == 4 - int(fail_live)
                data = (await c.get("/api/board")).json()
                assert {r["sport"] for r in data["rows"]} == {"cs2", "tennis"}
                assert len(data["rows"]) == 8 - 2 * int(fail_live)
                assert "fake-key" not in str(data) and "fake-key" not in response.text
                assert (await c.post(path, json=body)).status_code == 429
                quota = (await c.get("/api/board")).json()["api_sport"]
                assert quota["used"] == len(seen) == 4 and quota["available_at"] > now_ms()

    asyncio.run(case())


def test_four_reservations_are_atomic(repo):
    at = now_ms()
    assert reserve(repo.db, 4, at, 4) == 0
    assert reserve(repo.db, 4, at + 1, 4) == DAY_MS - 1
    assert reserve(repo.db, 3, at + 2, 4) > 0
    assert repo.one("SELECT count(*) FROM api_sport_requests")[0] == 4
    assert reserve(repo.db, 4, at + DAY_MS, 4) == 0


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

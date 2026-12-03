import pytest

from core.matching import match
from core.models import now_ms
from core.normalization import team
from database.repository import Repository
from tests.conftest import update


@pytest.mark.parametrize(
    "a,b",
    [
        ("Natus Vincere", "NaVi"),
        ("Virtus.pro", "VP"),
        ("Team Vitality", "Vitality"),
        ("Team Spirit", "Spirit"),
    ],
)
def test_aliases(a, b):
    assert team(a) == team(b)


def test_matching_constrains_time_format_and_lineup():
    e = update().event
    assert not match(e, e.model_copy(update={"start_ms": e.start_ms + 7_200_001})).score
    assert not match(e, e.model_copy(update={"best_of": 1})).score
    assert not match(e, e.model_copy(update={"home": "NAVI Junior"})).automatic


def test_swapped_matching_fee_fair_probability_separation_and_episodes(repo):
    at = now_ms()
    poly = update(at=at)
    book = update("pinnacle", at, prices=(2.1, 1.9), home="Spirit", away="Natus Vincere")
    repo.ingest([poly, book])
    rows = repo.board()["rows"]
    assert len(rows) == 2
    row = next(r for r in rows if r["side"] == 0)
    assert row["quotes"]["pinnacle"]["decimal"] == 1.9
    c = row["comparisons"][0]
    assert c["fair_prob"] == pytest.approx(0.525)
    assert c["break_even"] == pytest.approx(0.412) and c["gap_pp"] == pytest.approx(11.3)
    assert row["quotes"]["polymarket"]["decimal"] == 2.5
    assert c["effective_decimal"] == pytest.approx(1 / 0.412)
    assert c["relative"] == pytest.approx((2.5 - 1.9) / 1.9)
    assert repo.one("SELECT count(*) FROM discrepancies WHERE ended_ms IS NULL")[0] == 2
    repo.ingest([update("fonbet", at, number=1)])
    assert not any(r["comparisons"] for r in repo.board()["rows"] if r["market"] == 1)
    repo.ingest([update("pinnacle", at + 1, rule="different", home="Spirit", away="Natus Vincere")])
    assert not any(r["comparisons"] for r in repo.board()["rows"])
    assert repo.one("SELECT count(*) FROM discrepancies WHERE ended_ms IS NULL")[0] == 0


@pytest.mark.parametrize(
    "flags", [{"active": False}, {"ask_size": 0}, {"book_received_ms": 1}, {"decimal": None, "ask": None}]
)
def test_ineligible_snapshot_suppresses_signals(repo, flags):
    p = update()
    p = p.model_copy(update={"quotes": tuple(q.model_copy(update=flags) for q in p.quotes)})
    repo.ingest([p, update("pinnacle")])
    assert all(not r["comparisons"] for r in repo.board()["rows"])


def test_one_missing_book_side_and_unknown_fee(repo):
    b = update("fonbet")
    repo.ingest([update(), b.model_copy(update={"quotes": b.quotes[:1]})])
    assert all(not r["comparisons"] for r in repo.board()["rows"])
    p = update()
    repo.ingest([b, p.model_copy(update={"market": p.market.model_copy(update={"fee_rate": None})})])
    assert all(not r["comparisons"] for r in repo.board()["rows"])


def test_observed_lead_lag_and_history_replay(repo):
    at = now_ms() - 6000
    repo.ingest([update(at=at), update("pinnacle", at)])
    repo.ingest([update(at=at + 2000, prices=(0.39, 0.62))])
    repo.ingest([update("pinnacle", at + 3100, prices=(2.01, 2.1))])
    result = repo.rows("SELECT * FROM latency_history")
    assert len(result) == 1 and (result[0]["leader"], result[0]["follower"], result[0]["lag_ms"]) == (
        "polymarket",
        "pinnacle",
        1100,
    )
    count = repo.high_water()
    repo.ingest([update("pinnacle", at + 3200, prices=(2.01, 2.1))])
    repo.ingest([update("pinnacle", at + 2000, prices=(3, 3))])
    assert repo.high_water() == count
    assert len(repo.export_page(None, 0, 20)) == 6


def test_persistent_manual_review_and_quota(settings):
    settings = settings.model_copy(update={"api_sport_daily_limit": 1})
    repo = Repository(settings)
    p = update()
    b = update("fonbet", start_ms=p.event.start_ms + 50 * 60_000)
    repo.ingest([p, b])
    review = repo.board()["reviews"][0]
    assert len({r["event_id"] for r in repo.board()["rows"]}) == 2
    assert repo.reserve_api_sport() == 0 and repo.reserve_api_sport() > 0
    repo.close()
    repo = Repository(settings)
    try:
        assert repo.reserve_api_sport() > 0
        repo.review(review["id"], True)
        assert len({r["event_id"] for r in repo.board()["rows"]}) == 1
        assert repo.board()["review_count"] == 0
        with pytest.raises(KeyError):
            repo.review(review["id"], True)
    finally:
        repo.close()


def test_retire_and_revive_after_discovery(repo):
    repo.ingest([update()])
    repo.retire_poly([], [], [])
    assert not repo.board()["rows"]
    assert repo.archive(0, 10, "navi")["total"] == 1
    at = now_ms() + 1
    repo.ingest([update(at=at)])
    assert len(repo.board()["rows"]) == 2 and all(
        r["quotes"]["polymarket"]["active"] for r in repo.board()["rows"]
    )


def test_schema_upgrade_preserves_prior_history(settings):
    import sqlite3

    from database.models import MIGRATIONS

    db = sqlite3.connect(settings.db_path)
    db.executescript(MIGRATIONS[0].read_text())
    db.execute("INSERT INTO prices_history VALUES('prior',1,.5)")
    db.commit()
    db.close()
    repo = Repository(settings)
    try:
        assert repo.one("PRAGMA user_version")[0] == len(MIGRATIONS)
        assert tuple(repo.one("SELECT price,received_ms FROM prices_history")) == (0.5, None)
        assert repo.one("PRAGMA foreign_key_check") is None
    finally:
        repo.close()


def test_history_preserves_original_fee_and_liquidity(repo):
    first = update()
    repo.ingest([first])
    later = update(at=now_ms() + 1, prices=(0.39, 0.63))
    later = later.model_copy(
        update={"market": later.market.model_copy(update={"fee_rate": 0.03, "liquidity": 15000})}
    )
    repo.ingest([later])
    records = repo.export_page(None, 0, 20)
    assert [r["fee_rate"] for r in records] == [0.05, 0.05, 0.03, 0.03]
    assert records[0]["liquidity"] is None and records[-1]["liquidity"] == 15000

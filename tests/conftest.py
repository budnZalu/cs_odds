import json
from pathlib import Path

import pytest

from config.settings import Settings
from core.models import Event, Market, Quote, Update, now_ms
from database.repository import Repository

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture
def fixture_json():
    return lambda name: json.loads((FIXTURES / f"polymarket_{name}.json").read_text())


@pytest.fixture
def settings(tmp_path):
    return Settings(db_path=tmp_path / "test.sqlite", collect=False, threshold_pp=1)


@pytest.fixture
def repo(settings):
    repository = Repository(settings)
    yield repository
    repository.close()


def update(source="polymarket", at=None, prices=None, number=0, rule="test-reviewed", **event_fields):
    """Synthetic values for isolated tests only."""
    at = now_ms() if at is None else at
    fields = {
        "source": source,
        "external_id": source + "-fixture",
        "home": "NAVI",
        "away": "Team Spirit",
        "tournament": "Test Cup",
        "start_ms": at + 3_600_000,
        "status": "prematch",
        "best_of": 3,
    }
    event = Event(**(fields | event_fields))
    poly = source == "polymarket"
    market = Market(
        external_id=f"market-{number}",
        number=number,
        rule=rule,
        token_ids=("0", "1") if poly else None,
        fee_rate=0.05 if poly else None,
        fee_exponent=1 if poly else None,
    )
    if prices is None:
        prices = (0.40, 0.62) if poly else (1.90, 2.10)
    quotes = []
    for side, price in enumerate(prices):
        quotes.append(
            Quote(
                side=side,
                received_ms=at,
                decimal=1 / price if poly else price,
                ask=price if poly else None,
                bid=price - 0.01 if poly else None,
                ask_size=10 if poly else None,
                active=True,
            )
        )
    return Update(event=event, market=market, quotes=quotes)

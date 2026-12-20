from uuid import uuid4

from core.models import now_ms
from execution.state_machine import Book, Scenario, Signal


def example(book: Book, scenario: Scenario, identity: str | None = None) -> Signal:
    return Signal(
        key="demo/" + (identity or uuid4().hex),
        match="North / South · тренировка",
        market=0,
        bookmaker=book,
        team="North",
        opponent="South",
        token="practice",
        ask=0.40,
        odds=2,
        volume=2 if scenario == "liquidity" else 100,
        fee=0.05,
        exponent=1,
        rules_match=True,
        expires_ms=now_ms() + 30_000,
        scenario=scenario,
        demo=True,
    )

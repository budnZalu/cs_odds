"""Reproducible, synthetic SQLite workload. Run python -m tests.benchmark."""

import statistics
import tempfile
import time
from pathlib import Path

from config.settings import Settings
from core.models import Event, Market, Quote, Update, now_ms
from database.repository import Repository


def run() -> None:
    with tempfile.TemporaryDirectory() as temp:
        repo = Repository(Settings(db_path=Path(temp) / "bench.db"))
        events = []
        at = now_ms()
        for i in range(50):
            for source in ("polymarket", "pinnacle"):
                event = Event(
                    source=source,
                    external_id=str(i),
                    home=f"Club {i} Alpha",
                    away=f"Team {i} Omega",
                    tournament="Synthetic CS2",
                    start_ms=at + i * 60_000,
                    status="live",
                    best_of=3,
                )
                market = Market(external_id=str(i), number=0, rule="synthetic", fee_rate=0.05, fee_exponent=1)
                events.append((event, market))
        start = time.perf_counter()
        for batch in range(25):
            updates = []
            for event, market in events:
                poly = event.source == "polymarket"
                prices = (
                    (0.43 + (batch % 3) * 0.01, 0.60 - (batch % 3) * 0.01)
                    if poly
                    else (1.84 + (batch % 2) * 0.02, 2.1)
                )
                quotes = tuple(
                    Quote(
                        side=side,
                        received_ms=now_ms(),
                        decimal=1 / p if poly else p,
                        active=True,
                        ask=p if poly else None,
                        ask_size=10 if poly else None,
                        bids=((p - 0.01, 20),) if poly else None,
                        asks=((p, 10),) if poly else None,
                    )
                    for side, p in enumerate(prices)
                )
                updates.append(Update(event=event, market=market, quotes=quotes))
            repo.ingest(updates)
        elapsed = time.perf_counter() - start
        times = []
        for _ in range(20):
            start = time.perf_counter()
            result = repo.board()
            times.append((time.perf_counter() - start) * 1000)
        print(
            f"5000 input quotes in {elapsed:.3f}s, {5000 / elapsed:.0f}/s; history {repo.high_water()}, "
            f"rows {len(result['rows'])}, board median {statistics.median(times):.2f}ms"
        )
        print("SQLite integrity:", repo.one("PRAGMA integrity_check")[0])
        repo.close()


if __name__ == "__main__":
    run()

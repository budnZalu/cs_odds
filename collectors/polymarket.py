import asyncio
import hashlib
import json
import logging
import math
import re
import ssl
import time
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

import certifi
import httpx
from websockets.asyncio.client import connect

from collectors.base import Sink, error_text, retry_delay
from core.models import Event, Market, Quote, Update, now_ms, timestamp
from core.normalization import team, tennis_name

GAMMA = "https://gamma-api.polymarket.com"
CLOB = "https://clob.polymarket.com"
WS = "wss://ws-subscriptions-clob.polymarket.com/ws/market"
log = logging.getLogger("scanner.polymarket")
TENNIS_LEAGUES = {"tennis", "atp", "wta", "itf", "utr", "atp-doubles", "wta-doubles"}


@dataclass(frozen=True)
class Instrument:
    event: Event
    market: Market
    side: int


def array(value: list | str) -> list:
    return json.loads(value) if isinstance(value, str) else value


def instruments(raw: dict) -> dict[str, Instrument]:
    league = (raw.get("sport") or {}).get("sport")
    tags = {t.get("slug") for t in raw.get("tags") or []}
    if league == "cs2" or (not league and "counter-strike-2" in tags):
        sport = "cs2"
    elif league in TENNIS_LEAGUES or (not league and "tennis" in tags):
        sport = "tennis"
    else:
        return {}
    if raw.get("ended") or raw.get("closed") or raw.get("archived"):
        return {}
    teams = raw.get("teams") or []
    if len(teams) != 2 or not all(isinstance(t, dict) and t.get("name") for t in teams):
        return {}
    teams = sorted(teams, key=lambda x: x.get("ordering") == "away")
    names = [entry["name"] for entry in teams]
    normalize = tennis_name if sport == "tennis" else team
    normalized = [normalize(name) for name in names]
    meta = raw.get("eventMetadata") or {}
    tournament = " ".join(str(meta[k]) for k in ("league", "serie", "tournament") if meta.get(k))
    if sport == "tennis":
        tournament = tournament or raw.get("title", "").rpartition(":")[0] or (league or "tennis").upper()
    bo = re.search(r"\bBO\s*([135])\b", raw.get("title", ""), re.IGNORECASE) if sport == "cs2" else None
    result = {}
    for market in raw.get("markets", []):
        if not (market.get("active") and market.get("acceptingOrders") and market.get("enableOrderBook")):
            continue
        if market.get("closed") or market.get("archived"):
            continue
        label = (market.get("groupItemTitle") or "").strip().casefold()
        if market.get("sportsMarketType") == "moneyline" and (
            label == "match winner" or (sport == "tennis" and not label)
        ):
            number = 0
        elif (
            sport == "cs2"
            and market.get("sportsMarketType") == "child_moneyline"
            and (m := re.fullmatch(r"Map ([1-5]) Winner", label, re.IGNORECASE))
        ):
            number = int(m[1])
        else:
            continue
        try:
            event = Event(
                source="polymarket",
                sport=sport,
                external_id=str(raw["id"]),
                home=names[0],
                away=names[1],
                tournament=tournament or raw.get("title", "").partition(" - ")[2],
                start_ms=timestamp(raw.get("startTime") or market.get("gameStartTime")),
                status="live" if raw.get("live") else "prematch",
                best_of=int(bo[1]) if bo else None,
            )
            version = market.get("version") or raw.get("version")
            ids = array(market.get("positionIds") if version == "v2" else market.get("clobTokenIds"))
            outcomes = [normalize(o) for o in array(market["outcomes"])]
            if len(ids) != 2 or len(set(ids)) != 2 or len(outcomes) != 2 or len(set(outcomes)) != 2:
                continue
            if set(outcomes) != set(normalized):
                continue
            ordered = tuple(str(ids[outcomes.index(name)]) for name in normalized)
            terms = market.get("description") or ""
            digest = hashlib.sha256(terms.encode()).hexdigest()[:20]
            fee = market.get("feeSchedule") or {}
            definition = Market(
                external_id=str(market["id"]),
                number=number,
                condition_id=market["conditionId"],
                token_ids=ordered,
                metadata_source_ms=timestamp(market.get("updatedAt")),
                rule=f"polymarket/{market['id']}/{digest}",
                terms=terms,
                liquidity=market.get("liquidityNum"),
                volume=market.get("volumeNum"),
                fee_rate=0 if market.get("feesEnabled") is False else fee.get("rate"),
                fee_exponent=fee.get("exponent"),
            )
            for side, token in enumerate(ordered):
                result[token] = Instrument(event, definition, side)
        except (ValueError, KeyError, TypeError, IndexError) as exc:
            log.warning("Skipped invalid Gamma market %s (%s)", market.get("id"), type(exc).__name__)
    return result


def levels(values: list[dict]) -> dict[float, float]:
    result = {}
    for entry in values:
        price, size = float(entry["price"]), float(entry["size"])
        if 0 < price <= 1 and size > 0 and math.isfinite(size):
            result[price] = size
    return result


@dataclass
class Book:
    bids: dict[float, float] = field(default_factory=dict)
    asks: dict[float, float] = field(default_factory=dict)
    source_ms: int | None = None
    received_ms: int = 0
    last: float | None = None
    trade_ms: int | None = None
    trade_received_ms: int | None = None
    ready: bool = False

    def snapshot(self, raw: dict, received: int) -> bool:
        stamp = timestamp(raw.get("timestamp"))
        if self.source_ms and stamp and stamp < self.source_ms:
            return False
        self.bids, self.asks = levels(raw["bids"]), levels(raw["asks"])
        self.ready, self.received_ms, self.source_ms = True, received, stamp
        return True

    def delta(self, entry: dict, stamp: int | None, received: int) -> bool:
        if not self.ready or (self.source_ms and stamp and stamp < self.source_ms):
            return False
        if entry.get("side") not in ("BUY", "SELL"):
            return False
        target = self.bids if entry["side"] == "BUY" else self.asks
        price, size = float(entry["price"]), float(entry["size"])
        if not (0 < price <= 1 and size >= 0 and math.isfinite(size)):
            return False
        if size:
            target[price] = size
        else:
            target.pop(price, None)
        self.received_ms, self.source_ms = received, stamp
        return True

    def quote(self, side: int, received: int, depth: int) -> Quote:
        bids = sorted(self.bids.items(), reverse=True)[:depth]
        asks = sorted(self.asks.items())[:depth]
        ask = asks[0][0] if asks else None
        return Quote(
            side=side,
            received_ms=received,
            source_ms=self.source_ms,
            book_received_ms=self.received_ms,
            bid=bids[0][0] if bids else None,
            ask=ask,
            last=self.last,
            trade_source_ms=self.trade_ms,
            trade_received_ms=self.trade_received_ms,
            ask_size=asks[0][1] if asks else None,
            decimal=1 / ask if ask else None,
            active=self.ready,
            bids=bids,
            asks=asks,
        )


class Polymarket:
    def __init__(self) -> None:
        self.catalog: dict[str, Instrument] = {}
        self.books: dict[str, Book] = {}
        self.resolved: set[str] = set()
        self.tls = ssl.create_default_context(cafile=certifi.where())
        self.last_rest = 0.0
        self.healthy_streams: set[int] = set()
        self.stream_keys: set[str] = set()
        self.stream_tasks: list[asyncio.Task] = []
        self.tags: dict[str, int] = {}
        self.ended: set[str] = set()

    async def discover(self, client: httpx.AsyncClient) -> dict[str, Instrument]:
        sports = ("cs2", "tennis")
        results = await asyncio.gather(
            *(self._discover_sport(client, sport) for sport in sports), return_exceptions=True
        )
        found, ended = {}, set()
        for sport, result in zip(sports, results):
            if isinstance(result, BaseException):
                if not isinstance(result, Exception) or all(isinstance(r, Exception) for r in results):
                    raise result
                # A failed page must not retire an entire sport's existing subscriptions.
                log.warning("Gamma %s discovery failed: %s", sport, error_text(result))
                found.update({k: v for k, v in self.catalog.items() if v.event.sport == sport})
                continue
            catalog, finished = result
            found.update(catalog)
            ended.update(finished)
        self.ended = ended
        return found

    async def _discover_sport(
        self, client: httpx.AsyncClient, sport: str
    ) -> tuple[dict[str, Instrument], set[str]]:
        if sport not in self.tags:
            if sport == "cs2":
                sports = (await client.get(f"{GAMMA}/sports")).raise_for_status().json()
                self.tags[sport] = int(next(s["primaryTagId"] for s in sports if s.get("sport") == sport))
            else:
                # ATP, WTA, ITF and UTR have distinct primary tags but share the tennis tag.
                tag = (await client.get(f"{GAMMA}/tags/slug/tennis")).raise_for_status().json()
                self.tags[sport] = int(tag["id"])
        since = datetime.now(timezone.utc) - timedelta(hours=12)
        params = {
            "tag_id": self.tags[sport],
            "closed": "false",
            "limit": 50,
            "start_time_min": since.isoformat(),
            "order": "id",
            "ascending": "false",
        }
        found, seen, ended = {}, set(), set()
        while True:
            page = (await client.get(f"{GAMMA}/events/keyset", params=params)).raise_for_status().json()
            for raw in page["events"]:
                if raw.get("ended"):
                    ended.add(str(raw["id"]))
                found.update(instruments(raw))
            cursor = page.get("next_cursor")
            if not cursor:
                return found, ended
            if cursor in seen:
                raise ValueError("Gamma returned repeated cursor")
            seen.add(cursor)
            params["after_cursor"] = cursor

    def _updates(self, tokens: Iterable[str], received: int, depth: int) -> list[Update]:
        updates = []
        for token in tokens:
            inst, book = self.catalog.get(token), self.books.get(token)
            if inst and book and book.ready and token not in self.resolved:
                updates.append(
                    Update(
                        event=inst.event, market=inst.market, quotes=(book.quote(inst.side, received, depth),)
                    )
                )
        return updates

    def apply_frame(self, frame: dict, received: int, depth: int) -> list[Update]:
        kind = frame.get("event_type")
        token = frame.get("asset_id")
        stamp = timestamp(frame.get("timestamp"))
        changed = set()
        if kind == "market_resolved":
            inactive = []
            for token in frame.get("assets_ids", []):
                if inst := self.catalog.get(token):
                    self.resolved.add(token)
                    inactive.append(
                        Update(
                            event=inst.event,
                            market=inst.market,
                            quotes=(
                                Quote(side=inst.side, received_ms=received, source_ms=stamp, active=False),
                            ),
                        )
                    )
            return inactive
        if kind == "price_change":
            for entry in frame.get("price_changes", []):
                token = entry.get("asset_id")
                if token in self.catalog and self.books.setdefault(token, Book()).delta(
                    entry, stamp, received
                ):
                    changed.add(token)
        elif token in self.catalog:
            book = self.books.setdefault(token, Book())
            if kind == "book" and book.snapshot(frame, received):
                changed.add(token)
            elif kind == "last_trade_price" and (not book.trade_ms or not stamp or stamp >= book.trade_ms):
                price = float(frame["price"])
                if 0 < price <= 1:
                    book.last, book.trade_ms, book.trade_received_ms = price, stamp, received
                    changed.add(token)
        return self._updates(changed, received, depth)

    async def stream(self, sink: Sink, tokens: list[str], channel: int) -> None:
        delay = 1
        while True:
            try:
                # A delta following a disconnect cannot complete the missing interval.
                async with connect(
                    WS, ssl=self.tls, open_timeout=10, max_size=32 * 1024 * 1024, ping_interval=20
                ) as ws:
                    await ws.send(
                        json.dumps({"type": "market", "assets_ids": tokens, "custom_feature_enabled": True})
                    )
                    seeded = set()
                    next_ping = time.monotonic() + 8
                    last_data = time.monotonic()
                    while True:
                        if time.monotonic() >= next_ping:
                            await ws.send("PING")
                            next_ping = time.monotonic() + 8
                        try:
                            message = await asyncio.wait_for(
                                ws.recv(), max(0.1, next_ping - time.monotonic())
                            )
                        except TimeoutError:
                            if time.monotonic() - last_data > 30:
                                raise ConnectionError("WS idle")
                            continue
                        last_data = time.monotonic()
                        if message == "PONG":
                            continue
                        received = now_ms()
                        payload = json.loads(message)
                        frames = payload if isinstance(payload, list) else [payload]
                        updates = []
                        for frame in frames:
                            if frame.get("event_type") == "book":
                                seeded.add(frame.get("asset_id"))
                            if frame.get("event_type") == "price_change":
                                frame["price_changes"] = [
                                    c for c in frame.get("price_changes", []) if c.get("asset_id") in seeded
                                ]
                            updates.extend(self.apply_frame(frame, received, sink.settings.depth_levels))
                        if updates:
                            await sink.write(updates)
                        if channel not in self.healthy_streams and seeded:
                            self.healthy_streams.add(channel)
                            await sink.status(
                                "polymarket", "online", f"CLOB WebSocket и REST · токенов {len(tokens)}"
                            )
                        delay = 1
            except Exception as exc:  # noqa: BLE001 -- supervise the long-lived connection.
                self.healthy_streams.discard(channel)
                if hasattr(sink, "connection_lost"):
                    sink.connection_lost("Polymarket")
                available = (
                    self.healthy_streams or time.monotonic() - self.last_rest < 2 * sink.settings.snapshot_s
                )
                state = "online" if available else "error"
                await sink.status(
                    "polymarket",
                    state,
                    f"WebSocket · {error_text(exc)} · повтор через {delay} с; резерв REST",
                )
                await asyncio.sleep(delay)
                delay = min(delay * 2, 60)

    async def snapshot(self, client: httpx.AsyncClient, sink: Sink) -> None:
        async def fetch(path: str, body: list[dict]) -> tuple[list, int]:
            response = await client.post(CLOB + path, json=body)
            received = now_ms()
            return response.raise_for_status().json(), received

        tokens = [token for token in self.catalog if token not in self.resolved]
        for offset in range(0, len(tokens), 100):
            batch = tokens[offset : offset + 100]
            body = [{"token_id": token} for token in batch]
            trades_start = now_ms()

            books_reply, trades_reply = await asyncio.gather(
                fetch("/books", body), fetch("/last-trades-prices", body), return_exceptions=True
            )
            if isinstance(books_reply, BaseException):
                raise books_reply
            rows, book_time = books_reply
            if isinstance(trades_reply, BaseException):
                log.warning("Last trades temporarily unavailable: %s", error_text(trades_reply))
                trades, trade_time = [], book_time
            else:
                trades, trade_time = trades_reply
            at = max(book_time, trade_time)
            for row in trades:
                token = row.get("token_id")
                if token not in self.catalog or not row.get("price") or not row.get("side"):
                    continue
                book = self.books.setdefault(token, Book())
                if (book.trade_received_ms or 0) <= trades_start:
                    price = float(row["price"])
                    if 0 < price <= 1 and price != book.last:
                        book.last, book.trade_received_ms, book.trade_ms = price, trade_time, None
            changed, returned = [], set()
            for row in rows:
                token = row.get("asset_id")
                if token in self.catalog:
                    returned.add(token)
                    if self.books.setdefault(token, Book()).snapshot(row, book_time):
                        changed.append(token)
            updates = self._updates(changed, at, sink.settings.depth_levels)
            for token in set(batch) - returned:
                inst = self.catalog[token]
                book = self.books.get(token)
                if book and book.received_ms > trades_start:
                    continue
                self.books.pop(token, None)
                updates.append(
                    Update(
                        event=inst.event,
                        market=inst.market,
                        quotes=(Quote(side=inst.side, received_ms=at, active=False),),
                    )
                )
            await sink.write(updates)

    async def history(self, client: httpx.AsyncClient, sink: Sink) -> None:
        while True:
            for token in list(self.catalog):
                if token in self.resolved:
                    continue
                try:
                    resp = await client.get(
                        f"{CLOB}/prices-history", params={"market": token, "interval": "1d", "fidelity": 5}
                    )
                    rows = resp.raise_for_status().json()["history"]
                    entries = [
                        (token, int(r["t"]) * 1000, float(r["p"])) for r in rows if 0 <= float(r["p"]) <= 1
                    ]
                    await sink.store("history_prices", entries)
                except (httpx.HTTPError, ValueError, KeyError) as exc:
                    log.warning("CLOB history %s: %s", token[:10], error_text(exc))
                    await asyncio.sleep(retry_delay(exc, 2))
                await asyncio.sleep(0.12)
            await asyncio.sleep(sink.settings.history_s if self.catalog else 2)

    async def run(self, client: httpx.AsyncClient, sink: Sink) -> None:
        history_task = asyncio.create_task(self.history(client, sink))
        discovery_at, delay = 0.0, 1
        try:
            while True:
                try:
                    if time.monotonic() >= discovery_at:
                        catalog = await self.discover(client)
                        stale = self.catalog.keys() - catalog.keys()
                        await sink.store(
                            "retire_poly",
                            list(catalog),
                            list({i.event.external_id for i in catalog.values()}),
                            list(self.ended),
                        )
                        for token in stale:
                            self.books.pop(token, None)
                        self.catalog = catalog
                        self.resolved.intersection_update(catalog)
                        discovery_at = time.monotonic() + sink.settings.discovery_s
                    if set(self.catalog) != self.stream_keys:
                        for task in self.stream_tasks:
                            task.cancel()
                        await asyncio.gather(*self.stream_tasks, return_exceptions=True)
                        self.stream_tasks.clear()
                        self.stream_keys = set(self.catalog)
                        self.healthy_streams.clear()
                        tokens = list(self.catalog)
                        for i in range(0, len(tokens), 200):
                            self.stream_tasks.append(
                                asyncio.create_task(self.stream(sink, tokens[i : i + 200], i))
                            )
                    await self.snapshot(client, sink)
                    self.last_rest = time.monotonic()
                    channel = (
                        f"WebSocket {len(self.healthy_streams)}/{len(self.stream_tasks)} + REST"
                        if self.healthy_streams
                        else "REST"
                    )
                    await sink.status(
                        "polymarket",
                        "online" if self.catalog else "idle",
                        f"{channel} · активных токенов {len(self.catalog) - len(self.resolved)}",
                    )
                    delay = 1
                    await asyncio.sleep(sink.settings.snapshot_s)
                except Exception as exc:  # noqa: BLE001 -- supervise the long-lived connection.
                    pause = retry_delay(exc, delay)
                    await sink.status(
                        "polymarket",
                        "online" if self.healthy_streams else "error",
                        f"REST · {error_text(exc)} · повтор через {pause:g} с",
                    )
                    log.warning("REST collection error: %s", error_text(exc))
                    await asyncio.sleep(pause)
                    delay = min(delay * 2, 120)
        finally:
            tasks = [*self.stream_tasks, history_task]
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

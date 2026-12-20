"""API-SPORT: one shared bookmaker request per page and a socket per sport."""

import asyncio
import json
import math
import ssl
import time
from urllib.parse import urlencode

import certifi
import httpx
from websockets.asyncio.client import connect

from collectors.base import Sink, error_text, retry_delay
from core.models import Event, Market, Quote, Source, Update, now_ms, timestamp
from database.quota import DAY_MS

URL = "https://api.api-sport.ru/v2"
WS = "wss://ws.api.api-sport.ru/"
CS2_CATEGORY = 1572  # API-SPORT category "Counter Strike"
BOOKMAKERS = ("melbet", "pari", "marathon", "betboom", "pinnacle")
PLAYING = {"notstarted": "prematch", "inprogress": "live"}


class RestPause(Exception):
    def __init__(self, seconds: float, reason: str) -> None:
        super().__init__(reason)
        self.seconds = seconds


def metadata(row: dict, sport: str = "esports") -> dict:
    """Discard statistics and player data before caching match identity."""
    return {
        key: row.get(key)
        for key in ("id", "status", "homeTeam", "awayTeam", "startTimestamp", "category", "tournament")
    } | {"best_of": ((row.get("esports") or {}).get("bestOf") if sport == "esports" else (row.get("tennis") or {}).get("bestOf"))}


class Bookmaker:
    name: Source

    def parse(self, match: dict, board: dict | None, received: int, known: bool, sport: str = "esports") -> Update | None:
        if (sport == "esports" and (match.get("category") or {}).get("id") != CS2_CATEGORY) or match.get("status") not in PLAYING:
            return None
        board = board or {}
        result = (board.get("markets") or {}).get("result") or {}
        stakes = result.get("stakes") or {}
        allowed = {"w1", "w2"}
        keys = set(result.get("stakeKeys") or stakes)
        two_way = (
            bool(keys) and keys <= allowed and set(stakes) <= allowed and result.get("hasArgument") is False
        )
        if not two_way and not known:
            return None
        external_id = f"api-sport/{match['id']}" if sport == "esports" else f"api-sport/tennis/{match['id']}"
        event = Event(
            source=self.name,
            sport="cs2" if sport == "esports" else "tennis",
            external_id=external_id,
            home=match["homeTeam"]["name"],
            away=match["awayTeam"]["name"],
            tournament=match["tournament"]["name"],
            start_ms=timestamp(match["startTimestamp"]),
            status=PLAYING[match["status"]],
            best_of=match.get("best_of") if match.get("best_of") in (1, 3, 5) else None,
        )
        market = Market(
            external_id="result",
            number=0,
            rule=f"{self.name}/{external_id}/result",
            terms="Победитель матча, два исхода. Условия расчёта букмекера требуют сверки.",
        )
        open_market = two_way and board.get("isBettingActive") is True and result.get("status") == "open"
        quotes = []
        for side, key in enumerate(("w1", "w2")):
            leg = stakes.get(key) or {}
            try:
                price = float(leg.get("factor"))
            except (ValueError, TypeError):
                price = 0
            active = bool(
                open_market
                and key in keys
                and not leg.get("suspended")
                and math.isfinite(price)
                and price >= 1
            )
            quotes.append(
                Quote(
                    side=side,
                    received_ms=received,
                    source_ms=timestamp(leg.get("dateUpdateMs")),
                    provider_ms=timestamp(board.get("updatedAt")),
                    decimal=price if active else None,
                    active=active,
                )
            )
        return Update(event=event, market=market, quotes=quotes)


class ApiSport:
    def __init__(self, books: list[Bookmaker], sport: str = "esports"):
        self.books = books
        if sport not in ("esports", "tennis"):
            raise ValueError("Unsupported API-SPORT sport")
        self.sport = sport
        self.desired: set[int] = set()
        self.known: set[tuple[int, str]] = set()
        self.counts: dict[tuple[int, str], int] = {}
        self.ws_seen: dict[int, int] = {}
        self.removed: dict[int, int] = {}
        self.targets_changed = asyncio.Event()
        self.ws_online = False
        self.rest_note = ""
        self.ws_note = ""
        self.last_rest: int | None = None
        self.last_report = 0.0
        self.lock = asyncio.Lock()
        self.rest_lock = asyncio.Lock()
        self.stages: dict[int, str] = {}

    async def report(self, sink: Sink, force: bool = False) -> None:
        if not force and time.monotonic() - self.last_report < 15:
            return
        self.last_report = time.monotonic()
        channel = "WebSocket" if self.ws_online else "REST"
        for book in self.books:
            count = sum(n for (_, name), n in self.counts.items() if name == book.name)
            state = "online" if count else "idle"
            if self.rest_note and not self.ws_online and not self.last_rest:
                state = "error"
            sport_label = "CS2" if self.sport == "esports" else "Теннис"
            detail = f"API-SPORT {sport_label} · {channel} · активных исходов в последней линии {count}"
            for note in (self.rest_note, self.ws_note):
                if note:
                    detail += " · " + note
            await sink.status(book.name, state, detail, sport=self.sport)

    async def page(self, client: httpx.AsyncClient, sink: Sink, status: str, page: int) -> dict:
        wait = await sink.store("reserve_api_sport")
        if wait:
            raise RestPause(wait / 1000, "Достигнут лимит REST, ожидание свободного запроса")
        return await self._reserved_page(client, sink, status, page)

    async def _reserved_page(self, client: httpx.AsyncClient, sink: Sink, status: str, page: int) -> dict:
        response = await client.get(
            f"{URL}/{self.sport}/matches",
            headers={"Authorization": sink.settings.api_sport_key.get_secret_value()},
            params={
                **({"category_ids": CS2_CATEGORY} if self.sport == "esports" else {}),
                "status": status,
                "has_bk_odds": "true",
                "with_bk_odds": "true",
                "bookmaker_ids": ",".join(b.name for b in self.books),
                "page": page,
                "page_size": 500,
            },
        )
        if response.status_code == 429:
            after = response.headers.get("Retry-After", "")
            seconds = int(after) if after.isdecimal() and int(after) > 0 else DAY_MS // 1000
            await sink.store("pause_api_sport", now_ms() + seconds * 1000)
            raise RestPause(seconds, "API-SPORT временно исчерпал REST-квоту (HTTP 429)")
        response.raise_for_status()
        return response.json()

    async def publish(self, sink: Sink, match: dict, boards: dict, received: int, full: bool) -> None:
        identity = match["id"]
        updates = []
        for book in self.books:
            key = identity, book.name
            if not full and book.name not in boards:
                continue
            update = book.parse(match, boards.get(book.name), received, key in self.known, self.sport)
            if update is not None:
                updates.append(update)
        await sink.write(updates)
        self.stages[identity] = PLAYING[match["status"]]
        for u in updates:
            key = identity, u.event.source
            self.known.add(key)
            self.counts[key] = sum(q.active for q in u.quotes)

    def external_id(self, identity: int) -> str:
        return f"api-sport/{identity}" if self.sport == "esports" else f"api-sport/tennis/{identity}"

    async def retire(self, sink: Sink, ids: set[int], ended: bool = False) -> None:
        if ids:
            await sink.store(
                "retire_book_events", [b.name for b in self.books], [self.external_id(i) for i in ids], ended
            )
        self.known = {k for k in self.known if k[0] not in ids}
        self.counts = {k: v for k, v in self.counts.items() if k[0] not in ids}
        for i in ids:
            self.ws_seen.pop(i, None)
            self.stages.pop(i, None)

    def _parse_page(self, data: dict) -> tuple[dict, int]:
        received = now_ms()
        matches, pages = data["matches"], int(data["totalPages"])
        if not isinstance(matches, list) or not 0 <= pages <= 100:
            raise ValueError("Invalid or incomplete API-SPORT page")
        found = {}
        for raw in matches:
            if self.sport == "esports" and (raw.get("category") or {}).get("id") != CS2_CATEGORY:
                continue
            if raw.get("status") in PLAYING:
                found[int(raw["id"])] = (raw, received)
        return found, pages

    async def poll(self, client: httpx.AsyncClient, sink: Sink) -> None:
        """Optional scheduler scans all pages and reserves each request individually."""
        async with self.rest_lock:
            started = now_ms()
            found = {}
            for stage in PLAYING:
                current = 1
                while True:
                    rows, pages = self._parse_page(await self.page(client, sink, stage, current))
                    found.update(rows)
                    if current >= pages:
                        break
                    current += 1
            await self._apply_pages(sink, started, found, set(PLAYING.values()))

    async def refresh_reserved(self, client: httpx.AsyncClient, sink: Sink) -> list[dict]:
        """Use the two first-page requests already reserved for this sport."""
        started = now_ms()

        async def first_page(stage: str):
            return self._parse_page(await self._reserved_page(client, sink, stage, 1))

        pages = await asyncio.gather(*(first_page(stage) for stage in PLAYING), return_exceptions=True)
        found, complete, results = {}, set(), []
        for stage, page in zip(PLAYING.values(), pages):
            item = {"sport": "cs2" if self.sport == "esports" else "tennis", "status": stage}
            if isinstance(page, BaseException):
                if not isinstance(page, Exception):
                    raise page
                item["error"] = str(page) if isinstance(page, RestPause) else error_text(page)
            else:
                rows, total_pages = page
                # Process LIVE last if a match transitioned between the requests.
                found.update(rows)
                if total_pages <= 1:
                    complete.add(stage)
                item.update(matches=len(rows), total_pages=total_pages)
            results.append(item)
        if complete or found:
            await self._apply_pages(sink, started, found, complete)
        return results

    async def _apply_pages(self, sink: Sink, started: int, found: dict, complete: set[str]) -> None:
        async with self.lock:
            self.removed = {i: t for i, t in self.removed.items() if t >= started}
            for identity in self.removed:
                found.pop(identity, None)
            for identity, (raw, at) in found.items():
                if self.ws_seen.get(identity, 0) < started and isinstance(raw.get("oddsBk"), dict):
                    await self.publish(sink, metadata(raw, self.sport), raw["oddsBk"], at, full=True)
            desired = set(found)
            # A failed or truncated stage cannot prove that a previous match disappeared.
            if len(complete) < len(PLAYING):
                desired.update(i for i in self.desired if self.stages.get(i) not in complete)
            # A socket update can race the two REST queries while a match enters LIVE.
            desired.update(i for i, t in self.ws_seen.items() if t >= started and i in self.desired)
            await self.retire(sink, (self.desired | {k[0] for k in self.known}) - desired)
            if self.desired != desired:
                self.desired = desired
                self.targets_changed.set()
            self.last_rest, self.rest_note = now_ms(), ""
        await self.report(sink, True)

    async def frame(self, sink: Sink, msg: dict, seeded: dict, watermarks: dict) -> None:
        if msg.get("sportSlug") != self.sport or (identity := msg.get("matchId")) not in self.desired:
            return
        kind, at = msg.get("type"), now_ms()
        stamp = timestamp(msg.get("timestamp")) or at
        if stamp < watermarks.get(identity, 0):
            return
        if kind == "match_deleted":
            match = None
        elif kind == "match_snapshot":
            raw = msg["data"]
            if raw.get("id") != identity or (self.sport == "esports" and (raw.get("category") or {}).get("id") != CS2_CATEGORY):
                return
            match = metadata(raw, self.sport)
            boards = raw.get("oddsBk")
            full = isinstance(boards, dict) or (
                identity in seeded and seeded[identity]["status"] != match["status"]
            )
        elif kind == "match_delta" and identity in seeded:
            match = seeded[identity].copy()
            changes = msg.get("changes") or {}
            boards = {}
            for part in ("added", "updated"):
                fields = changes.get(part) or {}
                if "status" in fields:
                    match["status"] = fields["status"]
                boards.update(fields.get("oddsBk") or {})
            # On stage change invalidate pre-match legs unless the new board is supplied.
            full = match["status"] != seeded[identity]["status"]
            if not full and not any(b.name in boards for b in self.books):
                return
        else:
            return
        async with self.lock:
            if identity not in self.desired:
                return
            self.ws_seen[identity], watermarks[identity] = at, stamp
            if match is None or match["status"] not in PLAYING:
                self.removed[identity] = at
                await self.retire(sink, {identity}, ended=bool(match and match["status"] == "finished"))
                self.desired.discard(identity)
                self.targets_changed.set()
                seeded.pop(identity, None)
            else:
                seeded[identity] = match
                if full or boards:
                    await self.publish(sink, match, boards or {}, at, full)
        await self.report(sink)

    async def stream(self, sink: Sink) -> None:
        key = sink.settings.api_sport_key.get_secret_value()
        url = WS + "?" + urlencode({"apiKey": key})
        tls = ssl.create_default_context(cafile=certifi.where())
        delay = 2
        while True:
            if not self.desired:
                self.targets_changed.clear()
                await self.targets_changed.wait()
                continue
            try:
                async with connect(url, ssl=tls, open_timeout=10, max_size=16 * 1024 * 1024) as ws:
                    hello = json.loads(await asyncio.wait_for(ws.recv(), 12))
                    if hello.get("type") != "connected":
                        raise ConnectionError("API-SPORT WS handshake")
                    subscribed, seeded, watermarks = set(), {}, {}
                    while self.desired:
                        targets = self.desired.copy()
                        for identity in subscribed - targets:
                            await ws.send(
                                json.dumps({"action": "unsubscribe", "topic": f"match:{self.sport}:{identity}"})
                            )
                            seeded.pop(identity, None)
                            watermarks.pop(identity, None)
                        for identity in targets - subscribed:
                            await ws.send(
                                json.dumps(
                                    {
                                        "action": "subscribe",
                                        "type": "match",
                                        "sportSlug": self.sport,
                                        "matchId": identity,
                                        "withBkOdds": True,
                                    }
                                )
                            )
                        subscribed = targets
                        try:
                            message = json.loads(await asyncio.wait_for(ws.recv(), 5))
                        except TimeoutError:
                            # Publish the initial snapshots even when the line stays quiet.
                            await self.report(sink)
                            continue
                        if message.get("type") == "error":
                            if message.get("code") == "NO_ACCESS":
                                raise PermissionError("Subscription denied")
                            raise ConnectionError("Subscription failed")
                        if message.get("type") in ("subscribed", "already_subscribed") and not self.ws_online:
                            self.ws_online, self.ws_note, delay = True, "", 2
                            await self.report(sink, True)
                        await self.frame(sink, message, seeded, watermarks)
                self.ws_online = False
            except Exception as exc:  # noqa: BLE001 -- retry stream independently from REST.
                self.ws_online = False
                self.ws_note = f"WebSocket · {error_text(exc)}"
                if hasattr(sink, "connection_lost"):
                    sink.connection_lost("API-SPORT")
                await self.report(sink, True)
                await asyncio.sleep(3600 if isinstance(exc, PermissionError) else delay)
                delay = min(delay * 2, 120)

    async def run(self, client: httpx.AsyncClient, sink: Sink) -> None:
        if not sink.settings.api_sport_key.get_secret_value():
            for book in self.books:
                await sink.status(book.name, "disabled", "Требуется ключ API_SPORT_KEY")
            return
        for row in await sink.store("listed_books", [b.name for b in self.books]):
            prefix = "api-sport/" if self.sport == "esports" else "api-sport/tennis/"
            number = row["external_id"][len(prefix):] if row["external_id"].startswith(prefix) else ""
            if number.isdigit():
                self.known.add((int(number), row["source"]))
                self.desired.add(int(number))
                self.stages[int(number)] = row["status"]
        if not sink.settings.api_sport_auto_poll:
            await self.report(sink, True)
            await self.stream(sink)
            return
        worker = asyncio.create_task(self.stream(sink))
        retry = 60
        try:
            while True:
                try:
                    await self.poll(client, sink)
                    retry = 60
                    await asyncio.sleep(sink.settings.api_sport_poll_s)
                except RestPause as exc:
                    self.rest_note = str(exc)
                    await self.report(sink, True)
                    await asyncio.sleep(exc.seconds)
                except Exception as exc:  # noqa: BLE001 -- an unavailable REST service must not interrupt WS.
                    self.rest_note = "REST · " + error_text(exc)
                    await self.report(sink, True)
                    await asyncio.sleep(retry_delay(exc, retry))
                    retry = min(retry * 2, 3600)
        finally:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)

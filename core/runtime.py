import asyncio
import logging
from concurrent.futures import ThreadPoolExecutor
from logging.handlers import RotatingFileHandler
from typing import Any

import httpx

from collectors.api_sport import ApiSport
from collectors.base import Collector
from collectors.betboom import BetBoom
from collectors.fonbet import Fonbet
from collectors.marathon import Marathon
from collectors.melbet import Melbet
from collectors.pari import Pari
from collectors.pinnacle import Pinnacle
from collectors.polymarket import Polymarket
from collectors.winline import Winline
from config.settings import ROOT, Settings
from core.models import SOURCES, Update, now_ms
from database.repository import Repository
from execution.engine import Engine
from notifications.telegram import Telegram


def configure_logging() -> None:
    log = logging.getLogger("scanner")
    if log.handlers:
        return
    (ROOT / "logs").mkdir(exist_ok=True)
    file = RotatingFileHandler(ROOT / "logs/scanner.log", maxBytes=3_000_000, backupCount=4, encoding="utf-8")
    file.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
    log.addHandler(file)
    log.setLevel(logging.INFO)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)


class Runtime:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="sqlite")
        self.repo: Repository
        self.tasks: list[asyncio.Task] = []
        self.engine = Engine(self)
        self.alerts = Telegram(settings, self.store)
        self.collectors: list[Collector] = [
            Polymarket(),
            ApiSport([BetBoom(), Pari(), Melbet(), Marathon(), Pinnacle()], "esports"),
            ApiSport([BetBoom(), Pari(), Melbet(), Marathon(), Pinnacle()], "tennis"),
            Fonbet(),
            Winline(),
        ]

    async def store(self, method: str, *args) -> Any:
        fn = getattr(self.repo, method)
        return await asyncio.get_running_loop().run_in_executor(self.worker, fn, *args)

    async def write(self, updates: list[Update]) -> None:
        if updates:
            snapshots = {} if self.engine.running else None
            generation = self.engine.generation
            alerts = await self.store("ingest", updates, snapshots)
            if snapshots and self.engine.running and generation == self.engine.generation:
                try:
                    self.engine.observe(snapshots)
                except (ValueError, KeyError, TypeError):
                    self.engine.trip("Некорректные данные сигнала")
                    logging.getLogger("scanner.execution").exception("Signal validation failed")
            for alert in alerts:
                self.alerts.offer(*alert)

    def connection_lost(self, name: str):
        if self.engine.running:
            self.engine.trip(f"Потеря соединения · {name}")

    async def status(self, name: str, state: str, detail: str) -> None:
        if self.engine.running and state == "error" and (name in self.engine.books or name == "polymarket"):
            self.engine.trip(f"Потеря соединения · {name}")
        previous = await self.store("status", name, state, detail)
        if previous != state:
            logging.getLogger("scanner.sources").info("%s %s %s", name, state, detail)
            if state == "error":
                self.alerts.offer("disconnect", name, f"{name} · {detail}")
            elif previous == "error" and state in ("online", "idle"):
                self.alerts.offer("recovery", name, f"{name} · соединение восстановлено · {detail}")

    async def maintain(self) -> None:
        while True:
            await self.store("expire")
            for s in await self.store("sources"):
                if s["status"] == "online" and s["updated_ms"]:
                    interval = (
                        self.settings.snapshot_s
                        if s["name"] == "polymarket"
                        else self.settings.api_sport_poll_s
                    )
                    if now_ms() - s["updated_ms"] > max(60, interval * 2) * 1000:
                        self.alerts.offer(
                            "lag", s["name"], f"{s['name']} · превышено ожидаемое время до следующего снимка"
                        )
            await asyncio.sleep(5)

    async def start(self) -> None:
        configure_logging()
        self.repo = await asyncio.get_running_loop().run_in_executor(self.worker, Repository, self.settings)
        await self.engine.setup()
        self.client = httpx.AsyncClient(
            timeout=httpx.Timeout(15, connect=8),
            limits=httpx.Limits(max_connections=12),
            headers={"User-Agent": "cs2-odds-scanner/1.0", "Accept-Encoding": "gzip"},
        )
        if self.settings.collect:
            retired = await self.store("listed_books", ["fonbet", "winline"])
            await self.store(
                "retire_book_events", ["fonbet", "winline"], [r["external_id"] for r in retired], False
            )
            self.tasks.extend(asyncio.create_task(c.run(self.client, self)) for c in self.collectors)
        else:
            for source in SOURCES:
                await self.status(source, "disabled", "Сбор отключён в настройках")
        self.tasks.append(asyncio.create_task(self.maintain()))
        if self.alerts.enabled:
            self.tasks.append(asyncio.create_task(self.alerts.run(self.client)))

    async def stop(self) -> None:
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        await self.engine.close()
        await self.client.aclose()
        await self.store("close")
        self.worker.shutdown()

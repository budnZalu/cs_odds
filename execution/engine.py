import asyncio
import logging
from contextlib import suppress

from core.models import now_ms
from execution.bookmakers.marathon import Marathon
from execution.bookmakers.melbet import Melbet
from execution.bookmakers.pari import Pari
from execution.browser_manager import BrowserManager
from execution.coordinator import coordinate
from execution.logger import Journal
from execution.polymarket_executor import MockPolymarket
from execution.state_machine import Operation, Signal

log = logging.getLogger("scanner.execution")


class Engine:
    def __init__(self, runtime):
        self.runtime = runtime
        self.browser = BrowserManager(self.trip, runtime.settings.playwright_headless)
        self.books = {cls.name: cls(self.browser) for cls in (Pari, Marathon, Melbet)}
        self.poly = MockPolymarket(self.journal)
        self.queue = asyncio.Queue(maxsize=256)
        self.running = False
        self.reason = ""
        self.active = None
        self.latest = {}
        self.seen = set()
        self.listeners = set()
        self.lock = asyncio.Lock()
        self.generation = 0

    def notify(self):
        for listener in self.listeners:
            listener.set()

    async def journal(self, method, *args):
        return await asyncio.get_running_loop().run_in_executor(
            self.runtime.worker, getattr(self.log, method), *args
        )

    async def setup(self):
        self.log = Journal(self.runtime.repo.db)
        self.reason = (await self.journal("recover"))["funds"]["halted"]
        self.worker = asyncio.create_task(self.consume())

    def trip(self, reason):
        self.running = False
        self.generation += 1
        self.reason = reason
        self.latest.clear()
        if reason:
            log.info("Simulation stopped: %s", reason)
        while not self.queue.empty():
            self.seen.discard(self.queue.get_nowait().key)
            self.queue.task_done()
        self.notify()

    async def start(self):
        async with self.lock:
            if self.running:
                return
            if self.active:
                raise RuntimeError("Дождитесь фиксации результата")
            generation = self.generation
            try:
                await self.browser.start()
            except Exception:
                self.trip("Не удалось запустить Chromium")
                log.exception("Browser startup")
                raise RuntimeError(self.reason) from None
            if self.generation != generation or not self.browser.connected:
                return
            await self.journal("set_halt", "")
            if self.generation == generation:
                self.poly.connected = True
                self.running = True
                self.reason = ""
                self.notify()

    async def stop(self, emergency=False):
        self.trip("Экстренная остановка" if emergency else "Остановлено")
        if emergency:
            async with self.lock:
                await self.journal("set_halt", self.reason)
                await self.browser.close()
                self.notify()

    async def close(self):
        self.trip("Завершение работы")
        await self.queue.join()
        self.worker.cancel()
        with suppress(asyncio.CancelledError):
            await self.worker
        await self.browser.close()

    def offer(self, signal):
        if not self.running or signal.key in self.seen:
            return False
        if self.queue.full():
            self.trip("Очередь переполнена")
            return False
        self.seen.add(signal.key)
        self.queue.put_nowait(signal)
        self.notify()
        return True

    def observe(self, snapshots):
        for market_key, rows in snapshots.items():
            current = {}
            self.latest[market_key] = current
            by_side = {r["side"]: r for r in rows}
            for row in rows:
                for pair in row["spreads"]:
                    name = pair["source"]
                    if name not in self.books or pair["stale"] or pair["percent"] <= 0:
                        continue
                    poly = row["quotes"]["polymarket"]
                    book = by_side[1 - row["side"]]["quotes"][name]
                    key = f"{row['event_id']}/{row['market']}/{row['side']}/{name}"
                    expires = min(q["observed_ms"] + q["stale_s"] * 1000 for q in (poly, book))
                    signal = Signal(
                        key=key,
                        match=f"{row['home']} / {row['away']}",
                        market=row["market"],
                        bookmaker=name,
                        team=row["outcome"],
                        opponent=pair["opponent"],
                        token=poly["token_id"] or "",
                        ask=poly["ask"],
                        odds=book["decimal"],
                        volume=poly["ask_size"],
                        fee=poly["fee_rate"],
                        exponent=poly["fee_exponent"],
                        rules_match=pair["rulesMatch"],
                        expires_ms=expires,
                    )
                    current[key] = signal
                    self.offer(signal)

    def blocked(self, signal: Signal):
        if not self.running or not self.browser.connected or not self.poly.connected:
            return self.reason or "Нет соединения"
        if signal.expires_ms <= now_ms():
            return "Котировки устарели"
        if not signal.demo:
            event, market, _, _ = signal.key.split("/")
            current = self.latest.get((int(event), int(market)), {}).get(signal.key)
            if not current or any(
                getattr(current, k) != getattr(signal, k)
                for k in ("ask", "odds", "token", "rules_match", "fee", "exponent", "volume", "opponent")
            ):
                return "Линия изменилась"
        return ""

    async def consume(self):
        while True:
            signal = await self.queue.get()
            self.active = Operation(signal=signal)
            self.notify()
            try:
                await coordinate(self, self.active)
            except Exception:
                self.trip("Ошибка записи операции")
                log.exception("Simulation suspended")
            finally:
                self.active = None
                self.queue.task_done()
                self.notify()

    async def snapshot(self):
        data = await self.journal("snapshot")
        return data | {
            "running": self.running,
            "reason": self.reason,
            "browser": self.browser.connected,
            "timings": self.browser.timings,
            "mock": self.poly.connected,
            "queued": self.queue.qsize(),
            "executors": {
                name: bool(
                    self.browser.connected
                    and name in self.browser.tabs
                    and not self.browser.tabs[name].is_closed()
                )
                for name in self.books
            },
            "active": self.active.model_dump(mode="json") if self.active else None,
        }

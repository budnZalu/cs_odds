import time

from core.models import now_ms
from execution.browser_manager import LINE, BrowserManager
from execution.state_machine import Operation


class LocalBookmaker:
    name: str

    def __init__(self, manager: BrowserManager):
        self.manager = manager

    async def prepare(self, op: Operation, balance: int):
        started = time.perf_counter()
        s = op.signal
        page = await self.manager.page(self.name)
        scenario = s.scenario if s.scenario in ("reject", "change", "suspend") else "success"
        await page.evaluate(
            "data => loadLine(data)",
            {
                "balance": balance,
                "scenario": scenario,
                "expected": {"stake": op.book_cost, "odds": s.odds},
                "match": {
                    "name": f"{self.name.upper()} · {s.match} · "
                    + (f"Карта {s.market}" if s.market else "Матч"),
                    "teams": [s.team, s.opponent],
                    "prices": [round(1 / s.ask, 3), s.odds],
                },
            },
        )
        await page.locator("#pick-0-1").click()
        await page.locator("#amount").fill(f"{op.book_cost / 100:.2f}")
        self.manager.timings["prepare_ms"] = round((time.perf_counter() - started) * 1000, 2)
        return page

    async def submit(self, op, page):
        if page.url != LINE:
            raise ConnectionError("Simulator navigated away")
        leg = op.book
        leg.sent_ms = now_ms()
        await page.locator("#confirm").click()
        result = page.locator("#result[data-state]")
        await result.wait_for()
        leg.price = float(await result.get_attribute("data-price"))
        leg.state = await result.get_attribute("data-state")
        if leg.state == "FILLED":
            stake = int(await result.get_attribute("data-stake"))
            if stake != op.book_cost or leg.price != op.signal.odds:
                raise ValueError("Unexpected coupon confirmation")
            leg.filled = stake / 100
        else:
            leg.reason = await result.inner_text()
        leg.confirmed_ms = now_ms()
        self.manager.timings["confirm_ms"] = leg.confirmed_ms - leg.sent_ms

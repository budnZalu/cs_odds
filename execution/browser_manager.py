import asyncio
import time
from contextlib import suppress
from pathlib import Path

from playwright.async_api import Error, async_playwright

from config.settings import ROOT

LINE = (ROOT / "frontend/simulator.html").as_uri()


class BrowserManager:
    def __init__(self, on_loss, headless=False, diagnostics: Path = ROOT / "logs"):
        self.on_loss = on_loss
        self.headless = headless
        self.diagnostics = diagnostics
        self.driver = self.browser = None
        self.tabs = {}
        self.timings = {}

    @property
    def connected(self):
        return bool(self.browser and self.browser.is_connected())

    async def start(self):
        if not self.driver:
            self.driver = await async_playwright().start()
        if not self.connected:
            self.tabs.clear()
            self.browser = await self.driver.chromium.launch(headless=self.headless, timeout=15000)
            self.browser.on("disconnected", self.disconnected)
        await self.page("pari")

    def disconnected(self, browser):
        if browser == self.browser:
            self.tabs.clear()
            self.on_loss("Chromium отключён")

    async def page(self, name):
        if not self.connected:
            raise ConnectionError("Chromium offline")
        page = self.tabs.get(name)
        if page and not page.is_closed() and page.url == LINE:
            return page
        started = time.perf_counter()
        page = await self.browser.new_page()

        # Only the bundled simulator and stylesheet may load in execution tabs.
        async def local_only(route):
            if route.request.url in (LINE, (ROOT / "frontend/style.css").as_uri()):
                await route.continue_()
            else:
                await route.abort()

        await page.route("**/*", local_only)
        page.set_default_timeout(4000)
        try:
            await page.goto(LINE, wait_until="load")
            await page.locator("#confirm").wait_for()
        except Error:
            await self.screenshot(page, "load")
            with suppress(Error):
                await page.close()
            raise
        self.tabs[name] = page
        self.timings["load_ms"] = round((time.perf_counter() - started) * 1000, 2)
        return page

    async def screenshot(self, page, label):
        if not page.is_closed() and page.url == LINE:
            with suppress(Error, OSError, asyncio.TimeoutError):
                self.diagnostics.mkdir(exist_ok=True, parents=True)
                await page.screenshot(
                    path=self.diagnostics / f"coupon-{label}-{time.time_ns()}.png", timeout=1500
                )

    async def close(self):
        browser, self.browser = self.browser, None
        self.tabs.clear()
        if browser:
            with suppress(Error):
                await browser.close()
        if self.driver:
            await self.driver.stop()
            self.driver = None

import asyncio
import logging
from collections.abc import Awaitable, Callable

import httpx

from collectors.base import error_text
from config.settings import Settings
from core.models import now_ms

log = logging.getLogger("scanner.telegram")


class Telegram:
    def __init__(self, settings: Settings, store: Callable[..., Awaitable]):
        self.settings = settings
        self.store = store
        self.types = {item.strip() for item in settings.alert_types.split(",")}
        self.enabled = bool(settings.telegram_token.get_secret_value() and settings.telegram_chat)
        self.queue = asyncio.Queue(maxsize=256)
        self.pending: set[str] = set()

    def offer(self, kind: str, identity: str, message: str) -> None:
        key = f"{kind}/{identity}"
        if self.enabled and kind in self.types and key not in self.pending and not self.queue.full():
            self.pending.add(key)
            self.queue.put_nowait((key, message))

    async def run(self, client: httpx.AsyncClient) -> None:
        token = self.settings.telegram_token.get_secret_value()
        while True:
            key, message = await self.queue.get()
            try:
                if not await self.store("alert_allowed", key, now_ms()):
                    continue
                for attempt in range(3):
                    try:
                        response = await client.post(
                            f"https://api.telegram.org/bot{token}/sendMessage",
                            json={"chat_id": self.settings.telegram_chat, "text": message},
                        )
                        if response.status_code == 429:
                            await asyncio.sleep(
                                max(1, response.json().get("parameters", {}).get("retry_after", 5))
                            )
                            continue
                        response.raise_for_status()
                        if response.json().get("ok"):
                            await self.store("alert_sent", key, now_ms())
                        break
                    except (httpx.HTTPError, ValueError) as exc:
                        log.warning("Telegram delivery failed: %s", error_text(exc))
                        await asyncio.sleep(2**attempt)
            finally:
                self.pending.discard(key)
                self.queue.task_done()

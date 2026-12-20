import logging
from typing import Protocol

import httpx

from config.settings import Settings
from core.models import Update

log = logging.getLogger("scanner.collectors")


class Sink(Protocol):
    settings: Settings

    async def write(self, updates: list[Update]) -> None: ...
    async def status(self, name: str, state: str, detail: str, *, sport: str | None = None) -> None: ...
    async def store(self, method: str, *args): ...


class Collector(Protocol):
    async def run(self, client: httpx.AsyncClient, sink: Sink) -> None: ...


class Disabled:
    def __init__(self, name: str, reason: str) -> None:
        self.name = name
        self.reason = reason

    async def run(self, client: httpx.AsyncClient, sink: Sink) -> None:
        await sink.status(self.name, "disabled", self.reason)


def error_text(exc: Exception) -> str:
    # Provider and Telegram URLs may contain credentials.
    if isinstance(exc, httpx.HTTPStatusError):
        return f"HTTP {exc.response.status_code}"
    return type(exc).__name__


def retry_delay(exc: Exception, base: float) -> float:
    if isinstance(exc, httpx.HTTPStatusError):
        after = exc.response.headers.get("Retry-After", "")
        if after.isdecimal():
            return max(base, float(after))
        if exc.response.status_code in (401, 403, 451):
            return max(base, 3600)
    return base

import csv
import json
import math
import sqlite3
from contextlib import asynccontextmanager
from io import StringIO
from typing import Literal

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from config.settings import ROOT, Settings
from core.runtime import Runtime
from database.quota import REFRESH_COST
from execution.routes import router as automation


class Decision(BaseModel):
    approve: bool


class SportRefresh(BaseModel):
    # Reject old tabs that still advertise a single request.
    scope: Literal["all"]


def create_app(settings: Settings | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        runtime = Runtime(settings or Settings.load())
        await runtime.start()
        app.state.runtime = runtime
        try:
            yield
        finally:
            await runtime.stop()

    app = FastAPI(title="CS2 Odds Scanner", version="1.0", lifespan=lifespan)
    app.include_router(automation)
    app.mount("/static", StaticFiles(directory=ROOT / "frontend"), name="static")

    @app.get("/", include_in_schema=False)
    async def home():
        return FileResponse(ROOT / "frontend/index.html")

    @app.get("/api/board")
    async def board(request: Request):
        data = await request.app.state.runtime.store("board")
        for row in data["rows"]:
            for q in row["quotes"].values():
                q.pop("terms", None)
        return data

    @app.post("/api/api-sport/refresh")
    async def refresh_sport(request: Request, body: SportRefresh):
        origin = request.headers.get("origin")
        if origin and origin != str(request.base_url).rstrip("/"):
            raise HTTPException(403, "Требуется локальная страница сканера")
        runtime = request.app.state.runtime
        if not runtime.settings.collect or not runtime.settings.api_sport_key.get_secret_value():
            raise HTTPException(409, "Проверьте COLLECT и API_SPORT_KEY в .env")
        if any(feed.rest_lock.locked() for feed in runtime.api_sport.values()):
            raise HTTPException(409, "Обновление уже выполняется. Новый запрос не отправлен.")
        results, wait_ms = await runtime.refresh_sports()
        if wait_ms:
            raise HTTPException(
                429, f"Для обновления нужны {REFRESH_COST} доступных запроса. Запросы не отправлены.",
                headers={"Retry-After": str(math.ceil(wait_ms / 1000))},
            )
        return {"results": results, "quota": await runtime.store("api_sport_quota")}

    @app.get("/api/archive")
    async def archive(
        request: Request,
        offset: int = Query(0, ge=0),
        limit: int = Query(50, ge=1, le=200),
        q: str = Query("", max_length=150),
    ):
        return await request.app.state.runtime.store("archive", offset, limit, q)

    @app.get("/api/events/{event_id}")
    async def event(event_id: int, request: Request):
        data = await request.app.state.runtime.store("event", event_id)
        if not data:
            raise HTTPException(404, "Матч не найден")
        return data

    @app.get("/api/orderbook/{token_id}")
    async def orderbook(token_id: str, request: Request, at_ms: int | None = None):
        book = await request.app.state.runtime.store("orderbook", token_id, at_ms)
        if book is None:
            raise HTTPException(404, "Снимок не найден")
        return book

    @app.post("/api/reviews/{review_id}")
    async def review(request: Request, review_id: int, decision: Decision):
        origin = request.headers.get("origin")
        if origin and origin != str(request.base_url).rstrip("/"):
            raise HTTPException(403, "Требуется локальная страница сканера")
        try:
            await request.app.state.runtime.store("review", review_id, decision.approve)
        except KeyError:
            raise HTTPException(404, "Кандидат уже обработан или отсутствует")
        except sqlite3.IntegrityError:
            raise HTTPException(409, "Источник уже связан с этим матчем")
        return {"ok": True}

    @app.get("/api/export")
    async def export(request: Request, format: Literal["csv", "json"] = "csv", event_id: int | None = None):
        runtime = request.app.state.runtime
        ceiling = await runtime.store("high_water")
        fields = [
            "id",
            "event_id",
            "home",
            "away",
            "tournament",
            "start_ms",
            "outcome",
            "source",
            "source_event_id",
            "market_id",
            "market",
            "side",
            "token_id",
            "received_ms",
            "source_ms",
            "provider_ms",
            "book_received_ms",
            "trade_source_ms",
            "trade_received_ms",
            "active",
            "decimal",
            "bid",
            "ask",
            "last",
            "ask_size",
            "revision_id",
            "rule_id",
            "fee_rate",
            "fee_exponent",
            "liquidity",
            "volume",
        ]

        async def chunks():
            cursor = 0
            if format == "json":
                yield "["
            else:
                yield "\ufeff" + ",".join(fields) + "\r\n"
            while batch := await runtime.store("export_page", event_id, cursor, 1000, False, ceiling):
                if format == "json":
                    yield ("," if cursor else "") + ",".join(json.dumps(r, ensure_ascii=False) for r in batch)
                else:
                    out = StringIO()
                    writer = csv.DictWriter(out, fields, extrasaction="ignore")
                    for row in batch:
                        writer.writerow(
                            {
                                key: (
                                    "'" + value
                                    if isinstance(value, str)
                                    and value.startswith(("=", "+", "-", "@", "\t", "\r"))
                                    else value
                                )
                                for key, value in row.items()
                            }
                        )
                    yield out.getvalue()
                cursor = batch[-1]["id"]
            if format == "json":
                yield "]"

        return StreamingResponse(
            chunks(),
            media_type="application/json" if format == "json" else "text/csv",
            headers={"Content-Disposition": f'attachment; filename="cs2-odds.{format}"'},
        )

    return app

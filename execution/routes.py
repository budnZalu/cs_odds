import asyncio
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request, WebSocket, WebSocketDisconnect
from pydantic import BaseModel

from execution.simulator import example
from execution.state_machine import Book, Scenario

router = APIRouter(prefix="/api/automation")


class Demo(BaseModel):
    bookmaker: Book
    scenario: Scenario
    request_id: UUID


def engine_for(request: Request):
    if request.headers.get("origin", str(request.base_url).rstrip("/")) != str(request.base_url).rstrip("/"):
        raise HTTPException(403, "Требуется локальная панель")
    return request.app.state.runtime.engine


@router.get("")
async def status(request: Request):
    return await engine_for(request).snapshot()


@router.post("/demo")
async def demo(request: Request, body: Demo):
    engine = engine_for(request)
    if not engine.offer(example(body.bookmaker, body.scenario, str(body.request_id))):
        raise HTTPException(409, "Симуляция остановлена или сигнал уже принят")
    return {"queued": True}


@router.post("/{command}")
async def control(request: Request, command: str):
    engine = engine_for(request)
    if command == "start":
        try:
            await engine.start()
        except RuntimeError as exc:
            raise HTTPException(409, str(exc)) from None
    elif command in ("stop", "emergency"):
        await engine.stop(command == "emergency")
    else:
        raise HTTPException(404)
    return await engine.snapshot()


@router.websocket("/events")
async def events(ws: WebSocket):
    if ws.headers.get("origin") not in (
        None,
        f"http://{ws.headers['host']}",
        f"https://{ws.headers['host']}",
    ):
        await ws.close(code=1008)
        return
    await ws.accept()
    engine = ws.app.state.runtime.engine
    wake = asyncio.Event()
    engine.listeners.add(wake)
    disconnected = asyncio.create_task(ws.receive())
    try:
        while not disconnected.done():
            wake.clear()
            await ws.send_json(await engine.snapshot())
            changed = asyncio.create_task(wake.wait())
            try:
                done, _ = await asyncio.wait(
                    [changed, disconnected], timeout=15, return_when=asyncio.FIRST_COMPLETED
                )
                if not done:
                    await ws.send_json({"heartbeat": True})
            finally:
                changed.cancel()
    except (WebSocketDisconnect, OSError):
        pass
    finally:
        disconnected.cancel()
        engine.listeners.discard(wake)

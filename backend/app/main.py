import asyncio
import anyio
from contextlib import asynccontextmanager, suppress
import os
import time

from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse, Response
from prometheus_client import CONTENT_TYPE_LATEST
from sqlalchemy import text
from .db import SessionLocal
from .auth import COOKIE_NAME, read_session, _serializer
from .api import auth, trips, items, calendar
from .services.broadcast import Hub
from .services.events import read_events
from .observability import Instrumentation, REPLAYED, configure_logging, metrics_bytes


@asynccontextmanager
async def lifespan(app):
    _serializer()  # Fail startup for missing/placeholder session secrets.
    configure_logging()
    factory = getattr(app.state, "session_factory", SessionLocal)
    app.state.hub = Hub(factory)
    await app.state.hub.start()
    yield
    await app.state.hub.stop()


app = FastAPI(title="TripSync API", version="0.2.0", lifespan=lifespan)
app.add_middleware(Instrumentation)


@app.middleware("http")
async def origin_guard(request: Request, call_next):
    if request.method not in ("GET", "HEAD", "OPTIONS"):
        origin = request.headers.get("origin")
        if origin and origin != os.getenv("APP_ORIGIN", "http://localhost:5173"):
            return JSONResponse({"detail": "Origin not allowed"}, status_code=403)
    return await call_next(request)


app.include_router(auth.router)
app.include_router(trips.router)
app.include_router(items.router)
app.include_router(calendar.router)


@app.get("/health")
def health():
    return {"ok": True}


@app.get("/ready")
async def ready(request: Request):
    hub = request.app.state.hub

    def check_db():
        with hub.factory() as db:
            db.execute(text("SELECT 1"))

    try:
        await asyncio.to_thread(check_db)
        if hub.async_redis:
            await asyncio.wait_for(hub.async_redis.ping(), timeout=2)
            if not hub.subscribed.is_set():
                raise RuntimeError("Subscriber unavailable")
    except Exception:
        return JSONResponse({"ok": False}, status_code=503)
    return {"ok": True, "transport": "redis" if hub.redis else "local"}


@app.get("/metrics", include_in_schema=False)
def metrics():
    return Response(metrics_bytes(), headers={"Content-Type": CONTENT_TYPE_LATEST})


@app.websocket("/ws/trips/{trip_id}")
async def ws_trip(ws: WebSocket, trip_id: int):
    if ws.headers.get("origin") != os.getenv("APP_ORIGIN", "http://localhost:5173"):
        await ws.close(code=1008)
        return
    token = ws.cookies.get(COOKIE_NAME, "")
    info = read_session(token)
    if not info:
        await ws.close(code=1008)
        return
    try:
        after = int(ws.query_params["after"]) if "after" in ws.query_params else None
        if after is not None and after < 0:
            raise ValueError()
    except ValueError:
        await ws.close(code=1008)
        return
    hub = ws.app.state.hub
    # Register BEFORE reading the durable head so replay/live handoff has no gap.
    queue = hub.join(trip_id)
    cursor = after

    async def catch_up(shared=False):
        nonlocal cursor
        if not read_session(token):
            await ws.close(code=1008)
            return False
        result = (
            await hub.reconcile(trip_id, info["uid"], cursor)
            if shared
            else await asyncio.to_thread(read_events, hub.factory, trip_id, info["uid"], cursor)
        )
        if result is None:
            await ws.close(code=1008)
            return False
        if result["reset"]:
            await asyncio.wait_for(
                ws.send_json({"type": "resync.required", "sequence": result["head"], "trip_id": trip_id}), timeout=5
            )
        else:
            for event in result["events"]:
                await asyncio.wait_for(ws.send_json(event), timeout=5)
                REPLAYED.inc()
        cursor = result["head"]
        return True

    async def receive():
        # Observe disconnect even when there are no mutations; accept small pings.
        while True:
            message = await ws.receive_text()
            if len(message) > 1024:
                await ws.close(code=1009)
                return

    receiver = None
    try:
        initial = await asyncio.to_thread(read_events, hub.factory, trip_id, info["uid"], cursor)
        if initial is None:
            await ws.close(code=1008)
            return
        await ws.accept()
        if not await catch_up():
            return
        await ws.send_json({"type": "ready", "sequence": cursor, "trip_id": trip_id})
        receiver = asyncio.create_task(receive())
        interval = float(os.getenv("WS_RECONCILE_SECONDS", "5"))
        next_check = time.monotonic() + interval
        while not receiver.done():
            if not read_session(token):
                await ws.close(code=1008)
                return
            timeout = max(0, next_check - time.monotonic())
            waiter = asyncio.create_task(queue.get())
            done, _ = await asyncio.wait([waiter, receiver], timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
            if waiter not in done:
                waiter.cancel()
                await asyncio.gather(waiter, return_exceptions=True)
            if receiver in done:
                break
            if not read_session(token):
                await ws.close(code=1008)
                return
            if time.monotonic() >= next_check:
                if not await catch_up(shared=True):
                    return
                next_check = time.monotonic() + interval
            if waiter in done:
                event = waiter.result()
                if event["type"] == "overflow":
                    await ws.close(code=1013)
                    return
                if event["sequence"] <= cursor:
                    continue
                if event["sequence"] != cursor + 1:
                    if not await catch_up():
                        return
                else:
                    await asyncio.wait_for(ws.send_json(event), timeout=5)
                    cursor = event["sequence"]
    except (WebSocketDisconnect, asyncio.TimeoutError, asyncio.CancelledError):
        pass
    finally:
        hub.leave(trip_id, queue)
        with anyio.CancelScope(shield=True):
            if receiver:
                receiver.cancel()
                await asyncio.gather(receiver, return_exceptions=True)
            if "waiter" in locals():
                waiter.cancel()
                await asyncio.gather(waiter, return_exceptions=True)

"""Transactional outbox relay + Redis Pub/Sub + bounded per-socket queues."""

import asyncio
from collections import defaultdict
from contextlib import suppress
from datetime import timezone
import json
import logging
import os
import time

from redis import Redis
from redis.asyncio import Redis as AsyncRedis
from sqlalchemy import select
from ..models import TripEvent, utcnow
from .events import read_stream
from ..observability import BUS_ERRORS, EVENTS, OUTBOX_AGE, OVERFLOW, SOCKETS

log = logging.getLogger("tripsync.bus")
CHANNEL = os.getenv("REDIS_CHANNEL", "tripsync:events:v1")


class Hub:
    def __init__(self, factory):
        self.factory = factory
        self.clients = defaultdict(set)
        self.tasks = []
        self.overflowed = set()
        self.snapshots = {}
        self.url = os.getenv("REDIS_URL", "")
        self.redis = Redis.from_url(self.url, socket_timeout=1, socket_connect_timeout=1) if self.url else None
        self.async_redis = AsyncRedis.from_url(self.url, socket_connect_timeout=1) if self.url else None
        self.subscribed = asyncio.Event()

    async def start(self):
        if self.async_redis:
            self.tasks.append(asyncio.create_task(self.listen()))
        else:
            self.subscribed.set()
        self.tasks.append(asyncio.create_task(self.relay()))

    async def stop(self):
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        if self.async_redis:
            await self.async_redis.aclose()
        if self.redis:
            self.redis.close()

    def join(self, trip_id):
        queue = asyncio.Queue(maxsize=int(os.getenv("WS_QUEUE_SIZE", "128")))
        self.clients[trip_id].add(queue)
        SOCKETS.inc()
        return queue

    def leave(self, trip_id, queue):
        self.clients[trip_id].discard(queue)
        self.overflowed.discard(queue)
        if not self.clients[trip_id]:
            del self.clients[trip_id]
            self.snapshots.pop(trip_id, None)
        SOCKETS.dec()

    async def reconcile(self, trip_id, user_id, cursor):
        # Coalesce concurrent periodic checks for the SAME trip, including sockets
        # owned by different members. Authentication is still checked per socket.
        # The 100ms cache is only used for repair; initial/gap replay stays fresh.
        entry = self.snapshots.get(trip_id)
        if entry is None or (entry[1].done() and time.monotonic() - entry[0] > 0.1):
            task = asyncio.create_task(asyncio.to_thread(read_stream, self.factory, trip_id))
            entry = (time.monotonic(), task)
            self.snapshots[trip_id] = entry
        result = await asyncio.shield(entry[1])
        if result is None or user_id not in result["members"]:
            return None
        head = result["head"]
        # A recent live event may be ahead of a cached reconciliation snapshot.
        # Never rewind the client's cursor or manufacture a reset in that case.
        if cursor > head:
            return {"head": cursor, "events": [], "reset": False}
        events = [event for event in result["events"] if event["sequence"] > cursor]
        reset = len(events) != head - cursor
        return {"head": head, "events": [] if reset else events, "reset": reset}

    def deliver(self, payload):
        for queue in tuple(self.clients.get(payload["trip_id"], ())):
            if queue in self.overflowed:
                continue
            if queue.full():
                self.overflowed.add(queue)
                while not queue.empty():
                    queue.get_nowait()
                queue.put_nowait({"type": "overflow"})
                OVERFLOW.inc()
            else:
                queue.put_nowait(payload)

    def publish_batch(self):
        payloads = []
        with self.factory() as db:
            events = db.scalars(
                select(TripEvent)
                .where(TripEvent.published_at.is_(None))
                .order_by(TripEvent.created_at, TripEvent.trip_id, TripEvent.sequence)
                .limit(100)
                .with_for_update(skip_locked=True)
            ).all()
            for event in events:
                if self.redis:
                    self.redis.publish(CHANNEL, json.dumps(event.payload))
                payloads.append(event.payload)
                event.published_at = utcnow()
                created = (
                    event.created_at.replace(tzinfo=timezone.utc)
                    if event.created_at.tzinfo is None
                    else event.created_at
                )
                OUTBOX_AGE.observe((event.published_at - created).total_seconds())
                EVENTS.inc()
            # A crash between publish and commit produces duplicates, handled by cursor.
            db.commit()
        return payloads

    async def relay(self):
        while True:
            try:
                payloads = await asyncio.to_thread(self.publish_batch)
                if not self.redis:
                    for payload in payloads:
                        self.deliver(payload)
                await asyncio.sleep(float(os.getenv("OUTBOX_POLL_SECONDS", ".025")))
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                BUS_ERRORS.labels("publish").inc()
                log.warning("outbox_retry", extra={"fields": {"error_type": type(exc).__name__}})
                await asyncio.sleep(1)

    async def listen(self):
        while True:
            try:
                async with self.async_redis.pubsub() as pubsub:
                    await pubsub.subscribe(CHANNEL)
                    async for message in pubsub.listen():
                        if message["type"] == "subscribe":
                            self.subscribed.set()
                        elif message["type"] == "message":
                            self.deliver(json.loads(message["data"]))
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.subscribed.clear()
                BUS_ERRORS.labels("subscribe").inc()
                log.warning("subscription_retry", extra={"fields": {"error_type": type(exc).__name__}})
                await asyncio.sleep(1)

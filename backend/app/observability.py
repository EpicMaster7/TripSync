import json
import logging
import os
import time
import uuid
from prometheus_client import Counter, Gauge, Histogram, CollectorRegistry, generate_latest, multiprocess

HTTP_DURATION = Histogram("tripsync_http_seconds", "HTTP request duration", ["method", "route", "status"])
SOCKETS = Gauge("tripsync_websocket_connections", "Current WebSocket connections", multiprocess_mode="livesum")
CONFLICTS = Counter("tripsync_conflicts_total", "Rejected stale item writes")
IDEMPOTENT_REPLAYS = Counter("tripsync_idempotent_replays_total", "Successful deduplicated retries")
EVENTS = Counter("tripsync_events_published_total", "Outbox publications (may include duplicates)")
REPLAYED = Counter("tripsync_events_replayed_total", "Events delivered from durable replay")
OVERFLOW = Counter("tripsync_websocket_overflows_total", "Slow consumers disconnected for bounded memory")
OUTBOX_AGE = Histogram(
    "tripsync_outbox_seconds",
    "Time from event creation to publication",
    buckets=(0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 5, 30),
)
BUS_ERRORS = Counter("tripsync_bus_errors_total", "Redis transport failures", ["operation"])


class JsonFormatter(logging.Formatter):
    def format(self, record):
        payload = {"level": record.levelname, "logger": record.name, "message": record.getMessage(), "pid": os.getpid()}
        payload.update(getattr(record, "fields", {}))
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload)


def configure_logging():
    handler = logging.StreamHandler()
    handler.setFormatter(JsonFormatter())
    logger = logging.getLogger("tripsync")
    logger.handlers = [handler]
    logger.setLevel(os.getenv("LOG_LEVEL", "INFO"))
    logger.propagate = False


def metrics_bytes():
    if os.getenv("PROMETHEUS_MULTIPROC_DIR"):
        registry = CollectorRegistry()
        multiprocess.MultiProcessCollector(registry)
        return generate_latest(registry)
    return generate_latest()


class Instrumentation:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        start, status, request_id = time.perf_counter(), 500, uuid.uuid4().hex

        async def wrapped_send(message):
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                message["headers"] += [(b"x-request-id", request_id.encode())]
            await send(message)

        try:
            await self.app(scope, receive, wrapped_send)
        finally:
            elapsed = time.perf_counter() - start
            # Templates prevent cardinality explosion and keep invitation secrets out of logs.
            route = getattr(scope.get("route"), "path", "unmatched")
            HTTP_DURATION.labels(scope["method"], route, str(status)).observe(elapsed)
            logging.getLogger("tripsync.http").info(
                "request",
                extra={
                    "fields": {
                        "request_id": request_id,
                        "method": scope["method"],
                        "route": route,
                        "status": status,
                        "duration_ms": round(elapsed * 1000, 3),
                    }
                },
            )

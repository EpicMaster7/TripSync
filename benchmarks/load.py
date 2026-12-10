"""Open-loop HTTP writes + authenticated WS fanout; all clocks on load generator.

Usage: python benchmarks/load.py --urls http://localhost:8001,http://localhost:8002
Reports attempted/established sockets, achieved write/delivery throughput, delivery
loss, duplicate events, p50/p95/p99, and concurrent same-version write correctness.
No maximum-capacity claim is inferred from a single operating point.
"""

import argparse
import asyncio
from contextlib import AsyncExitStack
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import platform
import time
import uuid

import httpx
from websockets.asyncio.client import connect

ORIGIN = "http://localhost:5173"
ITEM = {
    "title": "Bench",
    "starts_at": "2026-11-01T16:00:00Z",
    "ends_at": "2026-11-01T17:00:00Z",
}


def percentiles(samples):
    values = sorted(samples)

    def at(q):
        return (
            round(values[max(0, math.ceil(q * len(values)) - 1)], 3) if values else None
        )

    return {"p50": at(0.50), "p95": at(0.95), "p99": at(0.99)}


async def run(args):
    urls = args.urls.split(",")
    limits = httpx.Limits(max_connections=100, max_keepalive_connections=30)
    async with AsyncExitStack() as stack:
        clients = [
            await stack.enter_async_context(
                httpx.AsyncClient(base_url=url, timeout=10, limits=limits)
            )
            for url in urls
        ]
        a = clients[0]
        registration = await a.post(
            "/auth/register",
            json={
                "name": "Load test",
                "email": f"{uuid.uuid4().hex}@example.test",
                "password": "local-benchmark-password",
            },
        )
        registration.raise_for_status()
        csrf = (await a.get("/me")).json()["csrf_token"]
        for client in clients:
            client.cookies.update(a.cookies)
            client.headers["X-CSRF-Token"] = csrf
        response = await a.post(
            "/trips",
            json={
                "name": "Benchmark",
                "destination": "Seattle",
                "timezone": "UTC",
                "start_date": "2026-11-01",
                "end_date": "2026-11-05",
            },
        )
        response.raise_for_status()
        tid = response.json()["id"]
        path = f"/trips/{tid}/items"
        socket_errors = []
        sockets = []

        async def open_socket(index):
            try:
                ws = await connect(
                    urls[index % len(urls)]
                    .replace("http:", "ws:")
                    .replace("https:", "wss:")
                    + f"/ws/trips/{tid}",
                    origin=ORIGIN,
                    additional_headers={
                        "Cookie": f"tripsync_session={a.cookies.get('tripsync_session')}"
                    },
                    open_timeout=10,
                    max_queue=2048,
                    close_timeout=2,
                )
                if not args.baseline:
                    ready = json.loads(await asyncio.wait_for(ws.recv(), 10))
                    if ready["type"] != "ready":
                        raise RuntimeError("Missing ready event")
                sockets.append(ws)
                return ws
            except Exception as exc:
                socket_errors.append(type(exc).__name__)
                return None

        connected = await asyncio.gather(
            *(open_socket(i) for i in range(args.connections))
        )
        starts, seen, latencies = {}, {}, []
        duplicates = 0
        read_errors = []

        async def reader(index, ws):
            nonlocal duplicates
            try:
                async for message in ws:
                    event = json.loads(message)
                    title = event.get("fields", {}).get("title")
                    if event.get("type") != "item.created" or title not in starts:
                        continue
                    key = (index, title)
                    if key in seen:
                        duplicates += 1
                    else:
                        elapsed = (time.perf_counter() - starts[title]) * 1000
                        seen[key] = elapsed
                        latencies.append(elapsed)
            except Exception as exc:
                read_errors.append(type(exc).__name__)

        readers = [
            asyncio.create_task(reader(i, ws)) for i, ws in enumerate(connected) if ws
        ]
        # Warm up requests before the timed window (events intentionally untracked).
        for i in range(5):
            (
                await clients[i % len(clients)].post(
                    path, json={**ITEM, "title": f"Warmup {i}"}
                )
            ).raise_for_status()
        await asyncio.sleep(0.25)
        http_latencies = []
        failures = []
        success = []
        schedule_lag = []
        begin = time.perf_counter()
        count = round(args.duration * args.rate)

        async def write(index, target):
            await asyncio.sleep(max(0, target - time.perf_counter()))
            started = time.perf_counter()
            schedule_lag.append((started - target) * 1000)
            title = f"Load-{index}"
            starts[title] = started
            try:
                response = await clients[index % len(clients)].post(
                    path,
                    json={**ITEM, "title": title},
                    headers={"Idempotency-Key": str(uuid.uuid4())},
                )
                http_latencies.append((time.perf_counter() - started) * 1000)
                if response.status_code != 201:
                    failures.append(str(response.status_code))
                else:
                    success.append(title)
            except Exception as exc:
                failures.append(type(exc).__name__)

        await asyncio.gather(*(write(i, begin + i / args.rate) for i in range(count)))
        await asyncio.sleep(max(0, begin + args.duration - time.perf_counter()))
        write_elapsed = time.perf_counter() - begin
        # Fixed drain interval also exposes permanently missing cross-worker messages.
        await asyncio.sleep(args.drain)
        ended = time.perf_counter()
        for task in readers:
            task.cancel()
        await asyncio.gather(*readers, return_exceptions=True)
        established = len(sockets)
        expected = len(success) * established
        success_set = set(success)
        valid = [
            latency for (_, title), latency in seen.items() if title in success_set
        ]
        ontime = sum(value <= args.drain * 1000 for value in valid)
        await asyncio.gather(*(ws.close() for ws in sockets), return_exceptions=True)
        # Independent race after the timed fanout workload; each round must have one winner.
        races = []
        for round_ in range(args.conflict_rounds):
            item_response = await a.post(path, json=ITEM)
            item_response.raise_for_status()
            item = item_response.json()
            results = await asyncio.gather(
                *[
                    clients[i % len(clients)].patch(
                        f"{path}/{item['id']}",
                        json={"version": 1, "title": f"Race-{round_}-{i}"},
                        headers={"Idempotency-Key": str(uuid.uuid4())},
                    )
                    for i in range(args.writers)
                ]
            )
            winners = [r.json() for r in results if r.status_code == 200]
            current = next(
                row for row in (await a.get(path)).json() if row["id"] == item["id"]
            )
            correct = (
                len(winners) == 1
                and sum(r.status_code == 409 for r in results) == args.writers - 1
                and current["version"] == 2
                and current["title"] == winners[0]["title"]
            )
            races.append(
                {
                    "writers": args.writers,
                    "winners": len(winners),
                    "conflicts": sum(r.status_code == 409 for r in results),
                    "correct": correct,
                }
            )
        return {
            "label": args.label,
            "timestamp_utc": datetime.now(timezone.utc).isoformat(),
            "environment": {
                "platform": platform.platform(),
                "python": platform.python_version(),
                "workers": len(urls),
            },
            "configuration": {
                "connections": args.connections,
                "authenticated_users": 1,
                "duration_s": args.duration,
                "offered_writes_per_s": args.rate,
                "drain_s": args.drain,
            },
            "connections": {
                "attempted": args.connections,
                "established": established,
                "failed": len(socket_errors),
                "errors": socket_errors,
            },
            "writes": {
                "attempted": count,
                "successful": len(success),
                "errors": failures,
                "error_rate": len(failures) / count,
                "elapsed_s": round(write_elapsed, 3),
                "throughput_per_s": round(len(success) / write_elapsed, 3),
                "latency_ms": percentiles(http_latencies),
            },
            "delivery": {
                "expected": expected,
                "received_unique": len(valid),
                "within_deadline": ontime,
                "missing": expected - len(valid),
                "error_rate": (expected - ontime) / expected if expected else None,
                "duplicates": duplicates,
                "read_errors": read_errors,
                "latency_ms": percentiles(valid),
                "throughput_per_s": round(ontime / write_elapsed, 3),
                "observed_window_s": round(ended - begin, 3),
            },
            "generator_schedule_lag_ms": percentiles(schedule_lag),
            "conflict_rounds": races,
            "conflict_correctness": all(r["correct"] for r in races),
            "notes": [
                "Latency is request-start to WebSocket receipt, delivered samples only.",
                "Loopback on one host; no TLS, WAN, browser rendering, or capacity ceiling measurement.",
                "Delivery error rate includes missing messages and messages over the drain deadline; HTTP 409 race responses are expected.",
            ],
        }


def parser():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--urls", default="http://localhost:8001,http://localhost:8002")
    p.add_argument("--connections", type=int, default=200)
    p.add_argument("--duration", type=float, default=20)
    p.add_argument("--rate", type=float, default=20)
    p.add_argument("--drain", type=float, default=3)
    p.add_argument("--writers", type=int, default=20)
    p.add_argument("--conflict-rounds", type=int, default=5)
    p.add_argument("--baseline", action="store_true")
    p.add_argument("--label", default="improved")
    p.add_argument("--output", type=Path, default=Path("benchmarks/results/local.json"))
    return p


if __name__ == "__main__":
    args = parser().parse_args()
    if (
        min(
            args.connections,
            args.duration,
            args.rate,
            args.drain,
            args.writers,
            args.conflict_rounds,
        )
        <= 0
    ):
        raise SystemExit("Workload parameters must be positive")
    report = asyncio.run(run(args))
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps(report, indent=2))
    if not report["conflict_correctness"] or (
        not args.baseline
        and (
            report["connections"]["failed"]
            or report["writes"]["error_rate"]
            or report["delivery"]["error_rate"]
            or report["delivery"]["read_errors"]
        )
    ):
        raise SystemExit(1)

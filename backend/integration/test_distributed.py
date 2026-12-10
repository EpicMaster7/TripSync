import asyncio
from contextlib import asynccontextmanager
import json
import os
import subprocess
import sys
import uuid

import httpx
import pytest
from sqlalchemy import create_engine, text
from websockets.asyncio.client import connect
from websockets.exceptions import InvalidStatus, ConnectionClosed

pytestmark = pytest.mark.asyncio
ORIGIN = "http://localhost:5173"
ITEM = {"title": "Coffee", "starts_at": "2026-11-01T16:00:00Z", "ends_at": "2026-11-01T17:00:00Z"}


@asynccontextmanager
async def account(cluster):
    async with (
        httpx.AsyncClient(base_url=cluster["urls"][0], timeout=15) as a,
        httpx.AsyncClient(base_url=cluster["urls"][1], timeout=15) as b,
    ):
        response = await a.post(
            "/auth/register",
            json={
                "name": "Integration",
                "email": f"{uuid.uuid4().hex}@example.test",
                "password": "integration-password",
            },
        )
        assert response.status_code == 201, response.text
        csrf = (await a.get("/me")).json()["csrf_token"]
        for client in (a, b):
            client.cookies.update(a.cookies)
            client.headers["X-CSRF-Token"] = csrf
        trip = (
            await a.post(
                "/trips",
                json={
                    "name": "Integration",
                    "destination": "Seattle",
                    "timezone": "UTC",
                    "start_date": "2026-11-01",
                    "end_date": "2026-11-05",
                },
            )
        ).json()
        yield a, b, trip["id"]


def socket(cluster, client, tid, worker=1, after=None, **kwargs):
    url = cluster["urls"][worker].replace("http:", "ws:") + f"/ws/trips/{tid}"
    if after is not None:
        url += f"?after={after}"
    return connect(
        url,
        origin=ORIGIN,
        additional_headers={"Cookie": f"tripsync_session={client.cookies.get('tripsync_session')}"},
        **kwargs,
    )


async def receive(ws):
    return json.loads(await asyncio.wait_for(ws.recv(), 5))


async def test_cross_worker_ordered_delivery_replay_and_no_echo_duplicates(cluster):
    async with account(cluster) as (a, b, tid):
        async with socket(cluster, b, tid) as ws:
            assert (await receive(ws))["type"] == "ready"
            item = (await a.post(f"/trips/{tid}/items", json=ITEM)).json()
            event = await receive(ws)
            assert (event["type"], event["sequence"], event["fields"]["title"]) == ("item.created", 1, "Coffee")
        for version in range(1, 4):
            response = await a.patch(
                f"/trips/{tid}/items/{item['id']}", json={"version": version, "title": f"Edit {version}"}
            )
            assert response.status_code == 200
        async with socket(cluster, b, tid, after=1) as ws:
            events = [await receive(ws) for _ in range(3)]
            assert [e["sequence"] for e in events] == [2, 3, 4]
            assert [e["version"] for e in events] == [2, 3, 4]
            assert (await receive(ws))["type"] == "ready"
            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(ws.recv(), 0.4)


async def test_conflicting_writers_exactly_one_winner(cluster):
    async with account(cluster) as (a, b, tid):
        item = (await a.post(f"/trips/{tid}/items", json=ITEM)).json()
        responses = await asyncio.gather(
            *[
                (a if i % 2 else b).patch(
                    f"/trips/{tid}/items/{item['id']}",
                    json={"version": 1, "title": f"Writer {i}"},
                    headers={"Idempotency-Key": str(uuid.uuid4())},
                )
                for i in range(20)
            ]
        )
        assert sum(r.status_code == 200 for r in responses) == 1
        assert sum(r.status_code == 409 for r in responses) == 19
        winner = next(r.json() for r in responses if r.status_code == 200)
        current = (await a.get(f"/trips/{tid}/items")).json()[0]
        assert current == winner and current["version"] == 2
        engine = create_engine(cluster["database"])
        with engine.connect() as db:
            assert db.scalar(text("SELECT count(*) FROM trip_events WHERE trip_id=:id"), {"id": tid}) == 2
        engine.dispose()


async def test_concurrent_idempotent_create_update_delete_and_key_mismatch(cluster):
    async with account(cluster) as (a, b, tid):
        key = str(uuid.uuid4())
        responses = await asyncio.gather(
            *[
                (a if i % 2 else b).post(f"/trips/{tid}/items", json=ITEM, headers={"Idempotency-Key": key})
                for i in range(12)
            ]
        )
        assert all(r.status_code == 201 for r in responses)
        assert len({r.json()["id"] for r in responses}) == 1
        assert sum(r.headers["Idempotency-Replayed"] == "false" for r in responses) == 1
        item = responses[0].json()
        assert (
            await b.post(f"/trips/{tid}/items", json={**ITEM, "title": "Different"}, headers={"Idempotency-Key": key})
        ).status_code == 409
        path = f"/trips/{tid}/items/{item['id']}"
        patch_key = str(uuid.uuid4())
        first = await a.patch(path, json={"version": 1, "title": "Tea"}, headers={"Idempotency-Key": patch_key})
        retry = await b.patch(path, json={"version": 1, "title": "Tea"}, headers={"Idempotency-Key": patch_key})
        assert first.json() == retry.json() and retry.headers["Idempotency-Replayed"] == "true"
        delete_key = str(uuid.uuid4())
        for client in (a, b):
            assert (
                await client.delete(path + "?version=2", headers={"Idempotency-Key": delete_key})
            ).status_code == 204
        engine = create_engine(cluster["database"])
        with engine.connect() as db:
            assert db.scalar(text("SELECT count(*) FROM trip_events WHERE trip_id=:id"), {"id": tid}) == 3
        engine.dispose()


async def test_update_delete_race_and_authorization(cluster):
    async with account(cluster) as (a, b, tid):
        item = (await a.post(f"/trips/{tid}/items", json=ITEM)).json()
        path = f"/trips/{tid}/items/{item['id']}"
        results = await asyncio.gather(
            a.patch(path, json={"version": 1, "title": "Updated"}), b.delete(path + "?version=1")
        )
        assert sum(r.status_code in (200, 204) for r in results) == 1
        assert sum(r.status_code in (404, 409) for r in results) == 1
        async with account(cluster) as (outsider, _, _):
            assert (await outsider.get(f"/trips/{tid}/items")).status_code == 404
            with pytest.raises(InvalidStatus):
                async with socket(cluster, outsider, tid):
                    pass
        with pytest.raises(InvalidStatus):
            async with connect(
                cluster["urls"][0].replace("http:", "ws:") + f"/ws/trips/{tid}", origin="https://attacker.test"
            ):
                pass
        async with socket(cluster, b, tid) as ws:
            await receive(ws)
            engine = create_engine(cluster["database"])
            with engine.begin() as db:
                db.execute(text("DELETE FROM trip_members WHERE trip_id=:id"), {"id": tid})
            engine.dispose()
            with pytest.raises(ConnectionClosed) as closed:
                await asyncio.wait_for(ws.recv(), 3)
            assert closed.value.rcvd.code == 1008


async def test_scheduler_process_outbox_and_invalid_cursor_recovery(cluster):
    async with account(cluster) as (a, b, tid):
        # Seed a local fixture, then exercise sync_subscription in another Python
        # process with a deterministic transport (no third-party calendar account).
        body = (cluster["root"] / "demo/seattle.ics").read_text()
        assert (
            await a.put(f"/trips/{tid}/calendar-import/demo", content=body, headers={"Content-Type": "text/calendar"})
        ).status_code == 200
        async with socket(cluster, b, tid) as ws:
            ready = await receive(ws)
            code = """import asyncio, os
from sqlalchemy import select
from app.db import SessionLocal
from app.models import CalendarSubscription
from app.services import trip_sync
async def fixture(*args): return None, None, None
trip_sync.fetch_feed = fixture
with SessionLocal() as db:
    sub=db.scalar(select(CalendarSubscription).where(CalendarSubscription.trip_id==int(os.environ['TRIP_ID'])))
    asyncio.run(trip_sync.sync_subscription(db,sub))
"""
            result = await asyncio.to_thread(
                subprocess.run,
                [sys.executable, "-c", code],
                cwd=cluster["root"] / "backend",
                env={**cluster["env"], "TRIP_ID": str(tid)},
                capture_output=True,
                text=True,
            )
            assert result.returncode == 0, result.stderr
            event = await receive(ws)
            assert event["type"] == "sync.completed" and event["sequence"] == ready["sequence"] + 1
        async with socket(cluster, b, tid, after=999999) as ws:
            assert (await receive(ws))["type"] == "resync.required"
            assert (await receive(ws))["type"] == "ready"


async def test_commit_without_redis_delivery_is_reconciled(cluster):
    async with account(cluster) as (a, b, tid):
        async with socket(cluster, b, tid) as ws:
            await receive(ws)
            # Emulate a publication lost during a Redis subscriber disconnect.
            # Persist both the mutation and event atomically, already marked sent.
            engine = create_engine(cluster["database"])
            with engine.begin() as db:
                db.execute(text("UPDATE trips SET event_sequence=event_sequence+1 WHERE id=:id"), {"id": tid})
                payload = json.dumps(
                    {"type": "trip.updated", "trip_id": tid, "sequence": 1, "fields": {"name": "Recovered"}}
                )
                db.execute(text("UPDATE trips SET name='Recovered' WHERE id=:id"), {"id": tid})
                db.execute(
                    text(
                        "INSERT INTO trip_events (trip_id, sequence, payload, created_at, published_at) VALUES (:id,1,CAST(:payload AS json),now(),now())"
                    ),
                    {"id": tid, "payload": payload},
                )
            engine.dispose()
            event = await receive(ws)
            assert event["sequence"] == 1 and event["fields"]["name"] == "Recovered"
            assert (await a.get(f"/trips/{tid}")).json()["name"] == "Recovered"


async def test_remote_sync_advisory_lock_skips_contender(cluster):
    async with account(cluster) as (a, b, tid):
        body = (cluster["root"] / "demo/seattle.ics").read_text()
        assert (
            await a.put(
                f"/trips/{tid}/calendar-import/locking", content=body, headers={"Content-Type": "text/calendar"}
            )
        ).status_code == 200
        engine = create_engine(cluster["database"])
        with engine.connect() as db:
            sid = db.scalar(text("SELECT id FROM calendar_subscriptions WHERE trip_id=:id"), {"id": tid})
            assert db.scalar(text("SELECT pg_try_advisory_xact_lock(71829,:id)"), {"id": sid})
            code = """import asyncio, os
from app.db import SessionLocal
from app.models import CalendarSubscription
from app.services import trip_sync
async def forbidden(*args): raise AssertionError('Contender must not fetch')
trip_sync.fetch_feed = forbidden
with SessionLocal() as db:
    run=asyncio.run(trip_sync.sync_subscription(db,db.get(CalendarSubscription,int(os.environ['SUB_ID']))))
    assert run.status=='skipped',run.status
"""
            result = await asyncio.to_thread(
                subprocess.run,
                [sys.executable, "-c", code],
                cwd=cluster["root"] / "backend",
                env={**cluster["env"], "SUB_ID": str(sid)},
                capture_output=True,
                text=True,
            )
            assert result.returncode == 0, result.stderr
        engine.dispose()

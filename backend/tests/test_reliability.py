import asyncio
import pytest
from sqlalchemy import select
from app.models import MutationReceipt, TripEvent, Trip
from app.services.broadcast import Hub
from app.services.events import read_events


def test_idempotency_retries_and_mismatch(users, trip, item_data, db):
    alice, _ = users
    path = f"/trips/{trip['id']}/items"
    headers = {"Idempotency-Key": "stable-request"}
    first = alice.post(path, json=item_data, headers=headers)
    again = alice.post(path, json=item_data, headers=headers)
    assert first.status_code == again.status_code == 201 and first.json() == again.json()
    assert again.headers["Idempotency-Replayed"] == "true"
    assert alice.post(path, json={**item_data, "title": "Changed"}, headers=headers).status_code == 409
    assert db.query(TripEvent).count() == 1 and db.query(MutationReceipt).count() == 1
    assert alice.post(path, json=item_data, headers={"Idempotency-Key": "bad key"}).status_code == 422


def test_failed_mutation_rolls_back_receipt_and_event(users, trip, item_data, db):
    alice, _ = users
    path = f"/trips/{trip['id']}/items"
    item = alice.post(path, json=item_data).json()
    stale = alice.patch(
        f"{path}/{item['id']}", json={"version": 9, "title": "Bad"}, headers={"Idempotency-Key": "failed"}
    )
    assert stale.status_code == 409 and stale.json()["detail"]["current"]["version"] == 1
    assert db.query(MutationReceipt).count() == 0
    assert db.query(TripEvent).count() == 1


def test_replay_retention_gap_requests_snapshot(users, trip, item_data, db):
    from sqlalchemy.orm import sessionmaker

    alice, _ = users
    alice.post(f"/trips/{trip['id']}/items", json=item_data)
    db.query(TripEvent).delete()
    db.commit()
    result = read_events(sessionmaker(bind=db.bind), trip["id"], trip["owner_id"], 0)
    assert result == {"head": 1, "events": [], "reset": True}


@pytest.mark.asyncio
async def test_slow_consumer_queue_is_bounded(monkeypatch):
    monkeypatch.setenv("WS_QUEUE_SIZE", "2")
    monkeypatch.delenv("REDIS_URL", raising=False)
    hub = Hub(None)
    queue = hub.join(1)
    for sequence in range(1, 40):
        hub.deliver({"trip_id": 1, "sequence": sequence, "type": "item.updated"})
    assert queue.qsize() == 1 and (await queue.get())["type"] == "overflow"
    hub.leave(1, queue)
    assert not hub.clients


def test_failed_redis_publish_leaves_durable_event_pending(db, monkeypatch):
    from datetime import date
    from sqlalchemy.orm import sessionmaker
    from app.models import User, utcnow

    monkeypatch.delenv("REDIS_URL", raising=False)
    user = User(email="outbox@example.test", name="Outbox", password_hash="unused")
    db.add(user)
    db.flush()
    trip = Trip(
        name="Outbox",
        destination="Seattle",
        timezone="UTC",
        start_date=date(2026, 11, 1),
        end_date=date(2026, 11, 2),
        owner_id=user.id,
        event_sequence=1,
    )
    db.add(trip)
    db.flush()
    db.add(
        TripEvent(
            trip_id=trip.id,
            sequence=1,
            payload={"trip_id": trip.id, "sequence": 1, "type": "trip.updated"},
            created_at=utcnow(),
        )
    )
    db.commit()

    class BrokenRedis:
        def publish(self, *args):
            raise ConnectionError("simulated transport loss")

    hub = Hub(sessionmaker(bind=db.bind, expire_on_commit=False))
    hub.redis = BrokenRedis()
    with pytest.raises(ConnectionError):
        hub.publish_batch()
    db.expire_all()
    assert db.get(TripEvent, (trip.id, 1)).published_at is None
    hub.redis = None
    assert len(hub.publish_batch()) == 1
    db.expire_all()
    assert db.get(TripEvent, (trip.id, 1)).published_at is not None
    assert hub.publish_batch() == []


def test_item_response_preserves_explicit_utc_offset(users, trip, item_data):
    alice, _ = users
    body = alice.post(f"/trips/{trip['id']}/items", json=item_data).json()
    loaded = alice.get(f"/trips/{trip['id']}/items").json()[0]
    assert loaded["starts_at"].endswith("Z")
    assert loaded["starts_at"] == body["starts_at"]


@pytest.mark.asyncio
async def test_periodic_reconciliation_batches_members_without_leaking_access(monkeypatch):
    from app.services import broadcast

    calls = []

    def snapshot(factory, trip):
        calls.append(trip)
        return {"head": 1, "members": {10, 20}, "events": [{"sequence": 1, "trip_id": trip, "type": "trip.updated"}]}

    monkeypatch.setattr(broadcast, "read_stream", snapshot)
    monkeypatch.delenv("REDIS_URL", raising=False)
    hub = Hub(None)
    results = await asyncio.gather(*(hub.reconcile(1, uid, 0) for uid in [10, 20, 999] * 20))
    assert calls == [1]
    assert all(result is None for result in results[2::3])
    assert all(result["events"][0]["sequence"] == 1 for result in results[0::3])
    assert (await hub.reconcile(1, 10, 2)) == {"head": 2, "events": [], "reset": False}

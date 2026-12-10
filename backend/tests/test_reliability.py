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
    for sequence in range(1, 4):
        hub.deliver({"trip_id": 1, "sequence": sequence, "type": "item.updated"})
    assert queue.qsize() == 1 and (await queue.get())["type"] == "overflow"
    hub.leave(1, queue)
    assert not hub.clients

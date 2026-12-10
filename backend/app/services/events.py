"""PostgreSQL is authoritative; Redis delivery can be duplicated or interrupted."""

from sqlalchemy import select
from fastapi import HTTPException
from ..models import Trip, TripEvent, TripMember, User


def lock_trip(db, trip_id):
    # All itinerary writers acquire this lock before item locks. Besides consistent
    # lock ordering, this makes sequence allocation follow transaction commit order.
    # NO KEY UPDATE permits concurrent FK checks while serializing trip writers.
    trip = db.scalar(
        select(Trip).where(Trip.id == trip_id).with_for_update(key_share=True).execution_options(populate_existing=True)
    )
    if trip is None:
        raise HTTPException(404, "Trip not found")
    return trip


def record_event(db, trip_id, payload):
    trip = lock_trip(db, trip_id)
    trip.event_sequence += 1
    event = {**payload, "trip_id": trip_id, "sequence": trip.event_sequence}
    db.add(TripEvent(trip_id=trip_id, sequence=trip.event_sequence, payload=event))
    db.flush()
    return event


def read_events(factory, trip_id, user_id, after, limit=500):
    # No database session/connection remains checked out for the socket lifetime.
    with factory() as db:
        trip = db.get(Trip, trip_id)
        if not trip or not db.get(User, user_id) or not db.get(TripMember, (trip_id, user_id)):
            return None
        head = trip.event_sequence
        if after is None:
            return {"head": head, "events": [], "reset": False}
        if after < 0 or after > head or head - after > limit:
            return {"head": head, "events": [], "reset": True}
        events = db.scalars(
            select(TripEvent)
            .where(TripEvent.trip_id == trip_id, TripEvent.sequence > after, TripEvent.sequence <= head)
            .order_by(TripEvent.sequence)
        ).all()
        # Supports future retention without silently jumping past missing history.
        reset = len(events) != head - after
        return {"head": head, "events": [] if reset else [e.payload for e in events], "reset": reset}


def read_stream(factory, trip_id, limit=500):
    """One bounded reconciliation snapshot per active trip, shared by its sockets."""
    with factory() as db:
        trip = db.get(Trip, trip_id)
        if trip is None:
            return None
        head = trip.event_sequence
        members = set(db.scalars(select(TripMember.user_id).join(User).where(TripMember.trip_id == trip_id)))
        events = db.scalars(
            select(TripEvent)
            .where(TripEvent.trip_id == trip_id, TripEvent.sequence > max(0, head - limit), TripEvent.sequence <= head)
            .order_by(TripEvent.sequence)
        ).all()
        return {"head": head, "members": members, "events": [e.payload for e in events]}

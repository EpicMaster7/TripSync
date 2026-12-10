from datetime import timezone
from sqlalchemy import select, text
from sqlalchemy.orm import Session
from ..models import CalendarSubscription, ItineraryItem, SyncRun, utcnow
from .calendar_feed import fetch_feed, parse_calendar
from .events import lock_trip, record_event


def apply_events(db: Session, sub: CalendarSubscription, events: dict, run: SyncRun):
    """Merge one *complete* parsed feed in the caller's transaction."""
    existing = {
        item.external_uid: item
        for item in db.scalars(select(ItineraryItem).where(ItineraryItem.subscription_id == sub.id)).all()
    }
    for uid, fields in events.items():
        item = existing.pop(uid, None)
        if item:

            def equal(field, expected):
                previous = getattr(item, field)
                if field in ("starts_at", "ends_at") and previous.tzinfo is None:
                    previous = previous.replace(tzinfo=timezone.utc)
                return previous == expected

            if not all(equal(field, expected) for field, expected in fields.items()):
                for field, value in fields.items():
                    setattr(item, field, value)
                item.version += 1
                run.updated += 1
        else:
            db.add(
                ItineraryItem(
                    trip_id=sub.trip_id, subscription_id=sub.id, external_uid=uid, source="ics", version=1, **fields
                )
            )
            run.created += 1
    for item in existing.values():
        db.delete(item)
        run.deleted += 1


def _completed(db, sub, run):
    run.finished_at = utcnow()
    db.flush()
    record_event(
        db,
        sub.trip_id,
        {
            "type": "sync.completed",
            "subscription_id": sub.id,
            "run_id": run.id,
            "status": run.status,
            "created": run.created,
            "updated": run.updated,
            "deleted": run.deleted,
        },
    )
    db.commit()
    return run


async def sync_subscription(db: Session, sub: CalendarSubscription):
    """One remote sync per feed across API/scheduler processes; atomic event + data."""
    sub_id, trip_id = sub.id, sub.trip_id
    if db.bind.dialect.name == "postgresql":
        # Transaction-scoped advisory lock survives awaits, releases on any exit.
        acquired = db.scalar(text("SELECT pg_try_advisory_xact_lock(71829, :id)"), {"id": sub_id})
        if not acquired:
            run = SyncRun(trip_id=trip_id, subscription_id=sub_id, status="skipped", finished_at=utcnow())
            db.add(run)
            db.commit()
            return run
    run = SyncRun(trip_id=trip_id, subscription_id=sub_id, status="running")
    db.add(run)
    db.flush()
    try:
        db.refresh(sub)
        body, etag, modified = await fetch_feed(sub.url, sub.etag, sub.last_modified)
        events = parse_calendar(body) if body is not None else None
        lock_trip(db, trip_id)
        if events is not None:
            apply_events(db, sub, events, run)
            sub.etag, sub.last_modified = etag, modified
        sub.last_fetched_at, sub.status, sub.error = utcnow(), "healthy", None
        run.status = "success"
        return _completed(db, sub, run)
    except Exception as exc:
        db.rollback()
        lock_trip(db, trip_id)
        sub = db.get(CalendarSubscription, sub_id, populate_existing=True)
        sub.status, sub.error = "error", str(exc)[:500]
        run = SyncRun(trip_id=trip_id, subscription_id=sub_id, status="failed", error=sub.error)
        db.add(run)
        return _completed(db, sub, run)

from datetime import timezone
from fastapi import APIRouter, Depends, Header, HTTPException, Query
from sqlalchemy import select, update, delete
from sqlalchemy.orm import Session
from ..auth import current_user
from ..db import get_db
from ..models import ItineraryItem, TripMember, User
from ..schemas import ItemBase, ItemPatch, ItemOut
from ..services.events import lock_trip, record_event
from ..services.idempotency import claim, finish
from ..observability import CONFLICTS
from .trips import membership

router = APIRouter()


def _owner_allowed(db, trip_id, uid):
    if uid is not None and not db.get(TripMember, (trip_id, uid)):
        raise HTTPException(422, "Owner must belong to trip")


def _utc(value):
    return value.astimezone(timezone.utc)


def _body(item):
    return ItemOut.model_validate(item).model_dump(mode="json")


def _conflict(item):
    CONFLICTS.inc()
    raise HTTPException(
        409,
        {
            "code": "version_conflict",
            "message": "Item changed elsewhere. Review the latest version before retrying.",
            "current": _body(item) if item else None,
        },
    )


def _item(db, trip_id, item_id):
    item = db.scalar(
        select(ItineraryItem)
        .where(ItineraryItem.id == item_id, ItineraryItem.trip_id == trip_id)
        .execution_options(populate_existing=True)
    )
    if not item:
        raise HTTPException(404, "Item not found")
    if item.source != "manual":
        raise HTTPException(403, "Imported items are read-only; edit calendar source")
    return item


@router.get("/trips/{trip_id}/items", response_model=list[ItemOut])
def items(trip_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    membership(db, trip_id, user)
    return db.scalars(
        select(ItineraryItem)
        .where(ItineraryItem.trip_id == trip_id)
        .order_by(ItineraryItem.starts_at, ItineraryItem.position, ItineraryItem.id)
    ).all()


@router.post("/trips/{trip_id}/items", response_model=ItemOut, status_code=201)
def create_item(
    trip_id: int,
    data: ItemBase,
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
    idempotency_key: str | None = Header(default=None),
):
    membership(db, trip_id, user)
    receipt, replay = claim(db, user.id, idempotency_key, f"POST /trips/{trip_id}/items", data.model_dump(mode="json"))
    if replay is not None:
        return replay
    lock_trip(db, trip_id)
    _owner_allowed(db, trip_id, data.owner_id)
    fields = data.model_dump(mode="python")
    fields["link"] = str(data.link) if data.link else None
    fields["starts_at"], fields["ends_at"] = _utc(data.starts_at), _utc(data.ends_at)
    item = ItineraryItem(trip_id=trip_id, created_by_id=user.id, source="manual", version=1, **fields)
    db.add(item)
    db.flush()
    body = _body(item)
    record_event(db, trip_id, {"type": "item.created", "item_id": item.id, "version": item.version, "fields": body})
    return finish(db, receipt, 201, body)


@router.patch("/trips/{trip_id}/items/{item_id}", response_model=ItemOut)
def patch_item(
    trip_id: int,
    item_id: int,
    data: ItemPatch,
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
    idempotency_key: str | None = Header(default=None),
):
    membership(db, trip_id, user)
    receipt, replay = claim(
        db,
        user.id,
        idempotency_key,
        f"PATCH /trips/{trip_id}/items/{item_id}",
        data.model_dump(mode="json", exclude_unset=True),
    )
    if replay is not None:
        return replay
    lock_trip(db, trip_id)
    item = _item(db, trip_id, item_id)
    if item.version != data.version:
        _conflict(item)
    change = data.model_dump(exclude_unset=True, exclude={"version"})
    if "owner_id" in change:
        _owner_allowed(db, trip_id, change["owner_id"])
    for field in ("starts_at", "ends_at"):
        if change.get(field) is not None:
            if change[field].tzinfo is None:
                raise HTTPException(422, "Timestamp needs timezone offset")
            change[field] = _utc(change[field])
    start, end = change.get("starts_at") or item.starts_at, change.get("ends_at") or item.ends_at
    start = start.replace(tzinfo=timezone.utc) if start.tzinfo is None else start
    end = end.replace(tzinfo=timezone.utc) if end.tzinfo is None else end
    if end <= start:
        raise HTTPException(422, "End must follow start")
    if change.get("link") is not None:
        change["link"] = str(change["link"])
    change = {k: v for k, v in change.items() if v is not None or k in ("link", "owner_id")}
    # RETURNING captures the winning version inside this transaction, rather than a
    # post-commit SELECT that could observe a subsequent writer's values.
    updated = db.scalar(
        update(ItineraryItem)
        .where(
            ItineraryItem.id == item_id,
            ItineraryItem.trip_id == trip_id,
            ItineraryItem.version == data.version,
            ItineraryItem.source == "manual",
        )
        .values(**change, version=ItineraryItem.version + 1)
        .returning(ItineraryItem)
        .execution_options(populate_existing=True)
    )
    if updated is None:
        _conflict(item)
    body = _body(updated)
    record_event(db, trip_id, {"type": "item.updated", "item_id": item_id, "version": updated.version, "fields": body})
    return finish(db, receipt, 200, body)


@router.delete("/trips/{trip_id}/items/{item_id}", status_code=204)
def delete_item(
    trip_id: int,
    item_id: int,
    version: int = Query(ge=1),
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
    idempotency_key: str | None = Header(default=None),
):
    membership(db, trip_id, user)
    receipt, replay = claim(
        db, user.id, idempotency_key, f"DELETE /trips/{trip_id}/items/{item_id}", {"version": version}
    )
    if replay is not None:
        return replay
    lock_trip(db, trip_id)
    item = _item(db, trip_id, item_id)
    deleted = db.execute(
        delete(ItineraryItem)
        .where(
            ItineraryItem.id == item_id,
            ItineraryItem.trip_id == trip_id,
            ItineraryItem.source == "manual",
            ItineraryItem.version == version,
        )
        .returning(ItineraryItem.id)
    ).scalar_one_or_none()
    if deleted is None:
        _conflict(item)
    record_event(db, trip_id, {"type": "item.deleted", "item_id": item_id, "version": version})
    return finish(db, receipt, 204, {})

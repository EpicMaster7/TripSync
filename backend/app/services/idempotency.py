import hashlib
import json
from fastapi import HTTPException
from fastapi.responses import JSONResponse, Response
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from ..models import MutationReceipt
from ..observability import IDEMPOTENT_REPLAYS


def claim(db, user_id, key, operation, payload):
    if key is None:
        return None, None  # Backward-compatible; retry protection requires a key.
    if not 1 <= len(key) <= 128 or not key.isascii() or not all(33 <= ord(c) <= 126 for c in key):
        raise HTTPException(422, "Idempotency-Key must contain 1–128 printable ASCII characters without spaces")
    digest = hashlib.sha256(
        json.dumps([operation, payload], sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    insert = pg_insert if db.bind.dialect.name == "postgresql" else sqlite_insert
    inserted = db.execute(
        insert(MutationReceipt)
        .values(user_id=user_id, key=key, request_hash=digest, status=0, body={})
        .on_conflict_do_nothing(index_elements=["user_id", "key"])
        .returning(MutationReceipt.key)
    ).scalar_one_or_none()
    receipt = db.get(MutationReceipt, (user_id, key), populate_existing=True)
    if inserted is None:
        if receipt.request_hash != digest:
            raise HTTPException(
                409, {"code": "idempotency_key_reused", "message": "Use a new key for a different mutation"}
            )
        IDEMPOTENT_REPLAYS.inc()
        return receipt, response(receipt.status, receipt.body, replayed=True)
    return receipt, None


def response(status, body, replayed=False):
    headers = {"Idempotency-Replayed": str(replayed).lower()}
    return (
        Response(status_code=204, headers=headers)
        if status == 204
        else JSONResponse(body, status_code=status, headers=headers)
    )


def finish(db, receipt, status, body):
    if receipt is not None:
        receipt.status, receipt.body = status, body
    db.commit()
    return response(status, body)

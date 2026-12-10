# Collaboration guarantees

## Write path

1. Authenticate the signed HttpOnly cookie; check CSRF and trip membership.
2. For item POST/PATCH/DELETE, claim `(user_id, Idempotency-Key)` using PostgreSQL `INSERT ... ON CONFLICT DO NOTHING`. Identical retries wait for the first transaction and return its stored response; changed payload/method/path returns 409. Keys are optional for legacy clients; the React client always supplies them and retains the same key across uncertain retries.
3. Lock the trip with `FOR NO KEY UPDATE` before locking/updating its items. This serializes each trip's event stream, permits foreign-key checks, and gives commit-ordered sequence numbers. Different trips can write concurrently. A very hot single trip is intentionally serialized.
4. Run version-conditioned `UPDATE/DELETE ... RETURNING`. A stale editor receives 409 with the current item. Snapshot the winning response **inside** the transaction.
5. Persist the item mutation, incremented trip sequence, event, and successful idempotency receipt in **one commit**. Failed operations roll back all four. Receipts cover successful itinerary item mutations, not auth, invitations, trip creation or remote feed fetch requests.

The baseline already used a conditional item UPDATE/DELETE. The upgrade preserves it, adds real PostgreSQL race verification, and removes the post-commit response/event race where a newer writer could change the value before it was read back.

## Delivery and replay

```mermaid
sequenceDiagram
  participant A as Editor A
  participant API as FastAPI worker A
  participant PG as PostgreSQL
  participant Relay as Outbox relay
  participant R as Redis Pub/Sub
  participant B as FastAPI worker B / Editor B
  A->>API: PATCH version + Idempotency-Key
  API->>PG: Lock trip; CAS update; event; receipt
  PG-->>API: COMMIT
  API-->>A: Winning version
  Relay->>PG: Pending events FOR UPDATE SKIP LOCKED
  Relay->>R: Publish committed event
  Relay->>PG: Mark published; COMMIT
  R-->>B: Fanout event
  B->>PG: Replay after cursor on reconnect/gap
  PG-->>B: Ordered events or resync.required
```

Each API process runs a relay and Redis subscriber. Relays claim pending rows with `SKIP LOCKED`; a publish/commit crash may duplicate an event. WebSocket cursors discard duplicates and repair out-of-order publications from PostgreSQL. Publication is **at least once**; Redis Pub/Sub itself is **at most once**. The system does not claim exactly-once transport. A transactional receipt provides one committed mutation effect per supplied key.

Sockets subscribe locally **before** reading the durable head. `?after=N` replays up to 500 events, then sends `ready`. Missing history, future cursors, or a larger backlog produces `resync.required` with the current sequence. The UI refetches authoritative REST state on ready/reset. Every five seconds the server reconciles active sockets against PostgreSQL (one bounded snapshot shared per active trip, with up to 100 ms of cache reuse), repairing a missed Redis message even without a disconnect. That interval also bounds membership/deleted-trip revalidation; session expiry is checked in the send loop. No database connection is reserved for the lifetime of a socket.

Each socket has a 128-message queue; overflow closes it with 1013 so the client can reconnect/replay. Normal sends have a five-second timeout. Exponential reconnect backoff includes jitter. The event feed shows revisions, and the editor compares the saved version with a preserved draft before the user chooses which values to keep.

## Calendar imports and scheduler

Manual imports, trip metadata changes and successful/failed remote syncs write durable events. The separate scheduler needs only PostgreSQL; API relays publish its events. PostgreSQL transaction advisory locks prevent concurrent remote fetch/merge for the same subscription across scheduler/API processes. A contending remote sync records `skipped`. Feed fetch failures preserve prior imports. Network fetches still happen in-process; a job queue is a future extension.

## Observability and boundaries

- JSON HTTP logs contain method, route template, status, duration, generated request ID and process ID. Cookies, bodies, query strings and invitation tokens are omitted. `X-Request-ID` connects a response to a log entry.
- `/metrics` exposes HTTP duration histograms, connections, conflicts, idempotency replays, durable replays, outbox age, queue overflows and Redis failures. Metrics are process-scoped by default; scrape each separately addressed worker for aggregate service numbers. `PROMETHEUS_MULTIPROC_DIR` is supported when an operator supplies process lifecycle management. The public proxy blocks `/metrics`.
- `/health` is liveness; `/ready` checks PostgreSQL, Redis and subscriber readiness. Redis outages leave committed outbox rows pending. Clients can still reconcile through PostgreSQL.
- Events and receipts are retained indefinitely in this version. Plan explicit archival before unbounded production use. A future retention policy must preserve cursor reset behavior and clearly define the idempotency window.
- PostgreSQL and Redis are single instances in Compose, so this is API-worker scale-out, not database high availability. Stateless eight-hour sessions have no server-side logout revocation. Email verification/password reset, extensive abuse prevention, recurring ICS expansion and automatic field-level merges remain out of scope.

References: [PostgreSQL isolation and conditional updates](https://www.postgresql.org/docs/16/transaction-iso.html), [Redis Pub/Sub delivery semantics](https://redis.io/docs/latest/develop/pubsub/).

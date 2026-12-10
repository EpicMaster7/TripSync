# Engineering decisions

The current design and its guarantees are documented in [architecture](architecture.md). The React/FastAPI architecture, membership model, manual itineraries, invitations and ICS import remain intact.

- PostgreSQL holds both authoritative itinerary state and durable replay events. Redis Pub/Sub is the low-latency notification path; it is not the event store.
- Per-trip row locking provides commit-ordered cursors. Version predicates still detect stale user intent. This favors correctness and a simple replay protocol over maximum writes to one hot trip.
- A database idempotency receipt is committed with each keyed item mutation. Redis cache expiry or a worker restart cannot cause a completed retry to create a second item.
- Backend API workers and a separate calendar scheduler share the same event write path. Feed advisory locks prevent overlapping fetch/merge of the same subscription.
- The UI refetches authoritative state and offers explicit conflict review. It does not silently overwrite a concurrent editor or claim automatic conflict merging.
- Full-stack and performance evidence comes from actual GitHub Linux runner executions with PostgreSQL/Redis. Local SQLite tests are regression tests and are never presented as PostgreSQL concurrency benchmarks.

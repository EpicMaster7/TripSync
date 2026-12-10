# TripSync: Distributed Real-Time Collaboration Platform

**React · FastAPI · PostgreSQL · Redis · WebSockets**

A group itinerary planner with authenticated live collaboration, reconnect recovery and explicit conflict review. Travelers can invite members, create activities and import HTTPS or uploaded iCalendar feeds. The React/FastAPI architecture and existing trip/calendar workflows are preserved.

## Architecture

```mermaid
flowchart LR
  A[React browser A] <-->|REST + authenticated WS| W1[FastAPI worker A]
  B[React browser B] <-->|REST + authenticated WS| W2[FastAPI worker B]
  W1 <--> PG[(PostgreSQL: items + versions\nevents + idempotency receipts)]
  W2 <--> PG
  S[Calendar scheduler] --> PG
  PG --> O[Transactional outbox relays]
  O --> R[(Redis Pub/Sub)]
  R --> W1
  R --> W2
```

- **Atomic writes:** version-conditioned SQL `UPDATE/DELETE … RETURNING`; stale editors receive HTTP 409 with the saved item. A per-trip lock orders commits and event cursors.
- **Retry safety:** item creates, edits and deletes accept `Idempotency-Key`; the mutation, durable event and response receipt commit together. The browser reuses keys for uncertain retries.
- **Distributed delivery:** Redis fans out API and scheduler events across workers. PostgreSQL replays missed events and periodically repairs subscriber gaps. Socket queues are bounded; slow clients reconnect and recover.
- **Authorized subscriptions:** HttpOnly signed cookies, exact Origin checks and trip membership validation; active sessions/membership are rechecked. Authenticated HTTP mutations require CSRF tokens.
- **Visible collaboration:** connection/reconnect status, recent changes and a side-by-side conflict comparison that preserves the user's draft.
- **Operations:** JSON request logs, Prometheus metrics, liveness/readiness checks, PostgreSQL integration tests, multi-worker Compose and GitHub Actions.

Details, ordering guarantees and failure modes: [architecture](docs/architecture.md).

## Run locally

Requires Docker Engine with Compose. From the repository root:

```bash
cp .env.example .env
# Generate two DIFFERENT values and use them for POSTGRES_PASSWORD and SESSION_SECRET:
python -c 'import secrets; print(secrets.token_hex(32))'
docker compose up --build --wait
```

Open **[localhost:5173](http://localhost:5173)**. PostgreSQL, Redis, a one-shot migration, two API workers, the scheduler and the built React application start together. API docs: [localhost:8000/docs](http://localhost:8000/docs). Local ports bind to 127.0.0.1; secrets and database volumes are not committed.

### Demonstrate live edits and conflicts

```bash
docker compose exec -e DEMO_PASSWORD="choose-a-private-demo-password" backend python -m app.demo_seed
```

Sign in as `alex@tripsync.example.test` and `morgan@tripsync.example.test` in separate normal/private browser sessions with that password. Open **Seattle Explorer (demo)** in both. Edit an activity and observe the other browser's update and activity feed. Then open the same item editor in both, save A, and submit B: B shows the saved version alongside its preserved draft. Choose **Use latest values** or **Keep my draft for next save** before saving again. Interrupt/reconnect a tab to exercise replay.

The Seattle reservations are fictional fixtures. Upload `demo/seattle.ics` under **Or import a local .ics file** to exercise actual parsing; repeated uploads do not duplicate reservations. Remote subscriptions require a reachable public HTTPS calendar URL. Recurring calendar events are rejected rather than partially imported.

### Develop without Docker

```bash
python3.12 -m venv .venv
. .venv/bin/activate
pip install -r backend/requirements-dev.txt
export SESSION_SECRET="$(python -c 'import secrets; print(secrets.token_hex(32))')"
export DATABASE_URL='postgresql+psycopg://USER:PASSWORD@localhost:5432/tripsync'
export REDIS_URL='redis://localhost:6379/0'
(cd backend && alembic upgrade head && uvicorn app.main:app --port 8000 --workers 2)
# In another terminal:
cd frontend && npm ci && npm run dev
```

The Vite development proxy targets `127.0.0.1:8000`. SQLite without `REDIS_URL` is supported for isolated regression tests/single-process exploration; it does not establish distributed PostgreSQL guarantees.

## Protocol

All authenticated unsafe HTTP requests require the session cookie plus `X-CSRF-Token` from `GET /me`. Existing auth, trip, invitation and calendar routes remain available in `/docs`.

| Operation | Contract |
|---|---|
| `POST /trips/{id}/items` | Create; optional `Idempotency-Key` enables safe retries |
| `PATCH /trips/{id}/items/{item}` | JSON `version` required; stale version returns 409 + `detail.current` |
| `DELETE /trips/{id}/items/{item}?version=N` | Conditional delete; same idempotency key replays a successful 204 |
| `WS /ws/trips/{id}?after=N` | Member session + matching Origin; ordered replay followed by `ready` |
| `resync.required` | Cursor too old, missing history or ahead of server; refetch REST state |
| `/health`, `/ready`, `/metrics` | Liveness, PostgreSQL/Redis readiness, process metrics |

Events carry `type`, `trip_id`, `sequence`, and applicable item/version/fields. There is **no exactly-once delivery claim**: clients deduplicate by cursor. Success receipts protect keyed item mutations; auth/invite/trip/calendar endpoints do not promise the same request-key semantics. The 500-event replay window falls back to authoritative state. Events and receipts currently require an operator-planned retention policy.

## Measured performance

The reproducible comparison runs the unchanged baseline commit `463b4c9` and the improved implementation against the same PostgreSQL/Redis services and Python dependencies. Two independent API processes receive balanced connections and writes. Measurements cover connection establishment, HTTP throughput, WebSocket delivery p50/p95/p99, error/loss rates and competing-write correctness.

Measured on a 4-vCPU GitHub Linux runner, three 20-second trials per scenario:

| Two-worker workload | Event p50 / p95 / p99 | Event delivery | Write rate |
|---|---|---|---|
| Baseline, 20 connections | 5.89 / 7.16 / 7.83 ms* | 50% received | ≈20/s |
| Improved, 20 connections | 22.41 / 35.18 / 37.28 ms | 100% received | ≈20/s |
| **Improved, 200 connections** | **27.72 / 43.76 / 50.12 ms** | **≈4,000/s; zero loss** | **≈20/s** |

Percentiles are medians of trial percentiles. *Baseline latency excludes its missing half of notifications.* The 200-connection trials delivered **240,000/240,000 events**, with worst-trial p95 **43.868 ms** and zero unexpected HTTP errors. All **15 races of 20 writers** produced exactly one successful write. These are synthetic connections using one account, not distinct adopted users.

See **[measured results and methodology](docs/benchmarks.md)** and [raw benchmark artifacts](benchmarks/results/). Results are single-host CI measurements, not internet latency, maximum capacity, adoption or deployment claims.

## Verify and reproduce

```bash
PYTHONPATH=backend pytest backend/tests -q
ruff check backend/app backend/tests backend/integration benchmarks
(cd frontend && npm ci && npm run build)

# Real PostgreSQL + Redis; the tests create/drop an isolated schema:
TEST_DATABASE_URL='postgresql+psycopg://USER:PASSWORD@localhost:5432/tripsync' \
TEST_REDIS_URL='redis://localhost:6379/0' \
PYTHONPATH=backend pytest backend/integration -q

# Nine runs: three trials each of baseline/20, improved/20, improved/200 sockets.
DATABASE_URL='postgresql+psycopg://USER:PASSWORD@localhost:5432/tripsync' \
REDIS_URL='redis://localhost:6379/0' \
python benchmarks/compare.py --repeats 3 --duration 20
```

The database user needs permission to create schemas. The comparison uses fresh schemas and removes only those schemas afterward. `benchmarks/load.py --help` exposes configurable connection count, offered rate, duration and conflict writers for external workers.

[CI](.github/workflows/ci.yml) runs regression/integration tests, PostgreSQL migration upgrade/downgrade/schema checks, frontend builds and full Compose smoke tests. [Benchmark Actions](.github/workflows/benchmark.yml) runs the nine-scenario comparison and uploads raw JSON/logs. [Verification record](docs/verification.md) distinguishes executed checks from remaining limitations.

## Public deployment

[Self-hosted HTTPS configuration](docs/deployment.md) uses Caddy and `deploy/compose.yml`, with no paid managed services required. It needs a reachable machine and hostname you control. Secure cookies, exact public Origin, private database/Redis networking and a built frontend are configured. No public deployment is claimed.

Current limits: single PostgreSQL/Redis instances, per-trip write serialization, eight-hour stateless sessions without server-side logout revocation, bounded replay with snapshot fallback, indefinite event/receipt retention, no email verification/password reset, and no recurring ICS expansion. See the architecture document before operating a public service.

# Reproducing the measurements

`compare.py` checks out the original repository revision via `git archive`, creates a dedicated PostgreSQL schema for each run, migrates it, and launches two independent Uvicorn processes. It keeps the Python environment and PostgreSQL/Redis services the same for the baseline and improved runs. Schema names, Redis channels and benchmark accounts are randomized. Each comparison alternates which implementation runs first across trials.

Default workload, repeated three times:

1. Baseline `463b4c9`: 20 authenticated sockets, 20 mutations/s, 20 seconds.
2. Improved: identical 20-socket workload.
3. Improved: 200 authenticated sockets, 20 mutations/s, 20 seconds.

Sockets and writes are distributed evenly across the two API processes. The synthetic workload uses **one authenticated account and one shared trip**; connections are not claimed to represent distinct adopted users. Five untimed warmup writes precede each window. Writes are scheduled independently of response completion; generator scheduling lag is reported. A three-second drain measures missing/late deliveries. HTTP latency is request-to-response; event latency is mutation-request-start to receipt on each WebSocket, measured with the generator's monotonic clock.

Latency percentiles use the nearest-rank method and only received samples. Always read them beside loss/error counts: the baseline delivers half of its expected messages across two workers, so its low received-only latency is not a healthy service comparison. Delivery throughput is successful in-deadline notifications divided by the write measurement window, including notifications observed during the drain; the full observed window is also recorded. This is a configured operating point, not a saturation test or a maximum-capacity claim.

After each timed window, five independent races launch 20 writes with the same item version. Each round verifies exactly one success, 19 conflicts, version 2 and persisted content matching the winning response. These expected 409s are recorded separately from unexpected load errors.

```bash
pip install -r backend/requirements-dev.txt
export DATABASE_URL='postgresql+psycopg://USER:PASSWORD@localhost:5432/tripsync'
export REDIS_URL='redis://localhost:6379/0'
python benchmarks/compare.py --baseline-ref 463b4c9 --repeats 3 --duration 20
```

For already-running workers, use `python benchmarks/load.py --urls http://localhost:8001,http://localhost:8002 --connections 200 --duration 60 --rate 20 --output /tmp/tripsync-load.json`. Use `--baseline` only for a server implementing the original WebSocket protocol without a `ready` message. Do not aim this mutating harness at a production trip database; it creates its own accounts/trips but does not delete them in standalone mode.

`results/` contains committed per-run summaries and environment evidence. CI artifact downloads also include worker logs. See [the results interpretation](../docs/benchmarks.md).

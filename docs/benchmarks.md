# Measured benchmarks

Measured **December 9, 2026 Pacific** (December 10 UTC) in [GitHub Actions run 48444278489](https://github.com/EpicMaster7/TripSync/actions/runs/48444278489), against implementation **`b704be51616ecbe4d4030a0acd989a1a63530e15`** and unchanged baseline **`463b4c9`**. All nine runs completed successfully. No numbers below are estimates.

## Results

Each scenario ran three times, with **20 scheduled mutations/s for 20 seconds**, a three-second drain, one authenticated account, one shared trip and **two independent FastAPI processes**. Connections and writes were split evenly between workers. Percentiles below are **medians of the three per-trial percentiles**, not pooled percentiles.

| Implementation | Established connections | Writes/s | Deliveries/s | Event p50 | Event p95 | Event p99 | Missing events | HTTP errors |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| Original `463b4c9` | 20/20 | ≈20 | ≈200 | 5.89 ms | 7.16 ms | 7.83 ms | **50%** | 0% |
| Improved, matched load | 20/20 | ≈20 | ≈400 | 22.41 ms | 35.18 ms | 37.28 ms | **0%** | 0% |
| Improved, larger fanout | 200/200 | ≈20 | ≈4,000 | 27.72 ms | 43.76 ms | 50.12 ms | **0%** | 0% |

The original Compose configuration supported one API worker. This comparison deliberately runs both implementations with two workers to expose that scale-out limitation; it does not claim the original single-worker configuration lost half of its events.

The original in-memory hub delivered only to the writing worker's sockets: **4,000 of 8,000 expected notifications per run**. Its low latency describes only the received half, so this is not evidence of a healthier or faster distributed service. The upgrade delivered every expected event at matched load and under 10× the tested connection count.

At 200 connections, the three p95 values were **42.587, 43.868 and 43.763 ms**. The conservative resume statement is **p95 ≤44 ms in these three trials**. Each trial delivered 80,000 distinct notifications; **240,000/240,000** were received across the three runs, with zero duplicates, connection failures, read errors or late deliveries beyond the three-second deadline. Reported HTTP throughput was 19.999 mutations/s in each of these trials. Event delivery throughput ranged from **3,999.721 to 3,999.817/s**. Generator p99 scheduling lag stayed at or below 2.108 ms in this scenario.

Each run also performed five races of 20 writers using the same item version. All 15 races in the 200-connection scenario produced **one success and 19 HTTP 409 conflicts**, with the stored version/content matching the winner. The original baseline also passed its conflict races: it already had conditional SQL writes. The upgrade adds transactional response/event capture, durable idempotency and explicit concurrency/integration verification; it does not claim to have invented that baseline protection.

## What is measured

- **Event latency:** from the load generator starting an HTTP mutation to receiving its notification on a WebSocket. It includes HTTP write/commit/outbox/Redis/socket delivery; it excludes browser rendering and the UI's subsequent REST refetch.
- **Throughput:** accepted mutations and unique notifications per measured write window. Deliveries observed during the fixed drain are included; JSON records the total observation window separately.
- **Error rates:** unexpected HTTP failures, connection failures, missing/late deliveries and socket read errors. Expected race-conflict 409 responses are counted separately.
- **Baseline comparison:** identical workload/services/dependencies on the same runner within each comparison. Run order alternates between trials. This is a configured operating point, not a maximum-throughput or maximum-connection search.

The benchmark workload uses **one authenticated principal**, not 200 distinct users. The integration suite separately tests multiple users, authorization, membership revocation, retries and replay. There is no adoption claim.

## Environment and reproduction

GitHub-hosted Linux x86-64 runner, **4 logical CPUs**, Python **3.12.16**, PostgreSQL **16.16**, Redis **7.4.12**. Load generator, two API processes and database/Redis containers shared one host; traffic used loopback without TLS. [Host details](../benchmarks/results/host.txt), [exact Python environment](../benchmarks/results/python-environment.txt), [per-run JSON](../benchmarks/results/) and [combined summary](../benchmarks/results/summary.json) are committed. GitHub's run artifact also contains worker logs.

Run the commands in [benchmarks/README.md](../benchmarks/README.md) or dispatch the **Reproducible benchmarks** workflow. Baseline extraction uses the original Git commit without source edits. New schemas and Redis channels isolate each run.

## Performance investigation

An earlier implementation at `df1c161` delivered all events but measured 200-connection p95 values of 270.8–320.4 ms in [run 48443164131](https://github.com/EpicMaster7/TripSync/actions/runs/48443164131). Inspection found that every socket independently queried replay history/membership on the same five-second cadence. The final implementation coalesces periodic reads into a bounded per-trip snapshot with a 100 ms reuse window and checks each subscriber's membership against it. Fresh initial/gap replay remains independent. That change removed the observed reconciliation spikes in the final run. The earlier and final runs used different hosted runners, so no controlled percentage speedup is claimed between those runs.

## Limits

These short synthetic CI trials do not establish WAN/mobile latency, TLS overhead, browser responsiveness, multi-host failover, long-duration stability or a capacity ceiling. PostgreSQL and Redis remain single instances. Retained events/receipts and highly contended trips need operational sizing. No public deployment or user adoption is represented by these measurements.

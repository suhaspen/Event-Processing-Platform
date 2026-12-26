# Benchmarks

```bash
python benchmarks/run_all.py --label my-run
```

Needs Docker, plus `requirements.txt` installed on the host. Commit first: each result file
records the commit, whether the tree had uncommitted changes, hardware, dataset and concurrency.

`run_all.py` starts a separate Compose project (`epp-bench`) with its own ports, database and
volume, and deletes it afterwards. The rate limit is raised only there, through
`RATE_LIMIT_REQUESTS_PER_WINDOW` in `docker-compose.bench.yml`.

| Script | Measures |
|---|---|
| `bench_ingest.py` | Single-event and 500-event batch ingest, with Celery (`celery`) or without (`inline`) |
| `bench_idempotency.py` | 40 simultaneous duplicates for each of 100 keys |
| `bench_outbox.py` | Worker drain rate, and delay from ingest to processed |
| `compare.py --base <commit> --label <name>` | Two commits, run alternately. Use this for before/after claims |
| `bench_analytics.py` | `/analytics/summary` cache miss vs hit on 1M rows |

## Reading the numbers

- The load is closed-loop: a client waits for each response before sending again. Latency under
  a fixed arrival rate would be worse than shown once the server saturates.
- Separate `run_all.py` runs on a shared machine can drift by 10–20% with no code change, so do
  not subtract one from another. `compare.py` alternates commits to cancel this out.
- Client, API, worker, Postgres and Redis share one machine and compete for CPU. Compare results
  from the same machine only; these are not capacity estimates.
- Percentiles are nearest-rank over successful requests. Failures are counted separately.
- Headline figures are the median of the runs; every run is kept in the JSON.
- `results/phase3/outbox.json` includes up to 0.5 s of poll wait in each drain. Later drain
  figures do not, so the two are not comparable.
- `client_cpu_cores` near 1.0 means the Python load generator limited the result.

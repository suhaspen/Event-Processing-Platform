"""
Compare two commits by alternating between them on the same machine.

Runs made minutes apart can differ by more than the change being measured, because shared
machines speed up and slow down. Alternating exposes both commits to the same drift.
Each commit runs its own benchmark scripts and Compose files, from a temporary clone.
"""
from __future__ import annotations

import argparse
import json
import os
import statistics
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
COMPOSE = ["docker", "compose", "-p", "epp-bench", "-f", "docker-compose.yml",
           "-f", "benchmarks/docker-compose.bench.yml"]


def git(*args: str) -> str:
    return subprocess.run(["git", *args], cwd=REPO, check=True, capture_output=True,
                          text=True).stdout.strip()


def run_once(tree: Path, mode: str, analytics_too: bool, drains: list[int]) -> tuple[dict[str, float], dict]:
    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
    if mode == "inline":
        env["BENCH_CELERY_BROKER_URL"] = ""

    def sh(*cmd: str) -> None:
        done = subprocess.run(cmd, cwd=tree, env=env, capture_output=True, text=True)
        if done.returncode:
            raise RuntimeError(f"{' '.join(cmd)} failed:\n{done.stderr[-1500:]}")

    def start() -> None:
        # Commits before the port change publish ephemeral ports, which are sometimes taken.
        for attempt in range(4):
            try:
                return sh(*COMPOSE, "up", "-d", "--build", "--wait")
            except RuntimeError as exc:
                if attempt == 3:
                    raise
                print(f"startup retry: {exc}", flush=True)
                sh(*COMPOSE, "down", "-v")
                time.sleep(5)

    try:
        start()
        sh(sys.executable, "benchmarks/bench_ingest.py", "--label", "cmp", "--mode", mode,
           "--reps", "1", "--single-concurrency", "8", "--batch-concurrency", "1", "4",
           "--batches-per-client", "8")
        if analytics_too:
            sh(sys.executable, "benchmarks/bench_analytics.py", "--label", "cmp", "--hits", "100")
        for events in drains:
            sh(sys.executable, "benchmarks/bench_outbox.py", "--label", f"cmp/drain{events}",
               "--reps", "1", "--events", str(events))
    finally:
        sh(*COMPOSE, "down", "-v")

    out = tree / "benchmarks" / "results" / "cmp"

    def load(name: str) -> dict:
        return json.loads((out / f"{name}.json").read_text())

    single_doc = load(f"single_ingest_{mode}")
    single = single_doc["results"][0]["median_of_runs"]
    metrics = {
        "single_c8_requests_per_s": single["requests_per_s"],
        "single_c8_p95_ms": single["p95_ms"],
    }
    for row in load(f"batch_ingest_{mode}")["results"]:
        prefix = f"batch500_c{row['concurrency']}"
        metrics[f"{prefix}_events_per_s"] = row["median_of_runs"]["events_per_s"]
        metrics[f"{prefix}_p50_ms"] = row["median_of_runs"]["p50_ms"]
    if analytics_too:
        for row in load("analytics_summary")["results"]:
            name = f"summary_miss_{row['window_hours']}h_p50_ms"
            metrics[name] = row["miss"]["latency_ms"]["p50"]
    for events in drains:
        name = f"outbox_drain_{events}_events_per_s"
        metrics[name] = load(f"drain{events}/outbox")["results"]["median_drain_events_per_s"]
    return metrics, single_doc["environment"]


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--base", required=True)
    p.add_argument("--head", default="HEAD")
    p.add_argument("--rounds", type=int, default=3)
    p.add_argument("--label", required=True, help="written to benchmarks/results/<label>.json")
    p.add_argument("--mode", choices=["inline", "celery"], default="inline")
    p.add_argument("--skip-analytics", action="store_true")
    p.add_argument("--drain", type=int, nargs="*", default=[], metavar="EVENTS",
                   help="also time one outbox worker clearing backlogs of these sizes")
    a = p.parse_args()

    commits = {"base": git("rev-parse", a.base), "head": git("rev-parse", a.head)}
    runs: dict[str, list[dict[str, float]]] = {"base": [], "head": []}
    env: dict = {}
    with tempfile.TemporaryDirectory() as tmp:
        trees = {}
        for side, commit in commits.items():
            trees[side] = Path(tmp) / side
            subprocess.run(["git", "clone", "-q", str(REPO), str(trees[side])], check=True)
            subprocess.run(["git", "checkout", "-q", commit], cwd=trees[side], check=True)
        for i in range(a.rounds):
            # Swap the order each round so neither side always runs second.
            for side in ("base", "head") if i % 2 == 0 else ("head", "base"):
                metrics, env = run_once(trees[side], a.mode, not a.skip_analytics, a.drain)
                runs[side].append(metrics)
                print(side, metrics, flush=True)

    for key in ("commit", "uncommitted_changes", "recorded_at"):
        env.pop(key, None)
    summary = {}
    for metric in runs["base"][0]:
        values = {side: [r[metric] for r in runs[side]] for side in runs}
        mid = {side: round(statistics.median(v), 2) for side, v in values.items()}
        overlap = max(min(values["base"]), min(values["head"])) <= min(
            max(values["base"]), max(values["head"]))
        summary[metric] = {
            **mid,
            "change_pct": round((mid["head"] / mid["base"] - 1) * 100, 1),
            "ranges_overlap": overlap,  # if true, treat the change as unproven
        }
    doc = {
        "recorded_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "commits": commits, "mode": a.mode, "rounds": a.rounds, "environment": env,
        "summary": summary, "runs": runs,
    }
    path = REPO / "benchmarks" / "results" / f"{a.label}.json"
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps(doc, indent=2) + "\n")
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()

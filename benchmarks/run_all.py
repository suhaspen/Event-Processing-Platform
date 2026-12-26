"""Build the benchmark stack, run every benchmark, then remove the stack and its volume."""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
COMPOSE = ["docker", "compose", "-p", "epp-bench", "-f", str(HERE.parent / "docker-compose.yml"),
           "-f", str(HERE / "docker-compose.bench.yml")]


def up(celery: bool) -> None:
    env = dict(os.environ)
    if not celery:
        env["BENCH_CELERY_BROKER_URL"] = ""
    subprocess.run([*COMPOSE, "up", "-d", "--build", "--wait"], check=True, env=env)
    deadline = time.time() + 60
    while time.time() < deadline:
        try:
            urllib.request.urlopen("http://127.0.0.1:18000/api/v1/health/ready", timeout=2)
            return
        except OSError:
            time.sleep(0.5)
    raise SystemExit("API did not become ready")


def bench(script: str, *args: str) -> None:
    subprocess.run([sys.executable, str(HERE / script), *args], check=True)


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--label", required=True, help="results go to benchmarks/results/<label>/")
    p.add_argument("--keep", action="store_true", help="leave the stack running")
    a = p.parse_args()
    try:
        up(celery=False)
        bench("bench_ingest.py", "--label", a.label, "--mode", "inline")
        up(celery=True)
        bench("bench_ingest.py", "--label", a.label, "--mode", "celery")
        bench("bench_idempotency.py", "--label", a.label)
        bench("bench_outbox.py", "--label", a.label)
        bench("bench_analytics.py", "--label", a.label)
    finally:
        if not a.keep:
            subprocess.run([*COMPOSE, "down", "-v"], check=False)


if __name__ == "__main__":
    main()

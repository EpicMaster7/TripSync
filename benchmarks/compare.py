"""Run unchanged baseline and current code with identical dependencies/services.
Requires DATABASE_URL (PostgreSQL) and REDIS_URL. Creates/drops isolated schemas.
"""

import argparse
import asyncio
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tarfile
import tempfile
import time
import uuid

import httpx
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from load import parser as load_parser, run


def execute(root, database, redis_url, label, connections, baseline, duration, output):
    engine = create_engine(database)
    schema = "bench_" + uuid.uuid4().hex
    with engine.begin() as db:
        db.execute(text(f"CREATE SCHEMA {schema}"))
    scoped = make_url(database).update_query_dict(
        {"options": f"-csearch_path={schema}"}
    )
    env = {
        **os.environ,
        "DATABASE_URL": scoped.render_as_string(hide_password=False),
        "REDIS_URL": redis_url,
        "REDIS_CHANNEL": schema,
        "SESSION_SECRET": "benchmark-only-secret-over-thirty-two-characters",
        "APP_ORIGIN": "http://localhost:5173",
        "LOG_LEVEL": "WARNING",
    }
    processes, logs, urls = [], [], []
    try:
        subprocess.run(
            [sys.executable, "-m", "alembic", "upgrade", "head"],
            cwd=root / "backend",
            env=env,
            check=True,
        )
        for i in range(2):
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]
            url = f"http://127.0.0.1:{port}"
            urls.append(url)
            log = (output / f"{label}-worker-{i}.log").open("w")
            logs.append(log)
            process = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "uvicorn",
                    "app.main:app",
                    "--host",
                    "127.0.0.1",
                    "--port",
                    str(port),
                    "--no-access-log",
                ],
                cwd=root / "backend",
                env=env,
                stdout=log,
                stderr=log,
            )
            processes.append(process)
            for _ in range(150):
                try:
                    if (
                        httpx.get(
                            url + ("/health" if baseline else "/ready")
                        ).status_code
                        == 200
                    ):
                        break
                except httpx.HTTPError:
                    pass
                time.sleep(0.1)
            else:
                raise RuntimeError("Worker failed to start; inspect benchmark logs")
        args = load_parser().parse_args(
            [
                "--urls",
                ",".join(urls),
                "--label",
                label,
                "--connections",
                str(connections),
                "--duration",
                str(duration),
            ]
            + (["--baseline"] if baseline else [])
        )
        report = asyncio.run(run(args))
        from redis import Redis

        with Redis.from_url(redis_url) as redis:
            report["environment"]["redis"] = redis.info("server")["redis_version"]
        report["environment"].update({"cpu_count": os.cpu_count(), "postgresql": None})
        with engine.connect() as db:
            report["environment"]["postgresql"] = db.scalar(text("SHOW server_version"))
        (output / f"{label}.json").write_text(json.dumps(report, indent=2) + "\n")
        print(
            label,
            json.dumps(
                {
                    "connections": report["connections"]["established"],
                    "delivery": report["delivery"],
                    "correctness": report["conflict_correctness"],
                }
            ),
            flush=True,
        )
        return report
    finally:
        for process in processes:
            process.terminate()
        for process in processes:
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        for log in logs:
            log.close()
        with engine.begin() as db:
            db.execute(text(f"DROP SCHEMA {schema} CASCADE"))
        engine.dispose()


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--baseline-ref", default="463b4c9")
    p.add_argument("--duration", type=float, default=20)
    p.add_argument("--output", type=Path, default=Path("benchmarks/results"))
    p.add_argument("--repeats", type=int, default=3)
    args = p.parse_args()
    root = Path(__file__).resolve().parents[1]
    args.output.mkdir(parents=True, exist_ok=True)
    database, redis_url = os.environ["DATABASE_URL"], os.environ["REDIS_URL"]
    with tempfile.TemporaryDirectory() as temp:
        baseline = Path(temp)
        archive = subprocess.check_output(
            ["git", "archive", args.baseline_ref], cwd=root
        )
        import io

        with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
            tar.extractall(baseline, filter="data")
        reports = []
        for trial in range(1, args.repeats + 1):
            # Alternate comparison order across trials to reduce systematic warmup bias.
            scenarios = [
                (baseline, "baseline-20", 20, True),
                (root, "improved-20", 20, False),
            ]
            if trial % 2 == 0:
                scenarios.reverse()
            scenarios.append((root, "improved-200", 200, False))
            for code, label, connections, is_baseline in scenarios:
                report = execute(
                    code,
                    database,
                    redis_url,
                    f"{label}-trial-{trial}",
                    connections,
                    is_baseline,
                    args.duration,
                    args.output,
                )
                report["revision"] = subprocess.check_output(
                    ["git", "rev-parse", args.baseline_ref if is_baseline else "HEAD"],
                    cwd=root,
                    text=True,
                ).strip()
                (args.output / f"{label}-trial-{trial}.json").write_text(
                    json.dumps(report, indent=2) + "\n"
                )
                reports.append(report)
        (args.output / "summary.json").write_text(json.dumps(reports, indent=2) + "\n")
        if any(
            not r["conflict_correctness"]
            or (
                r["label"].startswith("improved")
                and (
                    r["connections"]["failed"]
                    or r["writes"]["error_rate"]
                    or r["delivery"]["error_rate"]
                    or r["delivery"]["read_errors"]
                )
            )
            for r in reports
        ):
            raise SystemExit(
                "Improved correctness/delivery gate failed; inspect raw results"
            )


if __name__ == "__main__":
    main()

"""Real PostgreSQL + Redis + two independent Uvicorn processes, isolated schema."""

import os
from pathlib import Path
import socket
import subprocess
import sys
import time
import uuid

import httpx
import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url


@pytest.fixture(scope="session")
def cluster(tmp_path_factory):
    database = os.getenv("TEST_DATABASE_URL")
    redis_url = os.getenv("TEST_REDIS_URL")
    if not database or not redis_url:
        pytest.skip("Set TEST_DATABASE_URL and TEST_REDIS_URL to run real distributed integration tests")
    root = Path(__file__).resolve().parents[2]
    logs = tmp_path_factory.mktemp("workers")
    schema = "integration_" + uuid.uuid4().hex
    engine = create_engine(database)
    with engine.begin() as db:
        db.execute(text(f"CREATE SCHEMA {schema}"))
    scoped = make_url(database).update_query_dict({"options": f"-csearch_path={schema}"})
    env = {
        **os.environ,
        "DATABASE_URL": scoped.render_as_string(hide_password=False),
        "REDIS_URL": redis_url,
        "REDIS_CHANNEL": schema,
        "APP_ORIGIN": "http://localhost:5173",
        "SESSION_SECRET": "integration-only-secret-at-least-32-characters",
        "WS_RECONCILE_SECONDS": ".25",
        "LOG_LEVEL": "WARNING",
    }
    processes, handles, urls = [], [], []
    try:
        subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"], cwd=root / "backend", env=env, check=True)
        for index in range(2):
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]
            url = f"http://127.0.0.1:{port}"
            urls.append(url)
            handle = (logs / f"worker-{index}.log").open("w")
            handles.append(handle)
            processes.append(
                subprocess.Popen(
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
                    stdout=handle,
                    stderr=handle,
                )
            )
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline:
                try:
                    if httpx.get(url + "/ready").status_code == 200:
                        break
                except httpx.HTTPError:
                    pass
                time.sleep(0.1)
            else:
                raise RuntimeError((logs / f"worker-{index}.log").read_text())
        yield {
            "urls": urls,
            "database": scoped.render_as_string(hide_password=False),
            "env": env,
            "root": root,
            "processes": processes,
            "logs": logs,
        }
    finally:
        for process in processes:
            process.terminate()
        for process in processes:
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        for handle in handles:
            handle.close()
        with engine.begin() as db:
            db.execute(text(f"DROP SCHEMA {schema} CASCADE"))
        engine.dispose()

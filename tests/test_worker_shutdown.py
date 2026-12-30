"""Tests for graceful worker shutdown on SIGTERM and SIGINT."""

import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from sqlalchemy import text

from worker.app import reaper, worker

REPO_ROOT = Path(__file__).resolve().parents[1]


def _claim(db_engine, worker_session) -> dict:
    with db_engine.begin() as connection:
        connection.execute(
            text(
                """
                INSERT INTO jobs (prompt, next_attempt_at)
                VALUES ('shutdown test', now() - interval '1 minute')
                """
            )
        )
    job = worker_session.pick_one()
    assert job is not None
    return job


def _job(db_engine, job_id: int) -> dict:
    with db_engine.connect() as connection:
        return dict(
            connection.execute(
                text("SELECT * FROM jobs WHERE id = :id"), {"id": job_id}
            )
            .mappings()
            .one()
        )


def _background_threads() -> list[str]:
    return [
        thread.name
        for thread in threading.enumerate()
        if thread.name.startswith(("heartbeat-job-", "lease-reaper"))
    ]


class _FakeEngine:
    def __init__(self):
        self.disposed = False

    def dispose(self):
        self.disposed = True


@pytest.fixture
def fake_engine(monkeypatch):
    engine = _FakeEngine()
    monkeypatch.setattr(worker, "engine", engine)
    monkeypatch.setattr(reaper, "reap_expired", lambda: 0)
    return engine


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGINT])
def test_main_stops_on_signal_and_releases_resources(monkeypatch, fake_engine, signum):
    previous = signal.getsignal(signum)
    claims = []

    def _pick():
        claims.append(1)
        signal.raise_signal(signum)

    monkeypatch.setattr(worker, "pick_one", _pick)
    monkeypatch.setattr(worker.settings, "worker_poll_interval_sec", 30)

    started = time.monotonic()
    worker.main()

    assert time.monotonic() - started < 5
    assert len(claims) == 1
    assert fake_engine.disposed is True
    assert signal.getsignal(signum) == previous
    assert _background_threads() == []


def test_loop_does_not_claim_after_shutdown(monkeypatch):
    shutdown = worker.ShutdownSignal()
    claims = []

    def _pick():
        claims.append(1)
        return {"id": 1, "lease_token": "t", "attempts": 1}

    monkeypatch.setattr(worker, "pick_one", _pick)
    monkeypatch.setattr(worker, "process", lambda _job, stop: stop.request(15))

    worker._run_loop(shutdown)

    assert len(claims) == 1


def test_main_disposes_engine_when_loop_crashes(monkeypatch, fake_engine):
    def _crash(_shutdown):
        raise RuntimeError("boom")

    monkeypatch.setattr(worker, "_run_loop", _crash)

    with pytest.raises(RuntimeError, match="boom"):
        worker.main()

    assert fake_engine.disposed is True
    assert _background_threads() == []


def test_shutdown_during_polling_leaves_job_recoverable(
    db_engine, worker_session, monkeypatch
):
    job = _claim(db_engine, worker_session)
    shutdown = worker_session.ShutdownSignal()
    monkeypatch.setattr(worker_session.settings, "worker_comfy_poll_interval_sec", 30)

    def _fetch(_pid):
        shutdown.request(signal.SIGTERM)

    monkeypatch.setattr(worker_session, "submit_prompt", lambda _wf: "pid-stop")
    monkeypatch.setattr(worker_session, "fetch_history", _fetch)

    started = time.monotonic()
    worker_session.process(job, shutdown)

    assert time.monotonic() - started < 5
    row = _job(db_engine, job["id"])
    assert row["status"] == "processing"
    assert row["comfy_prompt_id"] == "pid-stop"
    assert str(row["lease_token"]) == job["lease_token"]
    assert row["lease_expires_at"] is not None
    assert row["finished_at"] is None
    assert _background_threads() == []

    with db_engine.begin() as connection:
        connection.execute(
            text("UPDATE jobs SET lease_expires_at = now() - interval '1 second'")
        )
    assert reaper.reap_expired() == 1
    assert _job(db_engine, job["id"])["status"] == "queued"


def test_shutdown_during_submit_still_saves_prompt_id(
    db_engine, worker_session, monkeypatch
):
    job = _claim(db_engine, worker_session)
    shutdown = worker_session.ShutdownSignal()

    def _submit(_wf):
        shutdown.request(signal.SIGTERM)
        return "pid-inflight"

    def _fail_if_polled(_pid):
        raise AssertionError("polling must not start after shutdown")

    monkeypatch.setattr(worker_session, "submit_prompt", _submit)
    monkeypatch.setattr(worker_session, "fetch_history", _fail_if_polled)

    worker_session.process(job, shutdown)

    row = _job(db_engine, job["id"])
    assert row["status"] == "processing"
    assert row["comfy_prompt_id"] == "pid-inflight"


def test_result_received_during_shutdown_is_saved(
    db_engine, worker_session, monkeypatch
):
    job = _claim(db_engine, worker_session)
    shutdown = worker_session.ShutdownSignal()

    def _fetch(_pid):
        shutdown.request(signal.SIGTERM)
        node = worker_session.settings.comfy_save_node_id
        return {"outputs": {node: {"images": [{"filename": "late.png"}]}}}

    monkeypatch.setattr(worker_session, "submit_prompt", lambda _wf: "pid-done")
    monkeypatch.setattr(worker_session, "fetch_history", _fetch)

    worker_session.process(job, shutdown)

    assert _job(db_engine, job["id"])["status"] == "done"


def test_worker_process_exits_cleanly_on_sigterm(db_engine):
    env = {
        **os.environ,
        "DATABASE_URL": db_engine.url.render_as_string(hide_password=False),
        "WORKER_POLL_INTERVAL_SEC": "30",
    }
    proc = subprocess.Popen(
        [sys.executable, "-m", "worker.app.worker"],
        cwd=REPO_ROOT,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        output = proc.stdout.readline()
        assert "worker started" in output
        while "reaper started" not in output:
            line = proc.stdout.readline()
            assert line, output
            output += line
        proc.send_signal(signal.SIGTERM)
        rest, _ = proc.communicate(timeout=10)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()

    assert proc.returncode == 0, output + rest
    assert "worker stopped" in rest

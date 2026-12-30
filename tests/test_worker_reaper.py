"""Tests for the expired-lease reaper and bounded retry policy."""

import logging
import threading
import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.exc import OperationalError

from worker.app import reaper, retry
from worker.app.comfy_client import ComfyError


@pytest.fixture(autouse=True)
def retry_policy(monkeypatch):
    monkeypatch.setattr(retry.settings, "worker_max_attempts", 3)
    monkeypatch.setattr(retry.settings, "worker_retry_backoff_base_sec", 60.0)
    monkeypatch.setattr(retry.settings, "worker_retry_backoff_max_sec", 200.0)


def _create_job(db_engine, *, attempts=1, expires_offset_sec=-5.0) -> tuple[int, str]:
    token = str(uuid.uuid4())
    now = datetime.now(UTC)
    with db_engine.begin() as connection:
        job_id = connection.execute(
            text(
                """
                INSERT INTO jobs (
                    prompt, status, lease_token, heartbeat_at,
                    lease_expires_at, attempts, started_at
                )
                VALUES (
                    'reaper test job', 'processing', CAST(:token AS uuid),
                    :now, :expires_at, :attempts, :now
                )
                RETURNING id
                """
            ),
            {
                "token": token,
                "now": now,
                "expires_at": now + timedelta(seconds=expires_offset_sec),
                "attempts": attempts,
            },
        ).scalar_one()
    return job_id, token


def _job(db_engine, job_id: int) -> dict:
    with db_engine.connect() as connection:
        return dict(
            connection.execute(
                text("SELECT * FROM jobs WHERE id = :id"), {"id": job_id}
            )
            .mappings()
            .one()
        )


def _http_error(status: int) -> httpx.HTTPStatusError:
    request = httpx.Request("POST", "http://comfyui/prompt")
    response = httpx.Response(status, request=request)
    return httpx.HTTPStatusError("http error", request=request, response=response)


@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        (httpx.ConnectError("refused"), True),
        (httpx.ReadTimeout("slow"), True),
        (TimeoutError("comfy timeout"), True),
        (OperationalError("UPDATE", {}, Exception("db down")), True),
        (_http_error(503), True),
        (_http_error(429), True),
        (_http_error(400), False),
        (_http_error(404), False),
        (ComfyError("no prompt_id"), False),
        (KeyError("3"), False),
        (ValueError("bad json"), False),
    ],
)
def test_is_retryable_classifies_errors(exc, expected):
    assert retry.is_retryable(exc) is expected


@pytest.mark.parametrize(
    ("attempts", "expected"),
    [(0, 60.0), (1, 60.0), (2, 120.0), (3, 200.0), (5000, 200.0)],
)
def test_backoff_grows_exponentially_up_to_limit(attempts, expected):
    assert retry.backoff_seconds(attempts) == expected


def test_reaper_requeues_expired_job_with_backoff(
    db_engine, worker_session, caplog, monkeypatch
):
    job_id, _ = _create_job(db_engine)
    before = datetime.now(UTC)
    monkeypatch.setattr(reaper.log, "disabled", False)

    with caplog.at_level(logging.WARNING, logger="worker.reaper"):
        assert reaper.reap_expired() == 1

    row = _job(db_engine, job_id)
    assert row["status"] == "queued"
    assert row["attempts"] == 1
    assert row["lease_token"] is None
    assert row["heartbeat_at"] is None
    assert row["lease_expires_at"] is None
    assert row["finished_at"] is None
    assert row["next_attempt_at"] >= before + timedelta(seconds=60)
    assert "lease expired" in row["error"]
    assert f"job {job_id} reaped -> queued" in caplog.text
    assert "lease expired" in caplog.text
    assert worker_session.pick_one() is None


def test_reaper_ignores_active_lease(db_engine, worker_session):
    job_id, token = _create_job(db_engine, expires_offset_sec=60)

    assert reaper.reap_expired() == 0

    row = _job(db_engine, job_id)
    assert row["status"] == "processing"
    assert str(row["lease_token"]) == token


def test_reaper_fails_job_when_attempts_exhausted(db_engine, worker_session):
    job_id, _ = _create_job(db_engine, attempts=3)

    assert reaper.reap_expired() == 1

    row = _job(db_engine, job_id)
    assert row["status"] == "failed"
    assert row["finished_at"] is not None
    assert row["lease_token"] is None
    assert "max attempts exhausted (3/3)" in row["error"]
    assert "lease expired" in row["error"]


def test_reaper_recovers_legacy_job_without_lease(db_engine, worker_session):
    with db_engine.begin() as connection:
        old_id, fresh_id = connection.execute(
            text(
                """
                INSERT INTO jobs (prompt, status, started_at)
                VALUES ('legacy', 'processing', now() - interval '1 hour'),
                       ('fresh', 'processing', now())
                RETURNING id
                """
            )
        ).scalars()

    assert reaper.reap_expired() == 1
    assert _job(db_engine, old_id)["status"] == "queued"
    assert _job(db_engine, fresh_id)["status"] == "processing"


def test_reaper_guard_rejects_renewed_lease_or_changed_token(db_engine, worker_session):
    renewed_id, renewed_token = _create_job(db_engine, expires_offset_sec=60)
    changed_id, _ = _create_job(db_engine)

    with reaper.SessionLocal() as db:
        assert (
            retry.retry_or_fail(
                db, renewed_id, renewed_token, 1, "stale", require_expired=True
            )
            is None
        )
        assert (
            retry.retry_or_fail(
                db, changed_id, str(uuid.uuid4()), 1, "stale", require_expired=True
            )
            is None
        )
        db.commit()

    assert _job(db_engine, renewed_id)["status"] == "processing"
    assert _job(db_engine, changed_id)["status"] == "processing"


def test_handle_failure_schedules_retry_for_transient_error(db_engine, worker_session):
    job_id, token = _create_job(db_engine, expires_offset_sec=60)

    worker_session.handle_failure(
        {"id": job_id, "lease_token": token, "attempts": 1},
        httpx.ConnectError("refused"),
    )

    row = _job(db_engine, job_id)
    assert row["status"] == "queued"
    assert "refused" in row["error"]
    assert row["next_attempt_at"] > datetime.now(UTC)


def test_handle_failure_fails_immediately_on_permanent_error(db_engine, worker_session):
    job_id, token = _create_job(db_engine, expires_offset_sec=60)

    worker_session.handle_failure(
        {"id": job_id, "lease_token": token, "attempts": 1},
        ComfyError("no prompt_id"),
    )

    row = _job(db_engine, job_id)
    assert row["status"] == "failed"
    assert "no prompt_id" in row["error"]


def test_schedule_retry_rejects_stale_token(db_engine, worker_session):
    job_id, token = _create_job(db_engine, expires_offset_sec=60)

    assert worker_session.schedule_retry(job_id, str(uuid.uuid4()), 1, "x") is None
    assert str(_job(db_engine, job_id)["lease_token"]) == token


def test_mark_done_clears_previous_retry_error(db_engine, worker_session):
    job_id, token = _create_job(db_engine, expires_offset_sec=60)
    with db_engine.begin() as connection:
        connection.execute(text("UPDATE jobs SET error = 'earlier failure'"))

    assert worker_session.mark_done(job_id, token, "pid", "ok.png") is True
    assert _job(db_engine, job_id)["error"] is None


def test_background_reaper_survives_errors_and_stops(monkeypatch):
    calls = []
    recovered = threading.Event()

    def _flaky_reap():
        calls.append(1)
        if len(calls) == 1:
            raise OperationalError("SELECT", {}, Exception("db down"))
        recovered.set()
        return 0

    monkeypatch.setattr(reaper, "reap_expired", _flaky_reap)
    monkeypatch.setattr(reaper.settings, "worker_reaper_interval_sec", 0.01)

    with reaper.background_reaper() as thread:
        assert recovered.wait(timeout=5)

    assert not thread.is_alive()

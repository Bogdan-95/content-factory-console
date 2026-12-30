"""Tests for worker lease heartbeat and background renewal."""

import threading
import time
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import text
from sqlalchemy.exc import OperationalError

from worker.app import worker


def _create_processing_job(
    db_engine,
    *,
    status: str = "processing",
    lease_token: str | None = None,
    heartbeat_offset_sec: float = -30.0,
    expires_offset_sec: float = 10.0,
) -> int:
    now = datetime.now(UTC)
    with db_engine.begin() as connection:
        return connection.execute(
            text(
                """
                INSERT INTO jobs (
                    prompt, status, lease_token, heartbeat_at, lease_expires_at
                )
                VALUES (
                    'heartbeat test job',
                    CAST(:status AS job_status),
                    CAST(:token AS uuid),
                    :heartbeat_at,
                    :lease_expires_at
                )
                RETURNING id
                """
            ),
            {
                "status": status,
                "token": lease_token,
                "heartbeat_at": now + timedelta(seconds=heartbeat_offset_sec),
                "lease_expires_at": now + timedelta(seconds=expires_offset_sec),
            },
        ).scalar_one()


def _get_lease_row(db_engine, job_id: int) -> dict:
    with db_engine.connect() as connection:
        return dict(
            connection.execute(
                text(
                    """
                    SELECT status, lease_token, heartbeat_at, lease_expires_at
                    FROM jobs
                    WHERE id = :id
                    """
                ),
                {"id": job_id},
            )
            .mappings()
            .one()
        )


def test_heartbeat_extends_active_lease(db_engine, worker_session):
    token = str(uuid.uuid4())
    job_id = _create_processing_job(db_engine, lease_token=token)
    before = _get_lease_row(db_engine, job_id)

    renewed = worker_session.heartbeat(job_id, token)

    assert renewed is True
    after = _get_lease_row(db_engine, job_id)
    assert after["heartbeat_at"] > before["heartbeat_at"]
    assert after["lease_expires_at"] > before["lease_expires_at"]


@pytest.mark.parametrize(
    ("status", "use_valid_token", "expires_offset_sec"),
    [
        ("processing", False, 30.0),
        ("processing", True, -5.0),
        ("queued", True, 30.0),
        ("done", True, 30.0),
        ("failed", True, 30.0),
    ],
)
def test_heartbeat_rejects_stale_expired_or_non_processing(
    db_engine,
    worker_session,
    status,
    use_valid_token,
    expires_offset_sec,
):
    actual_token = str(uuid.uuid4())
    job_id = _create_processing_job(
        db_engine,
        status=status,
        lease_token=actual_token if status == "processing" else None,
        expires_offset_sec=expires_offset_sec,
    )
    before = _get_lease_row(db_engine, job_id)
    token_to_send = actual_token if use_valid_token else str(uuid.uuid4())

    renewed = worker_session.heartbeat(job_id, token_to_send)

    assert renewed is False
    after = _get_lease_row(db_engine, job_id)
    assert after["heartbeat_at"] == before["heartbeat_at"]
    assert after["lease_expires_at"] == before["lease_expires_at"]


def test_heartbeat_handles_db_error_and_closes_session(monkeypatch):
    state = {"exited": False}

    class _FailingSession:
        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            state["exited"] = True
            return False

        def execute(self, *_args, **_kwargs):
            raise OperationalError("UPDATE jobs", {}, Exception("db unavailable"))

    monkeypatch.setattr(worker, "SessionLocal", _FailingSession)

    renewed = worker.heartbeat(1, str(uuid.uuid4()))

    assert renewed is False
    assert state["exited"] is True


def test_process_renews_lease_in_background_during_polling(
    client, db_engine, worker_session, monkeypatch
):
    headers = {"X-API-Key": "dev-local-key-change-me"}
    created = client.post("/generate", json={"prompt": "long render"}, headers=headers)
    assert created.status_code == 202

    job = worker_session.pick_one()
    assert job is not None

    monkeypatch.setattr(worker_session.settings, "worker_heartbeat_interval_sec", 0.05)
    monkeypatch.setattr(worker_session.settings, "worker_comfy_poll_interval_sec", 0.05)

    heartbeat_calls: list[bool] = []
    original_heartbeat = worker_session.heartbeat
    renewed = threading.Event()

    def _tracked_heartbeat(job_id: int, lease_token: str) -> bool:
        ok = original_heartbeat(job_id, lease_token)
        heartbeat_calls.append(ok)
        renewed.set()
        return ok

    poll_count = {"n": 0}
    calls_while_polling: list[bool] = []

    def _fake_fetch(_prompt_id: str):
        poll_count["n"] += 1
        if poll_count["n"] == 1:
            renewed.wait(timeout=5)
            return None
        calls_while_polling.extend(heartbeat_calls)
        return {"done": True}

    monkeypatch.setattr(worker_session, "heartbeat", _tracked_heartbeat)
    monkeypatch.setattr(worker_session, "submit_prompt", lambda _wf: "pid-bg-1")
    monkeypatch.setattr(worker_session, "fetch_history", _fake_fetch)
    monkeypatch.setattr(
        worker_session,
        "extract_filename",
        lambda entry, _node_id: "bg.png" if entry else None,
    )

    worker_session.process(job)

    assert len(calls_while_polling) >= 1
    assert all(calls_while_polling)
    final_row = _get_lease_row(db_engine, job["id"])
    assert final_row["status"] == "done"


def test_process_aborts_when_background_heartbeat_loses_lease(
    client, db_engine, worker_session, monkeypatch
):
    headers = {"X-API-Key": "dev-local-key-change-me"}
    created = client.post("/generate", json={"prompt": "stolen lease"}, headers=headers)
    assert created.status_code == 202

    job = worker_session.pick_one()
    assert job is not None

    monkeypatch.setattr(worker_session.settings, "worker_heartbeat_interval_sec", 0.05)
    monkeypatch.setattr(worker_session.settings, "worker_comfy_poll_interval_sec", 0.2)

    stolen_token = str(uuid.uuid4())

    def _steal_during_poll(_prompt_id: str):
        with db_engine.begin() as connection:
            connection.execute(
                text(
                    "UPDATE jobs SET lease_token = CAST(:token AS uuid) WHERE id = :id"
                ),
                {"token": stolen_token, "id": job["id"]},
            )
        time.sleep(0.15)
        return {"done": True}

    monkeypatch.setattr(worker_session, "submit_prompt", lambda _wf: "pid-stolen")
    monkeypatch.setattr(worker_session, "fetch_history", _steal_during_poll)
    monkeypatch.setattr(
        worker_session,
        "extract_filename",
        lambda entry, _node_id: "should_not_save.png" if entry else None,
    )

    worker_session.process(job)

    row = _get_lease_row(db_engine, job["id"])
    assert row["status"] == "processing"
    assert str(row["lease_token"]) == stolen_token

"""Regression tests for worker job-state and lease_token guards."""

import uuid

import pytest
from sqlalchemy import text


def _create_job(
    db_engine,
    status: str,
    lease_token: str | None = None,
) -> int:
    with db_engine.begin() as connection:
        return connection.execute(
            text(
                """
                INSERT INTO jobs (prompt, status, lease_token)
                VALUES (:prompt, CAST(:status AS job_status), CAST(:token AS uuid))
                RETURNING id
                """
            ),
            {
                "prompt": f"test job in {status}",
                "status": status,
                "token": lease_token,
            },
        ).scalar_one()


def _job_state(db_engine, job_id: int) -> dict:
    with db_engine.connect() as connection:
        return dict(
            connection.execute(
                text(
                    """
                    SELECT status, comfy_prompt_id, error,
                           lease_token, heartbeat_at, lease_expires_at
                    FROM jobs
                    WHERE id = :id
                    """
                ),
                {"id": job_id},
            )
            .mappings()
            .one()
        )


def _result_count(db_engine, job_id: int) -> int:
    with db_engine.connect() as connection:
        return connection.execute(
            text("SELECT count(*) FROM job_results WHERE job_id = :id"),
            {"id": job_id},
        ).scalar_one()


@pytest.mark.parametrize(
    ("status", "expected_saved"),
    [
        ("processing", True),
        ("queued", False),
        ("done", False),
        ("failed", False),
    ],
)
def test_save_prompt_id_only_updates_processing_jobs(
    db_engine, worker_session, status, expected_saved
):
    token = str(uuid.uuid4())
    job_id = _create_job(
        db_engine,
        status,
        lease_token=token if status == "processing" else None,
    )

    saved = worker_session.save_prompt_id(job_id, token, "comfy-prompt-123")

    assert saved is expected_saved
    state = _job_state(db_engine, job_id)
    assert state["status"] == status
    assert state["comfy_prompt_id"] == ("comfy-prompt-123" if expected_saved else None)


@pytest.mark.parametrize("status", ["queued", "done", "failed"])
def test_mark_done_does_not_overwrite_non_processing_jobs(
    db_engine, worker_session, status
):
    token = str(uuid.uuid4())
    job_id = _create_job(db_engine, status)

    updated = worker_session.mark_done(job_id, token, "comfy-prompt-456", "result.png")

    assert updated is False
    assert _job_state(db_engine, job_id)["status"] == status
    assert _result_count(db_engine, job_id) == 0


@pytest.mark.parametrize("status", ["queued", "done", "failed"])
def test_mark_failed_does_not_overwrite_non_processing_jobs(
    db_engine, worker_session, status
):
    token = str(uuid.uuid4())
    job_id = _create_job(db_engine, status)

    updated = worker_session.mark_failed(job_id, token, "late worker error")

    assert updated is False
    state = _job_state(db_engine, job_id)
    assert state["status"] == status
    assert state["error"] is None


def test_mark_done_updates_processing_job_and_clears_lease(db_engine, worker_session):
    token = str(uuid.uuid4())
    job_id = _create_job(db_engine, "processing", lease_token=token)

    updated = worker_session.mark_done(job_id, token, "comfy-prompt-789", "result.png")

    assert updated is True
    state = _job_state(db_engine, job_id)
    assert state["status"] == "done"
    assert state["comfy_prompt_id"] == "comfy-prompt-789"
    assert state["lease_token"] is None
    assert state["heartbeat_at"] is None
    assert state["lease_expires_at"] is None
    assert _result_count(db_engine, job_id) == 1


def test_mark_failed_updates_processing_job_and_clears_lease(db_engine, worker_session):
    token = str(uuid.uuid4())
    job_id = _create_job(db_engine, "processing", lease_token=token)

    updated = worker_session.mark_failed(job_id, token, "ComfyUI failed")

    assert updated is True
    state = _job_state(db_engine, job_id)
    assert state["status"] == "failed"
    assert state["error"] == "ComfyUI failed"
    assert state["lease_token"] is None
    assert state["heartbeat_at"] is None
    assert state["lease_expires_at"] is None


def test_stale_lease_token_cannot_mutate_processing_job(db_engine, worker_session):
    active_token = str(uuid.uuid4())
    stale_token = str(uuid.uuid4())
    job_id = _create_job(db_engine, "processing", lease_token=active_token)

    assert worker_session.save_prompt_id(job_id, stale_token, "stale-pid") is False
    assert (
        worker_session.mark_done(job_id, stale_token, "stale-pid", "stale.png") is False
    )
    assert worker_session.mark_failed(job_id, stale_token, "stale error") is False

    state = _job_state(db_engine, job_id)
    assert state["status"] == "processing"
    assert str(state["lease_token"]) == active_token
    assert state["comfy_prompt_id"] is None
    assert state["error"] is None
    assert _result_count(db_engine, job_id) == 0


def test_process_stops_immediately_when_lease_is_lost(
    client, db_engine, worker_session, monkeypatch
):
    headers = {"X-API-Key": "dev-local-key-change-me"}
    created = client.post("/generate", json={"prompt": "lease loss"}, headers=headers)
    assert created.status_code == 202

    job = worker_session.pick_one()
    assert job is not None

    def _fake_submit(_workflow: dict) -> str:
        new_token = str(uuid.uuid4())
        with db_engine.begin() as connection:
            connection.execute(
                text(
                    "UPDATE jobs SET lease_token = CAST(:token AS uuid) WHERE id = :id"
                ),
                {"token": new_token, "id": job["id"]},
            )
        return "prompt-after-steal"

    def _fail_if_polled(_prompt_id: str):
        raise AssertionError("fetch_history should not be called after lease loss")

    monkeypatch.setattr(worker_session, "submit_prompt", _fake_submit)
    monkeypatch.setattr(worker_session, "fetch_history", _fail_if_polled)

    worker_session.process(job)

    state = _job_state(db_engine, job["id"])
    assert state["status"] == "processing"
    assert state["comfy_prompt_id"] is None


@pytest.mark.parametrize("status", ["queued", "done", "failed"])
def test_schedule_retry_does_not_overwrite_non_processing_jobs(
    db_engine, worker_session, status
):
    token = str(uuid.uuid4())
    job_id = _create_job(db_engine, status, lease_token=token)

    assert worker_session.schedule_retry(job_id, token, 1, "late retry") is None
    assert worker_session.schedule_retry(job_id, token, 1000, "late retry") is None

    state = _job_state(db_engine, job_id)
    assert state["status"] == status
    assert state["error"] is None


@pytest.mark.parametrize("attempts", [1, 1000])
def test_stale_lease_token_cannot_schedule_retry(db_engine, worker_session, attempts):
    active_token = str(uuid.uuid4())
    job_id = _create_job(db_engine, "processing", lease_token=active_token)

    result = worker_session.schedule_retry(
        job_id, str(uuid.uuid4()), attempts, "stale retry"
    )

    assert result is None
    state = _job_state(db_engine, job_id)
    assert state["status"] == "processing"
    assert str(state["lease_token"]) == active_token
    assert state["error"] is None


def test_completion_is_applied_only_once(db_engine, worker_session):
    token = str(uuid.uuid4())
    job_id = _create_job(db_engine, "processing", lease_token=token)

    assert worker_session.mark_done(job_id, token, "pid-1", "first.png") is True
    assert worker_session.mark_done(job_id, token, "pid-2", "second.png") is False
    assert worker_session.mark_failed(job_id, token, "late error") is False
    assert worker_session.save_prompt_id(job_id, token, "pid-2") is False

    state = _job_state(db_engine, job_id)
    assert state["status"] == "done"
    assert state["comfy_prompt_id"] == "pid-1"
    assert state["error"] is None
    assert _result_count(db_engine, job_id) == 1

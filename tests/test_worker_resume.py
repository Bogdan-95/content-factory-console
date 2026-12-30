"""Tests for resuming ComfyUI polling by a saved comfy_prompt_id."""

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.exc import OperationalError

from worker.app import comfy_client
from worker.app.comfy_client import ComfyError


def _done_entry(filename: str = "result.png") -> dict:
    return {
        "outputs": {"9": {"images": [{"filename": filename}]}},
        "status": {"status_str": "success", "completed": True},
    }


@pytest.fixture
def worker(worker_session, monkeypatch):
    monkeypatch.setattr(worker_session.settings, "worker_comfy_poll_interval_sec", 0)
    monkeypatch.setattr(worker_session.settings, "comfy_save_node_id", "9")
    return worker_session


def _claim(db_engine, worker, prompt_id: str | None = "saved-pid") -> dict:
    with db_engine.begin() as connection:
        connection.execute(
            text(
                """
                INSERT INTO jobs (prompt, comfy_prompt_id, next_attempt_at)
                VALUES ('resume test', :pid, now() - interval '1 minute')
                """
            ),
            {"pid": prompt_id},
        )
    job = worker.pick_one()
    assert job is not None
    return job


def _job(db_engine, job_id: int) -> dict:
    with db_engine.connect() as connection:
        return dict(
            connection.execute(
                text(
                    """
                    SELECT j.status, j.comfy_prompt_id, j.error, r.filename
                    FROM jobs j LEFT JOIN job_results r ON r.job_id = j.id
                    WHERE j.id = :id
                    """
                ),
                {"id": job_id},
            )
            .mappings()
            .one()
        )


def _forbid_submit(_workflow):
    raise AssertionError("submit_prompt must not be called for a saved prompt")


def _scripted(responses):
    calls = []
    remaining = iter(responses)

    def _fetch(prompt_id):
        calls.append(prompt_id)
        response = next(remaining)
        if isinstance(response, Exception):
            raise response
        return response

    return _fetch, calls


def test_new_job_submits_once_and_saves_prompt_id(db_engine, worker, monkeypatch):
    job = _claim(db_engine, worker, prompt_id=None)
    submitted = []
    monkeypatch.setattr(
        worker, "submit_prompt", lambda wf: submitted.append(wf) or "new-pid"
    )
    monkeypatch.setattr(worker, "fetch_history", lambda _pid: _done_entry())

    worker.process(job)

    assert len(submitted) == 1
    row = _job(db_engine, job["id"])
    assert row["status"] == "done"
    assert row["comfy_prompt_id"] == "new-pid"


def test_resume_finished_prompt_without_resubmitting(db_engine, worker, monkeypatch):
    job = _claim(db_engine, worker)
    fetch, calls = _scripted([_done_entry("saved.png")])
    monkeypatch.setattr(worker, "submit_prompt", _forbid_submit)
    monkeypatch.setattr(worker, "fetch_history", fetch)

    worker.process(job)

    assert calls == ["saved-pid"]
    row = _job(db_engine, job["id"])
    assert row["status"] == "done"
    assert row["filename"] == "saved.png"


def test_resume_running_prompt_keeps_polling(db_engine, worker, monkeypatch):
    job = _claim(db_engine, worker)
    fetch, calls = _scripted([None, None, _done_entry()])
    monkeypatch.setattr(worker, "submit_prompt", _forbid_submit)
    monkeypatch.setattr(worker, "fetch_history", fetch)
    monkeypatch.setattr(worker, "is_prompt_queued", lambda _pid: True)

    worker.process(job)

    assert calls == ["saved-pid"] * 3
    assert _job(db_engine, job["id"])["status"] == "done"


def test_resume_rechecks_history_after_prompt_leaves_queue(
    db_engine, worker, monkeypatch
):
    job = _claim(db_engine, worker)
    fetch, _ = _scripted([None, _done_entry()])
    monkeypatch.setattr(worker, "submit_prompt", _forbid_submit)
    monkeypatch.setattr(worker, "fetch_history", fetch)
    monkeypatch.setattr(worker, "is_prompt_queued", lambda _pid: False)

    worker.process(job)

    assert _job(db_engine, job["id"])["status"] == "done"


def test_resume_missing_prompt_fails_without_resubmitting(
    db_engine, worker, monkeypatch
):
    job = _claim(db_engine, worker)
    monkeypatch.setattr(worker, "submit_prompt", _forbid_submit)
    monkeypatch.setattr(worker, "fetch_history", lambda _pid: None)
    monkeypatch.setattr(worker, "is_prompt_queued", lambda _pid: False)

    with pytest.raises(ComfyError, match="not found") as excinfo:
        worker.process(job)
    worker.handle_failure(job, excinfo.value)

    row = _job(db_engine, job["id"])
    assert row["status"] == "failed"
    assert row["comfy_prompt_id"] == "saved-pid"
    assert "not found in history or queue" in row["error"]


@pytest.mark.parametrize(
    ("status", "message"),
    [
        ({"status_str": "error", "completed": False}, "failed during execution"),
        ({"status_str": "success", "completed": True}, "without output image"),
    ],
)
def test_finished_prompt_without_result_is_permanent_error(
    db_engine, worker, monkeypatch, status, message
):
    job = _claim(db_engine, worker)
    monkeypatch.setattr(worker, "submit_prompt", _forbid_submit)
    monkeypatch.setattr(
        worker, "fetch_history", lambda _pid: {"outputs": {}, "status": status}
    )

    with pytest.raises(ComfyError, match=message):
        worker.process(job)


def test_short_comfy_outage_is_tolerated(db_engine, worker, monkeypatch):
    job = _claim(db_engine, worker)
    fetch, _ = _scripted([httpx.ConnectError("down"), _done_entry()])
    monkeypatch.setattr(worker, "submit_prompt", _forbid_submit)
    monkeypatch.setattr(worker, "fetch_history", fetch)

    worker.process(job)

    assert _job(db_engine, job["id"])["status"] == "done"


def test_unavailable_comfy_schedules_retry_and_keeps_prompt_id(
    db_engine, worker, monkeypatch
):
    job = _claim(db_engine, worker)
    fetch, calls = _scripted(
        [httpx.ConnectError("down")] * worker.MAX_CONSECUTIVE_POLL_ERRORS
    )
    monkeypatch.setattr(worker, "submit_prompt", _forbid_submit)
    monkeypatch.setattr(worker, "fetch_history", fetch)

    with pytest.raises(httpx.ConnectError) as excinfo:
        worker.process(job)
    worker.handle_failure(job, excinfo.value)

    assert len(calls) == worker.MAX_CONSECUTIVE_POLL_ERRORS
    row = _job(db_engine, job["id"])
    assert row["status"] == "queued"
    assert row["comfy_prompt_id"] == "saved-pid"


def test_save_prompt_id_does_not_overwrite_existing(db_engine, worker):
    job = _claim(db_engine, worker)

    assert worker.save_prompt_id(job["id"], job["lease_token"], "other") is False
    assert worker.save_prompt_id(job["id"], job["lease_token"], "saved-pid") is True
    assert _job(db_engine, job["id"])["comfy_prompt_id"] == "saved-pid"


def test_save_prompt_id_retries_transient_db_error(db_engine, worker, monkeypatch):
    job = _claim(db_engine, worker, prompt_id=None)
    original_save = worker.save_prompt_id
    attempts = []

    def _flaky_save(*args):
        attempts.append(args)
        if len(attempts) == 1:
            raise OperationalError("UPDATE", {}, Exception("db down"))
        return original_save(*args)

    monkeypatch.setattr(worker, "save_prompt_id", _flaky_save)
    monkeypatch.setattr(worker, "submit_prompt", lambda _wf: "new-pid")
    monkeypatch.setattr(worker, "fetch_history", lambda _pid: _done_entry())

    worker.process(job)

    assert len(attempts) == 2
    assert _job(db_engine, job["id"])["comfy_prompt_id"] == "new-pid"


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ({"queue_running": [[0, "pid", {}, {}, []]], "queue_pending": []}, True),
        ({"queue_running": [], "queue_pending": [[1, "pid", {}, {}, []]]}, True),
        ({"queue_running": [[0, "other"]], "queue_pending": []}, False),
        ({}, False),
    ],
)
def test_is_prompt_queued_reads_comfy_queue(monkeypatch, payload, expected):
    real_client = httpx.Client

    def _handler(request):
        assert request.url.path == "/queue"
        return httpx.Response(200, json=payload)

    monkeypatch.setattr(
        comfy_client.httpx,
        "Client",
        lambda **kwargs: real_client(transport=httpx.MockTransport(_handler), **kwargs),
    )

    assert comfy_client.is_prompt_queued("pid") is expected

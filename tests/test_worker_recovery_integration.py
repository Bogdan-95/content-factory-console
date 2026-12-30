"""End-to-end PostgreSQL tests for lease, heartbeat, reaper and retries."""

import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager

import httpx
import pytest
from sqlalchemy import text

from worker.app import comfy_client, reaper

TIMEOUT = 10


class FakeComfy:
    """In-memory ComfyUI served through httpx.MockTransport."""

    def __init__(self):
        self.submitted: list[str] = []
        self.polled: list[str] = []
        self.history: dict[str, dict] = {}
        self.running: set[str] = set()
        self.auto_finish = True
        self.unavailable = False
        self.on_poll = None

    def finish(self, prompt_id: str) -> None:
        self.running.discard(prompt_id)
        self.history[prompt_id] = {
            "outputs": {"9": {"images": [{"filename": f"{prompt_id}.png"}]}},
            "status": {"status_str": "success", "completed": True},
        }

    def handle(self, request: httpx.Request) -> httpx.Response:
        if self.unavailable:
            raise httpx.ConnectError("comfy unavailable", request=request)
        path = request.url.path
        if request.method == "POST" and path == "/prompt":
            prompt_id = f"pid-{len(self.submitted) + 1}"
            self.submitted.append(prompt_id)
            self.running.add(prompt_id)
            if self.auto_finish:
                self.finish(prompt_id)
            return httpx.Response(200, json={"prompt_id": prompt_id})
        if path == "/queue":
            running = [[i, pid, {}, {}, []] for i, pid in enumerate(self.running)]
            return httpx.Response(
                200, json={"queue_running": running, "queue_pending": []}
            )
        if path.startswith("/history/"):
            prompt_id = path.removeprefix("/history/")
            self.polled.append(prompt_id)
            if self.on_poll:
                self.on_poll(prompt_id)
            entry = self.history.get(prompt_id)
            return httpx.Response(200, json={prompt_id: entry} if entry else {})
        return httpx.Response(404)


@pytest.fixture
def comfy(monkeypatch):
    fake = FakeComfy()
    real_client = httpx.Client
    monkeypatch.setattr(
        comfy_client.httpx,
        "Client",
        lambda **kwargs: real_client(
            transport=httpx.MockTransport(fake.handle), **kwargs
        ),
    )
    return fake


@pytest.fixture
def worker(worker_session, monkeypatch):
    overrides = {
        "comfy_save_node_id": "9",
        "worker_comfy_poll_interval_sec": 0,
        "worker_comfy_timeout_sec": 30,
        "worker_lease_ttl_sec": 90,
        "worker_heartbeat_interval_sec": 30,
        "worker_max_attempts": 3,
        "worker_retry_backoff_base_sec": 60.0,
        "worker_retry_backoff_max_sec": 600.0,
    }
    for name, value in overrides.items():
        monkeypatch.setattr(worker_session.settings, name, value)
    return worker_session


def _execute(db_engine, sql: str, **params):
    with db_engine.begin() as connection:
        connection.execute(text(sql), params)


def _enqueue(db_engine, count: int = 1) -> list[int]:
    with db_engine.begin() as connection:
        return list(
            connection.execute(
                text(
                    """
                    INSERT INTO jobs (prompt, next_attempt_at)
                    SELECT 'job ' || n, now() - interval '1 minute'
                    FROM generate_series(1, :count) AS n
                    RETURNING id
                    """
                ),
                {"count": count},
            ).scalars()
        )


def _job(db_engine, job_id: int) -> dict:
    with db_engine.connect() as connection:
        return dict(
            connection.execute(
                text(
                    """
                    SELECT j.*, r.filename,
                           EXTRACT(EPOCH FROM j.next_attempt_at - clock_timestamp())
                               AS retry_in
                    FROM jobs j LEFT JOIN job_results r ON r.job_id = j.id
                    WHERE j.id = :id
                    """
                ),
                {"id": job_id},
            )
            .mappings()
            .one()
        )


def _expire_lease(db_engine, job_id: int) -> None:
    _execute(
        db_engine,
        "UPDATE jobs SET lease_expires_at = now() - interval '1 second' WHERE id = :id",
        id=job_id,
    )


def _skip_backoff(db_engine, job_id: int) -> None:
    _execute(
        db_engine,
        "UPDATE jobs SET next_attempt_at = now() - interval '1 minute' WHERE id = :id",
        id=job_id,
    )


def _run_once(worker) -> dict | None:
    job = worker.pick_one()
    if job is None:
        return None
    try:
        worker.process(job)
    except (httpx.HTTPError, TimeoutError, comfy_client.ComfyError) as exc:
        worker.handle_failure(job, exc)
    return job


def _concurrently(*funcs):
    barrier = threading.Barrier(len(funcs))

    def _call(func):
        barrier.wait(timeout=TIMEOUT)
        return func()

    with ThreadPoolExecutor(max_workers=len(funcs)) as pool:
        return list(pool.map(_call, funcs))


@contextmanager
def _paused_before_commit(monkeypatch, module, action):
    """Run action in a thread and hold its transaction open before commit."""
    original = module.SessionLocal
    reached, release = threading.Event(), threading.Event()
    outcome = {}

    @contextmanager
    def _session():
        with original() as db:
            if threading.current_thread() is thread:
                commit = db.commit

                def _paused_commit():
                    reached.set()
                    assert release.wait(TIMEOUT)
                    commit()

                db.commit = _paused_commit
            yield db

    thread = threading.Thread(target=lambda: outcome.update(value=action()))
    monkeypatch.setattr(module, "SessionLocal", _session)
    thread.start()
    try:
        assert reached.wait(TIMEOUT)
        yield outcome
    finally:
        release.set()
        thread.join(TIMEOUT)
        monkeypatch.setattr(module, "SessionLocal", original)


def _assert_consistent(row: dict) -> None:
    lease = (row["lease_token"], row["heartbeat_at"], row["lease_expires_at"])
    if row["status"] == "processing":
        assert all(value is not None for value in lease)
    else:
        assert all(value is None for value in lease)
    assert (row["filename"] is not None) == (row["status"] == "done")
    assert (row["finished_at"] is not None) == (row["status"] in {"done", "failed"})


def test_concurrent_workers_never_share_a_job(db_engine, worker):
    ids = _enqueue(db_engine, 20)

    def _drain():
        claimed = []
        while job := worker.pick_one():
            claimed.append(job["id"])
        return claimed

    claimed = [job_id for batch in _concurrently(*[_drain] * 4) for job_id in batch]

    assert sorted(claimed) == sorted(ids)


def test_claim_does_not_hold_locks_during_comfy_calls(db_engine, worker, comfy):
    (job_id,) = _enqueue(db_engine)
    locked = []

    def _probe(_pid):
        with db_engine.begin() as connection:
            locked.append(
                connection.execute(
                    text("SELECT id FROM jobs WHERE id = :id FOR UPDATE NOWAIT"),
                    {"id": job_id},
                ).scalar_one()
            )

    comfy.on_poll = _probe
    _run_once(worker)

    assert locked == [job_id]
    assert _job(db_engine, job_id)["status"] == "done"


def test_heartbeat_protects_long_job_from_reaper(db_engine, worker, comfy, monkeypatch):
    (job_id,) = _enqueue(db_engine)
    job = worker.pick_one()
    _execute(
        db_engine,
        "UPDATE jobs SET lease_expires_at = now() + interval '20 seconds'",
    )
    monkeypatch.setattr(worker.settings, "worker_heartbeat_interval_sec", 0.01)

    renewed = threading.Event()
    original_heartbeat = worker.heartbeat

    def _tracked_heartbeat(*args):
        ok = original_heartbeat(*args)
        if ok:
            renewed.set()
        return ok

    observed = {}

    def _advance_time(pid):
        assert renewed.wait(TIMEOUT)
        # Simulate 40 seconds passing: past the original lease, within the renewed one.
        _execute(
            db_engine,
            "UPDATE jobs SET lease_expires_at = lease_expires_at - interval '40 seconds'",
        )
        observed["reaped"] = reaper.reap_expired()
        observed["row"] = _job(db_engine, job_id)
        comfy.finish(pid)

    monkeypatch.setattr(worker, "heartbeat", _tracked_heartbeat)
    comfy.auto_finish = False
    comfy.on_poll = _advance_time

    worker.process(job)

    assert observed["reaped"] == 0
    assert str(observed["row"]["lease_token"]) == job["lease_token"]
    assert _job(db_engine, job_id)["status"] == "done"


def test_crashed_worker_job_is_recovered_and_old_owner_is_fenced(
    db_engine, worker, comfy
):
    (job_id,) = _enqueue(db_engine)
    old = worker.pick_one()

    _expire_lease(db_engine, job_id)
    assert worker.heartbeat(job_id, old["lease_token"]) is False
    assert reaper.reap_expired() == 1

    def _assert_fenced():
        before = _job(db_engine, job_id)
        token = old["lease_token"]
        assert worker.heartbeat(job_id, token) is False
        assert worker.save_prompt_id(job_id, token, "stale") is False
        assert worker.mark_done(job_id, token, "stale", "stale.png") is False
        assert worker.mark_failed(job_id, token, "stale") is False
        assert worker.schedule_retry(job_id, token, 1, "stale") is None
        after = _job(db_engine, job_id)
        before.pop("retry_in")
        after.pop("retry_in")
        assert after == before

    _assert_fenced()

    _skip_backoff(db_engine, job_id)
    new = worker.pick_one()
    assert new["id"] == job_id
    assert new["lease_token"] != old["lease_token"]
    assert new["attempts"] == 2

    _assert_fenced()

    worker.process(new)
    row = _job(db_engine, job_id)
    assert row["status"] == "done"
    assert row["filename"] == "pid-1.png"
    assert row["error"] is None
    _assert_consistent(row)


def test_repeated_crashes_follow_backoff_and_attempt_limit(db_engine, worker):
    (job_id,) = _enqueue(db_engine)

    for attempt, expected_delay in ((1, 60), (2, 120)):
        job = worker.pick_one()
        assert job["attempts"] == attempt
        _expire_lease(db_engine, job_id)
        assert reaper.reap_expired() == 1

        row = _job(db_engine, job_id)
        assert row["status"] == "queued"
        assert expected_delay - 15 < row["retry_in"] <= expected_delay + 5
        assert worker.pick_one() is None
        _skip_backoff(db_engine, job_id)

    assert worker.pick_one()["attempts"] == 3
    _expire_lease(db_engine, job_id)
    assert reaper.reap_expired() == 1

    row = _job(db_engine, job_id)
    assert row["status"] == "failed"
    assert row["attempts"] == 3
    assert "max attempts exhausted (3/3)" in row["error"]
    _assert_consistent(row)
    _skip_backoff(db_engine, job_id)
    assert worker.pick_one() is None


def test_recovered_job_resumes_polling_without_second_submit(db_engine, worker, comfy):
    (job_id,) = _enqueue(db_engine)
    comfy.auto_finish = False
    shutdown = worker.ShutdownSignal()
    comfy.on_poll = lambda _pid: shutdown.request(15)

    worker.process(worker.pick_one(), shutdown)
    assert _job(db_engine, job_id)["status"] == "processing"

    _expire_lease(db_engine, job_id)
    assert reaper.reap_expired() == 1
    _skip_backoff(db_engine, job_id)

    comfy.polled.clear()

    def _finish_on_third_poll(pid):
        if len(comfy.polled) == 3:
            comfy.finish(pid)

    comfy.on_poll = _finish_on_third_poll
    job = _run_once(worker)

    assert job["comfy_prompt_id"] == "pid-1"
    assert comfy.submitted == ["pid-1"]
    assert comfy.polled == ["pid-1"] * 3
    row = _job(db_engine, job_id)
    assert row["status"] == "done"
    assert row["attempts"] == 2
    _assert_consistent(row)


def test_comfy_outage_is_retried_then_job_completes(db_engine, worker, comfy):
    (job_id,) = _enqueue(db_engine)
    comfy.auto_finish = False

    def _go_down(_pid):
        comfy.unavailable = True
        raise httpx.ConnectError("comfy unavailable")

    comfy.on_poll = _go_down
    _run_once(worker)

    row = _job(db_engine, job_id)
    assert row["status"] == "queued"
    assert row["comfy_prompt_id"] == "pid-1"
    assert worker.pick_one() is None

    comfy.unavailable = False
    comfy.on_poll = None
    comfy.finish("pid-1")
    _skip_backoff(db_engine, job_id)
    _run_once(worker)

    assert comfy.submitted == ["pid-1"]
    assert _job(db_engine, job_id)["status"] == "done"


def test_reaper_skips_row_locked_by_in_flight_completion(
    db_engine, worker, monkeypatch
):
    (job_id,) = _enqueue(db_engine)
    job = worker.pick_one()
    _expire_lease(db_engine, job_id)

    def _complete():
        return worker.mark_done(job_id, job["lease_token"], "pid", "done.png")

    with (
        ThreadPoolExecutor(max_workers=1) as pool,
        _paused_before_commit(monkeypatch, worker, _complete) as outcome,
    ):
        assert pool.submit(reaper.reap_expired).result(TIMEOUT) == 0

    assert outcome["value"] is True
    assert reaper.reap_expired() == 0
    row = _job(db_engine, job_id)
    assert row["status"] == "done"
    _assert_consistent(row)


def test_concurrent_reapers_recover_each_job_once(db_engine, worker, monkeypatch):
    first, second = _enqueue(db_engine, 2)
    worker.pick_one()
    worker.pick_one()
    _expire_lease(db_engine, first)

    with (
        ThreadPoolExecutor(max_workers=1) as pool,
        _paused_before_commit(monkeypatch, reaper, reaper.reap_expired) as outcome,
    ):
        _expire_lease(db_engine, second)
        assert pool.submit(reaper.reap_expired).result(TIMEOUT) == 1

    assert outcome["value"] == 1
    for job_id in (first, second):
        row = _job(db_engine, job_id)
        assert row["status"] == "queued"
        _assert_consistent(row)


def test_completion_blocked_by_reaper_is_rejected(db_engine, worker, monkeypatch):
    (job_id,) = _enqueue(db_engine)
    job = worker.pick_one()
    _expire_lease(db_engine, job_id)

    with ThreadPoolExecutor(max_workers=1) as pool:
        with _paused_before_commit(monkeypatch, reaper, reaper.reap_expired):
            completion = pool.submit(
                worker.mark_done, job_id, job["lease_token"], "pid", "late.png"
            )
            _wait_for_lock_waiter(db_engine)
            assert not completion.done()
        assert completion.result(TIMEOUT) is False

    row = _job(db_engine, job_id)
    assert row["status"] == "queued"
    _assert_consistent(row)


def _wait_for_lock_waiter(db_engine) -> None:
    pause = threading.Event()
    for _ in range(500):
        with db_engine.connect() as connection:
            waiting = connection.execute(
                text(
                    """
                    SELECT count(*) FROM pg_stat_activity
                    WHERE datname = current_database() AND wait_event_type = 'Lock'
                    """
                )
            ).scalar_one()
        if waiting:
            return
        pause.wait(0.01)
    raise AssertionError("no transaction is waiting for a row lock")


def test_racing_heartbeat_reaper_and_completion_stay_consistent(db_engine, worker):
    for index in range(10):
        (job_id,) = _enqueue(db_engine)
        job = worker.pick_one()
        token = job["lease_token"]
        if index % 2:
            _expire_lease(db_engine, job_id)

        beat, reaped, done = _concurrently(
            lambda job_id=job_id, token=token: worker.heartbeat(job_id, token),
            reaper.reap_expired,
            lambda job_id=job_id, token=token: worker.mark_done(
                job_id, token, "pid", "race.png"
            ),
        )

        row = _job(db_engine, job_id)
        _assert_consistent(row)
        assert reaped + int(done) == 1
        assert row["status"] == ("done" if done else "queued")
        if index % 2:
            assert beat is False
        else:
            assert done is True

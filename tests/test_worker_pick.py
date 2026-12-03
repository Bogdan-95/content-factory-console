"""Integration tests for atomic worker job claim and SKIP LOCKED."""

import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Barrier

from sqlalchemy import text
from sqlalchemy.orm import sessionmaker


def test_pick_one_skips_locked_job(client, db_engine, worker_session):
    headers = {"X-API-Key": "dev-local-key-change-me"}
    first = client.post("/generate", json={"prompt": "first"}, headers=headers)
    second = client.post("/generate", json={"prompt": "second"}, headers=headers)

    assert first.status_code == 202
    assert second.status_code == 202

    test_sessions = sessionmaker(bind=db_engine, autoflush=False, future=True)
    lock_session = test_sessions()

    try:
        locked_id = lock_session.execute(
            text(
                """
                SELECT id
                FROM jobs
                WHERE status = 'queued'
                ORDER BY created_at, id
                LIMIT 1
                FOR UPDATE
                """
            )
        ).scalar_one()

        picked = worker_session.pick_one()

        assert picked is not None
        assert picked["id"] != locked_id
        assert picked["attempts"] == 1
        uuid.UUID(picked["lease_token"])

        with db_engine.connect() as connection:
            row = (
                connection.execute(
                    text(
                        """
                        SELECT status, lease_token, heartbeat_at,
                               lease_expires_at, started_at, attempts
                        FROM jobs
                        WHERE id = :job_id
                        """
                    ),
                    {"job_id": picked["id"]},
                )
                .mappings()
                .one()
            )

        assert row["status"] == "processing"
        assert str(row["lease_token"]) == picked["lease_token"]
        assert row["heartbeat_at"] is not None
        assert row["lease_expires_at"] is not None
        assert row["started_at"] is not None
        assert row["attempts"] == 1
    finally:
        lock_session.rollback()
        lock_session.close()


def test_pick_one_is_atomic_for_concurrent_workers(client, worker_session):
    headers = {"X-API-Key": "dev-local-key-change-me"}
    created = client.post("/generate", json={"prompt": "single job"}, headers=headers)
    assert created.status_code == 202

    barrier = Barrier(2)

    def _claim() -> dict | None:
        barrier.wait(timeout=5)
        return worker_session.pick_one()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: _claim(), range(2)))

    claimed = [item for item in results if item is not None]
    assert len(claimed) == 1
    assert results.count(None) == 1


def test_pick_one_respects_next_attempt_at(db_engine, worker_session):
    now = datetime.now(UTC)
    with db_engine.begin() as connection:
        future_id = connection.execute(
            text(
                """
                INSERT INTO jobs (prompt, status, next_attempt_at)
                VALUES ('future retry', 'queued', :next_at)
                RETURNING id
                """
            ),
            {"next_at": now + timedelta(minutes=5)},
        ).scalar_one()

    assert worker_session.pick_one() is None

    with db_engine.begin() as connection:
        ready_id = connection.execute(
            text(
                """
                INSERT INTO jobs (prompt, status, next_attempt_at)
                VALUES ('ready retry', 'queued', :next_at)
                RETURNING id
                """
            ),
            {"next_at": now - timedelta(seconds=1)},
        ).scalar_one()

    picked = worker_session.pick_one()
    assert picked is not None
    assert picked["id"] == ready_id
    assert picked["id"] != future_id


def test_pick_one_preserves_original_started_at(db_engine, worker_session):
    original_start = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    with db_engine.begin() as connection:
        job_id = connection.execute(
            text(
                """
                INSERT INTO jobs (prompt, status, started_at, attempts)
                VALUES ('retried job', 'queued', :started_at, 1)
                RETURNING id
                """
            ),
            {"started_at": original_start},
        ).scalar_one()

    picked = worker_session.pick_one()
    assert picked is not None
    assert picked["id"] == job_id
    assert picked["attempts"] == 2

    with db_engine.connect() as connection:
        started_at = connection.execute(
            text("SELECT started_at FROM jobs WHERE id = :id"),
            {"id": job_id},
        ).scalar_one()

    assert started_at == original_start

# Восстановление задач с истёкшим lease

import logging
import threading
from collections.abc import Generator
from contextlib import contextmanager

from sqlalchemy import text

from .db import SessionLocal
from .retry import retry_or_fail
from .settings import settings

log = logging.getLogger("worker.reaper")


def reap_expired() -> int:
    """Восстановить пачку processing-задач с истёкшим lease."""
    recovered: list[tuple[int, str, int, str]] = []

    with SessionLocal() as db:
        rows = (
            db.execute(
                text("""
                    SELECT id, lease_token, attempts, lease_expires_at
                    FROM jobs
                    WHERE status = 'processing'
                      AND (
                        lease_expires_at <= clock_timestamp()
                        OR (
                          lease_expires_at IS NULL
                          AND COALESCE(started_at, created_at)
                              + make_interval(secs => :ttl_sec) <= clock_timestamp()
                        )
                      )
                    ORDER BY lease_expires_at NULLS FIRST, id
                    LIMIT :batch_size
                    FOR UPDATE SKIP LOCKED
                """),
                {
                    "ttl_sec": settings.worker_lease_ttl_sec,
                    "batch_size": settings.worker_reaper_batch_size,
                },
            )
            .mappings()
            .all()
        )

        for row in rows:
            if row["lease_expires_at"] is None:
                reason = "processing job has no lease"
            else:
                reason = f"lease expired at {row['lease_expires_at'].isoformat()}"
            token = str(row["lease_token"]) if row["lease_token"] else None
            status = retry_or_fail(
                db,
                row["id"],
                token,
                row["attempts"],
                reason,
                require_expired=True,
            )
            if status:
                recovered.append((row["id"], status, row["attempts"], reason))
        db.commit()

    for job_id, status, attempts, reason in recovered:
        log.warning(
            "job %s reaped -> %s (attempt %s/%s): %s",
            job_id,
            status,
            attempts,
            settings.worker_max_attempts,
            reason,
        )
    return len(recovered)


def run_reaper(stop_event: threading.Event) -> None:
    """Периодически восстанавливать зависшие задачи до сигнала остановки."""
    log.info("reaper started, interval %.1fs", settings.worker_reaper_interval_sec)
    while not stop_event.is_set():
        try:
            reap_expired()
        except Exception:
            log.exception("reaper loop error")
        stop_event.wait(settings.worker_reaper_interval_sec)


@contextmanager
def background_reaper() -> Generator[threading.Thread, None, None]:
    """Запустить reaper в отдельном потоке, независимом от цикла claim."""
    stop_event = threading.Event()
    thread = threading.Thread(
        target=run_reaper,
        args=(stop_event,),
        name="lease-reaper",
        daemon=True,
    )
    thread.start()
    try:
        yield thread
    finally:
        stop_event.set()
        thread.join(timeout=5.0)
        if thread.is_alive():
            log.warning("reaper thread did not stop in time")

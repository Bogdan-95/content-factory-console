# главный цикл SKIP LOCKED

import json
import logging
import random
import sys
import threading
import time
import uuid
from collections.abc import Generator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from .comfy_client import extract_filename, fetch_history, submit_prompt
from .db import SessionLocal
from .reaper import background_reaper
from .retry import backoff_seconds, is_retryable, retry_or_fail
from .settings import settings

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s worker %(message)s",
    stream=sys.stdout,
)
log = logging.getLogger("worker")

TEMPLATE_PATH = Path(__file__).parent / "workflow_templates" / "base_sdxl_api.json"


def _load_template() -> dict:
    """Загрузить workflow-шаблон из JSON-файла."""
    return json.loads(TEMPLATE_PATH.read_text(encoding="utf-8"))


def _apply_params(wf: dict, job: dict) -> dict:
    """Подставить параметры job в workflow-шаблон."""
    seed = job["seed"] if job["seed"] >= 0 else random.randint(0, 2**63 - 1)
    wf["3"]["inputs"]["seed"] = seed
    wf["3"]["inputs"]["steps"] = job["steps"]
    wf["3"]["inputs"]["cfg"] = job["cfg"]
    wf["5"]["inputs"]["width"] = job["width"]
    wf["5"]["inputs"]["height"] = job["height"]
    wf["6"]["inputs"]["text"] = job["prompt"]
    wf["7"]["inputs"]["text"] = job["negative"] or ""
    return wf


def pick_one() -> dict | None:
    """Атомарно взять одну queued-job, выдать lease_token и перевести в processing."""
    now = datetime.now(UTC)
    lease_token = str(uuid.uuid4())
    lease_expires_at = now + timedelta(seconds=settings.worker_lease_ttl_sec)

    with SessionLocal() as db:
        row = (
            db.execute(
                text("""
                    SELECT id, prompt, negative, width, height, steps, cfg, seed, attempts
                    FROM jobs
                    WHERE status = 'queued'
                      AND next_attempt_at <= :now
                    ORDER BY next_attempt_at, created_at, id
                    LIMIT 1
                    FOR UPDATE SKIP LOCKED
                """),
                {"now": now},
            )
            .mappings()
            .first()
        )
        if not row:
            return None

        job = dict(row)
        db.execute(
            text("""
                UPDATE jobs
                SET status = 'processing',
                    started_at = COALESCE(started_at, :now),
                    lease_token = CAST(:lease_token AS uuid),
                    heartbeat_at = :now,
                    lease_expires_at = :lease_expires_at,
                    attempts = attempts + 1
                WHERE id = :id
            """),
            {
                "id": job["id"],
                "now": now,
                "lease_token": lease_token,
                "lease_expires_at": lease_expires_at,
            },
        )
        db.commit()

        job["lease_token"] = lease_token
        job["attempts"] += 1
        return job


def heartbeat(job_id: int, lease_token: str) -> bool:
    """Продлить lease только у активного владельца processing-задачи."""
    try:
        with SessionLocal() as db:
            result = db.execute(
                text("""
                    UPDATE jobs
                    SET heartbeat_at = clock_timestamp(),
                        lease_expires_at = clock_timestamp()
                            + make_interval(secs => :ttl_sec)
                    WHERE id = :id
                        AND status = 'processing'
                        AND lease_token = CAST(:lease_token AS uuid)
                        AND lease_expires_at > clock_timestamp()
                """),
                {
                    "id": job_id,
                    "lease_token": lease_token,
                    "ttl_sec": settings.worker_lease_ttl_sec,
                },
            )
            if result.rowcount == 0:
                db.rollback()
                log.warning(
                    "job %s heartbeat rejected: lease lost, expired, or not processing",
                    job_id,
                )
                return False
            db.commit()
            return True
    except SQLAlchemyError:
        log.exception("job %s heartbeat failed due to database error", job_id)
        return False


@contextmanager
def _lease_heartbeat(
    job_id: int, lease_token: str
) -> Generator[threading.Event, None, None]:
    """Запустить фоновый heartbeat на время выполнения process()."""
    stop_event = threading.Event()
    lease_lost = threading.Event()

    def _runner() -> None:
        while not stop_event.wait(settings.worker_heartbeat_interval_sec):
            if not heartbeat(job_id, lease_token):
                lease_lost.set()
                break

    thread = threading.Thread(
        target=_runner,
        name=f"heartbeat-job-{job_id}",
        daemon=True,
    )
    thread.start()
    try:
        yield lease_lost
    finally:
        stop_event.set()
        thread.join(timeout=5.0)


def save_prompt_id(job_id: int, lease_token: str, prompt_id: str) -> bool:
    """Сохранить ComfyUI prompt_id только для активного владельца lease."""
    with SessionLocal() as db:
        result = db.execute(
            text("""
                UPDATE jobs
                SET comfy_prompt_id = :pid
                WHERE id = :id
                  AND status = 'processing'
                  AND lease_token = CAST(:lease_token AS uuid)
            """),
            {"id": job_id, "lease_token": lease_token, "pid": prompt_id},
        )
        if result.rowcount == 0:
            db.rollback()
            log.warning(
                "job %s prompt_id was not saved: lease lost or not processing",
                job_id,
            )
            return False
        db.commit()
        return True


def mark_done(job_id: int, lease_token: str, prompt_id: str, filename: str) -> bool:
    """Сохранить результат и перевести задачу в done только при валидном lease."""
    with SessionLocal() as db:
        result = db.execute(
            text("""
                UPDATE jobs
                SET status = 'done',
                    comfy_prompt_id = :pid,
                    error = NULL,
                    finished_at = :now,
                    lease_token = NULL,
                    heartbeat_at = NULL,
                    lease_expires_at = NULL
                WHERE id = :id
                  AND status = 'processing'
                  AND lease_token = CAST(:lease_token AS uuid)
            """),
            {
                "id": job_id,
                "lease_token": lease_token,
                "pid": prompt_id,
                "now": datetime.now(UTC),
            },
        )
        if result.rowcount == 0:
            db.rollback()
            log.warning(
                "job %s was not marked done: lease lost or not processing",
                job_id,
            )
            return False

        db.execute(
            text(
                "INSERT INTO job_results (job_id, filename) "
                "VALUES (:id, :f) ON CONFLICT (job_id) DO NOTHING"
            ),
            {"id": job_id, "f": filename},
        )
        db.commit()
        return True


def mark_failed(job_id: int, lease_token: str, err: str) -> bool:
    """Пометить задачу как failed только при валидном lease."""
    with SessionLocal() as db:
        result = db.execute(
            text("""
                UPDATE jobs
                SET status = 'failed',
                    error = :e,
                    finished_at = :now,
                    lease_token = NULL,
                    heartbeat_at = NULL,
                    lease_expires_at = NULL
                WHERE id = :id
                  AND status = 'processing'
                  AND lease_token = CAST(:lease_token AS uuid)
            """),
            {
                "id": job_id,
                "lease_token": lease_token,
                "e": err[:2000],
                "now": datetime.now(UTC),
            },
        )
        if result.rowcount == 0:
            db.rollback()
            log.warning(
                "job %s was not marked failed: lease lost or not processing",
                job_id,
            )
            return False
        db.commit()
        return True


def schedule_retry(
    job_id: int, lease_token: str, attempts: int, err: str
) -> str | None:
    """Назначить повтор или завершить задачу только при валидном lease."""
    with SessionLocal() as db:
        status = retry_or_fail(db, job_id, lease_token, attempts, err)
        if status is None:
            db.rollback()
            log.warning(
                "job %s retry was not scheduled: lease lost or not processing",
                job_id,
            )
            return None
        db.commit()
        return status


def handle_failure(job: dict, exc: Exception) -> None:
    """Применить retry-политику к временной ошибке или завершить задачу."""
    job_id, lease_token, attempts = job["id"], job["lease_token"], job["attempts"]
    if not is_retryable(exc):
        log.error("job %s failed with non-retryable error: %r", job_id, exc)
        mark_failed(job_id, lease_token, repr(exc))
        return

    status = schedule_retry(job_id, lease_token, attempts, repr(exc))
    if status == "queued":
        log.warning(
            "job %s retry scheduled in %.1fs (attempt %s/%s): %r",
            job_id,
            backoff_seconds(attempts),
            attempts,
            settings.worker_max_attempts,
            exc,
        )
    elif status == "failed":
        log.error(
            "job %s failed: max attempts exhausted (%s/%s): %r",
            job_id,
            attempts,
            settings.worker_max_attempts,
            exc,
        )


def process(job: dict) -> None:
    """Отправить workflow в ComfyUI и дождаться появления файла результата."""
    lease_token = job["lease_token"]
    workflow = _apply_params(_load_template(), job)

    with _lease_heartbeat(job["id"], lease_token) as lease_lost:
        prompt_id = submit_prompt(workflow)
        if lease_lost.is_set():
            log.warning("job %s aborted after submit: lease lost", job["id"])
            return
        if not save_prompt_id(job["id"], lease_token, prompt_id):
            return
        log.info("job %s submitted to ComfyUI as %s", job["id"], prompt_id)

        deadline = time.time() + settings.worker_comfy_timeout_sec
        while time.time() < deadline:
            if lease_lost.is_set():
                log.warning("job %s aborted during polling: lease lost", job["id"])
                return
            entry = fetch_history(prompt_id)
            if lease_lost.is_set():
                log.warning("job %s aborted after fetch: lease lost", job["id"])
                return
            if entry:
                filename = extract_filename(entry, settings.comfy_save_node_id)
                if filename:
                    if mark_done(job["id"], lease_token, prompt_id, filename):
                        log.info("job %s done: %s", job["id"], filename)
                    return
            if lease_lost.wait(settings.worker_comfy_poll_interval_sec):
                log.warning("job %s aborted while waiting: lease lost", job["id"])
                return

        if lease_lost.is_set():
            return

    raise TimeoutError(
        f"ComfyUI did not finish prompt {prompt_id} "
        f"in {settings.worker_comfy_timeout_sec}s"
    )


def main() -> None:
    """Запустить фоновый reaper и цикл обработки задач."""
    log.info("worker started, polling every %.1fs", settings.worker_poll_interval_sec)
    with background_reaper():
        _run_loop()


def _run_loop() -> None:
    """Бесконечный цикл получения и обработки задач."""
    while True:
        try:
            job = pick_one()
            if not job:
                time.sleep(settings.worker_poll_interval_sec)
                continue

            try:
                process(job)
            except Exception as exc:
                log.exception("job %s attempt %s failed", job["id"], job["attempts"])
                handle_failure(job, exc)
        except Exception:
            log.exception("worker loop error")
            time.sleep(settings.worker_poll_interval_sec)


if __name__ == "__main__":
    main()

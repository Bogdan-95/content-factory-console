# главный цикл SKIP LOCKED

import json
import logging
import random
import signal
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

from .comfy_client import (
    ComfyError,
    check_history_status,
    extract_filename,
    fetch_history,
    is_prompt_queued,
    submit_prompt,
)
from .db import SessionLocal, engine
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
MAX_CONSECUTIVE_POLL_ERRORS = 3
SAVE_PROMPT_ID_ATTEMPTS = 3
SHUTDOWN_CHECK_INTERVAL_SEC = 0.2


class ShutdownSignal:
    """Флаг остановки, который безопасно выставлять из обработчика сигнала."""

    def __init__(self) -> None:
        self.signum: int | None = None
        self._event = threading.Event()

    def request(self, signum: int, _frame=None) -> None:
        self.signum = signum

    def is_set(self) -> bool:
        return self.signum is not None

    def wait(self, timeout: float) -> bool:
        return _wait_for_stop(self._event, timeout, self)


@contextmanager
def _signal_handlers(shutdown: ShutdownSignal) -> Generator[None, None, None]:
    """Перехватывать SIGTERM и SIGINT на время работы Worker."""
    previous = {
        signum: signal.signal(signum, shutdown.request)
        for signum in (signal.SIGTERM, signal.SIGINT)
    }
    try:
        yield
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)


def _stopping(shutdown: ShutdownSignal | None) -> bool:
    return shutdown is not None and shutdown.is_set()


def _wait_for_stop(
    event: threading.Event, timeout: float, shutdown: ShutdownSignal | None
) -> bool:
    """Подождать timeout; вернуть True при срабатывании event или остановке."""
    if shutdown is None:
        return event.wait(timeout)
    deadline = time.monotonic() + timeout
    while not (event.is_set() or shutdown.is_set()):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        event.wait(min(remaining, SHUTDOWN_CHECK_INTERVAL_SEC))
    return True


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
                    SELECT id, prompt, negative, width, height, steps, cfg, seed,
                           attempts, comfy_prompt_id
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
        if thread.is_alive():
            log.warning("job %s heartbeat thread did not stop in time", job_id)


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
                  AND (comfy_prompt_id IS NULL OR comfy_prompt_id = :pid)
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


def _persist_prompt_id(
    job_id: int, lease_token: str, prompt_id: str, lease_lost: threading.Event
) -> bool:
    """Повторить запись prompt_id при временной ошибке БД."""
    for attempt in range(1, SAVE_PROMPT_ID_ATTEMPTS + 1):
        try:
            return save_prompt_id(job_id, lease_token, prompt_id)
        except SQLAlchemyError as exc:
            if not is_retryable(exc) or attempt == SAVE_PROMPT_ID_ATTEMPTS:
                log.error(
                    "job %s could not persist ComfyUI prompt %s", job_id, prompt_id
                )
                raise
            log.warning("job %s saving prompt %s failed, retrying", job_id, prompt_id)
            if lease_lost.wait(settings.worker_comfy_poll_interval_sec):
                return False
    return False


def _submit_job(job: dict, lease_lost: threading.Event) -> str | None:
    """Отправить новый prompt и закрепить его id за текущим lease."""
    workflow = _apply_params(_load_template(), job)
    prompt_id = submit_prompt(workflow)
    if lease_lost.is_set():
        log.warning(
            "job %s aborted after submit of %s: lease lost", job["id"], prompt_id
        )
        return None
    if not _persist_prompt_id(job["id"], job["lease_token"], prompt_id, lease_lost):
        return None
    log.info("job %s submitted to ComfyUI as %s", job["id"], prompt_id)
    return prompt_id


def _poll_prompt(prompt_id: str, resumed: bool) -> dict | None:
    """Получить запись history; для возобновлённого prompt проверить очередь."""
    entry = fetch_history(prompt_id)
    if entry or not resumed or is_prompt_queued(prompt_id):
        return entry
    # Prompt мог завершиться между запросами к /history и /queue.
    entry = fetch_history(prompt_id)
    if not entry:
        raise ComfyError(
            f"ComfyUI prompt {prompt_id} not found in history or queue; "
            "not resubmitting automatically"
        )
    return entry


def _leave_for_recovery(job_id: int) -> None:
    log.info(
        "job %s interrupted by shutdown; left in processing for lease recovery",
        job_id,
    )


def process(job: dict, shutdown: ShutdownSignal | None = None) -> None:
    """Отправить workflow или продолжить опрос сохранённого prompt до результата."""
    lease_token = job["lease_token"]
    prompt_id = job.get("comfy_prompt_id")
    resumed = bool(prompt_id)

    if _stopping(shutdown):
        _leave_for_recovery(job["id"])
        return

    with _lease_heartbeat(job["id"], lease_token) as lease_lost:
        if resumed:
            log.info("job %s resuming ComfyUI prompt %s", job["id"], prompt_id)
        else:
            prompt_id = _submit_job(job, lease_lost)
            if prompt_id is None:
                return

        poll_errors = 0
        deadline = time.time() + settings.worker_comfy_timeout_sec
        while time.time() < deadline:
            if lease_lost.is_set():
                log.warning("job %s aborted during polling: lease lost", job["id"])
                return
            if _stopping(shutdown):
                _leave_for_recovery(job["id"])
                return
            try:
                entry = _poll_prompt(prompt_id, resumed)
                poll_errors = 0
            except Exception as exc:
                poll_errors += 1
                if not is_retryable(exc) or poll_errors >= MAX_CONSECUTIVE_POLL_ERRORS:
                    raise
                log.warning(
                    "job %s polling %s failed (%s/%s): %r",
                    job["id"],
                    prompt_id,
                    poll_errors,
                    MAX_CONSECUTIVE_POLL_ERRORS,
                    exc,
                )
                entry = None
            if lease_lost.is_set():
                log.warning("job %s aborted after fetch: lease lost", job["id"])
                return
            if entry:
                filename = extract_filename(entry, settings.comfy_save_node_id)
                if filename:
                    if mark_done(job["id"], lease_token, prompt_id, filename):
                        log.info("job %s done: %s", job["id"], filename)
                    return
                check_history_status(entry, prompt_id)
            if _wait_for_stop(
                lease_lost, settings.worker_comfy_poll_interval_sec, shutdown
            ):
                if lease_lost.is_set():
                    log.warning("job %s aborted while waiting: lease lost", job["id"])
                else:
                    _leave_for_recovery(job["id"])
                return

        if lease_lost.is_set():
            return

    raise TimeoutError(
        f"ComfyUI did not finish prompt {prompt_id} "
        f"in {settings.worker_comfy_timeout_sec}s"
    )


def main() -> None:
    """Запустить фоновый reaper и цикл обработки задач до SIGTERM/SIGINT."""
    shutdown = ShutdownSignal()
    log.info("worker started, polling every %.1fs", settings.worker_poll_interval_sec)
    with _signal_handlers(shutdown):
        try:
            with background_reaper():
                _run_loop(shutdown)
        finally:
            engine.dispose()
    log.info("worker stopped")


def _run_loop(shutdown: ShutdownSignal) -> None:
    """Цикл получения и обработки задач до запроса остановки."""
    while not shutdown.is_set():
        try:
            job = pick_one()
            if not job:
                shutdown.wait(settings.worker_poll_interval_sec)
                continue

            try:
                process(job, shutdown)
            except Exception as exc:
                log.exception("job %s attempt %s failed", job["id"], job["attempts"])
                handle_failure(job, exc)
        except Exception:
            log.exception("worker loop error")
            shutdown.wait(settings.worker_poll_interval_sec)
    log.info("shutdown requested by signal %s", shutdown.signum)


if __name__ == "__main__":
    main()

# Политика ограниченных повторных попыток

from datetime import UTC, datetime, timedelta

import httpx
from sqlalchemy import text
from sqlalchemy.exc import DisconnectionError, InterfaceError, OperationalError
from sqlalchemy.orm import Session

from .settings import settings

RETRYABLE_HTTP_STATUSES = {408, 425, 429}
RETRYABLE_ERRORS = (
    httpx.TransportError,
    TimeoutError,
    ConnectionError,
    OperationalError,
    InterfaceError,
    DisconnectionError,
)


def is_retryable(exc: Exception) -> bool:
    """Определить, имеет ли смысл повторять задачу после этой ошибки."""
    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code
        return status >= 500 or status in RETRYABLE_HTTP_STATUSES
    return isinstance(exc, RETRYABLE_ERRORS)


def backoff_seconds(attempts: int) -> float:
    """Экспоненциальная задержка перед следующей попыткой с верхним пределом."""
    exponent = min(max(attempts - 1, 0), 30)
    return min(
        settings.worker_retry_backoff_base_sec * 2**exponent,
        settings.worker_retry_backoff_max_sec,
    )


def retry_or_fail(
    db: Session,
    job_id: int,
    lease_token: str | None,
    attempts: int,
    reason: str,
    *,
    require_expired: bool = False,
) -> str | None:
    """Вернуть задачу в очередь или перевести в failed в текущей транзакции.

    Возвращает новый статус либо None, если владение уже потеряно.
    """
    now = datetime.now(UTC)
    params = {
        "id": job_id,
        "lease_token": lease_token,
        "require_expired": require_expired,
    }
    guard = """
        WHERE id = :id
          AND status = 'processing'
          AND lease_token IS NOT DISTINCT FROM CAST(:lease_token AS uuid)
          AND (
            NOT CAST(:require_expired AS boolean)
            OR lease_expires_at IS NULL
            OR lease_expires_at <= clock_timestamp()
          )
    """

    if attempts < settings.worker_max_attempts:
        status = "queued"
        params["error"] = reason[:2000]
        params["next_attempt_at"] = now + timedelta(seconds=backoff_seconds(attempts))
        changes = """
            SET status = 'queued',
                error = :error,
                next_attempt_at = :next_attempt_at,
        """
    else:
        status = "failed"
        limit = f"max attempts exhausted ({attempts}/{settings.worker_max_attempts})"
        params["error"] = f"{limit}: {reason}"[:2000]
        params["now"] = now
        changes = """
            SET status = 'failed',
                error = :error,
                finished_at = :now,
        """

    result = db.execute(
        text(f"""
            UPDATE jobs
            {changes}
                lease_token = NULL,
                heartbeat_at = NULL,
                lease_expires_at = NULL
            {guard}
        """),
        params,
    )
    return status if result.rowcount else None

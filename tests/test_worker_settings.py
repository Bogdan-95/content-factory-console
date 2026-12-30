import pytest
from pydantic import ValidationError

from worker.app.settings import WorkerSettings


def test_worker_settings_use_default_lease_values():
    settings = WorkerSettings(
        database_url="postgresql+psycopg://test:test@localhost:5432/test"
    )

    assert settings.worker_lease_ttl_sec == 90
    assert settings.worker_heartbeat_interval_sec == 30


@pytest.mark.parametrize(
    ("lease_ttl", "heartbeat_interval"),
    [
        (90, 30),
        (60, 20),
        (10, 1),
    ],
)
def test_worker_settings_accept_valid_intervals(lease_ttl, heartbeat_interval):
    settings = WorkerSettings(
        database_url="postgresql+psycopg://test:test@localhost:5432/test",
        worker_lease_ttl_sec=lease_ttl,
        worker_heartbeat_interval_sec=heartbeat_interval,
    )

    assert settings.worker_lease_ttl_sec == lease_ttl
    assert settings.worker_heartbeat_interval_sec == heartbeat_interval


@pytest.mark.parametrize(
    ("lease_ttl", "heartbeat_interval"),
    [
        (90, 90),
        (90, 100),
        (0, 10),
        (90, 0),
        (-10, 5),
    ],
)
def test_worker_settings_reject_invalid_intervals(lease_ttl, heartbeat_interval):
    with pytest.raises(ValidationError):
        WorkerSettings(
            database_url="postgresql+psycopg://test:test@localhost:5432/test",
            worker_lease_ttl_sec=lease_ttl,
            worker_heartbeat_interval_sec=heartbeat_interval,
        )


def _settings(**overrides):
    return WorkerSettings(
        database_url="postgresql+psycopg://test:test@localhost:5432/test",
        _env_file=None,
        **overrides,
    )


def test_worker_settings_use_default_retry_values():
    settings = _settings()

    assert settings.worker_max_attempts == 3
    assert settings.worker_retry_backoff_base_sec == 10.0
    assert settings.worker_retry_backoff_max_sec == 300.0
    assert settings.worker_reaper_interval_sec == 15.0
    assert settings.worker_reaper_batch_size == 100


def test_worker_settings_read_retry_values_from_env(monkeypatch):
    monkeypatch.setenv("WORKER_MAX_ATTEMPTS", "5")
    monkeypatch.setenv("WORKER_RETRY_BACKOFF_BASE_SEC", "2")
    monkeypatch.setenv("WORKER_RETRY_BACKOFF_MAX_SEC", "20")

    settings = _settings()

    assert settings.worker_max_attempts == 5
    assert settings.worker_retry_backoff_base_sec == 2.0
    assert settings.worker_retry_backoff_max_sec == 20.0


def test_worker_settings_accept_equal_backoff_bounds():
    settings = _settings(
        worker_max_attempts=1,
        worker_retry_backoff_base_sec=5,
        worker_retry_backoff_max_sec=5,
    )

    assert settings.worker_retry_backoff_base_sec == 5


@pytest.mark.parametrize(
    "overrides",
    [
        {"worker_max_attempts": 0},
        {"worker_max_attempts": 101},
        {"worker_retry_backoff_base_sec": -1},
        {"worker_retry_backoff_base_sec": 60, "worker_retry_backoff_max_sec": 30},
        {"worker_retry_backoff_max_sec": float("inf")},
        {"worker_reaper_interval_sec": 0},
        {"worker_reaper_batch_size": 0},
        {"worker_poll_interval_sec": 0},
        {"worker_comfy_timeout_sec": 0},
        {"worker_comfy_poll_interval_sec": 60, "worker_comfy_timeout_sec": 60},
        {"worker_lease_ttl_sec": 100000},
    ],
)
def test_worker_settings_reject_invalid_retry_and_poll_values(overrides):
    with pytest.raises(ValidationError):
        _settings(**overrides)

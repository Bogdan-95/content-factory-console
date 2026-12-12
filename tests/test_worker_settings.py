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

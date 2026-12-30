from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class WorkerSettings(BaseSettings):
    """
    Настройки Worker'а — фонового обработчика задач генерации.
    Читает переменные из .env и переменных окружения Docker.
    """

    database_url: str
    comfy_url: str = "http://host.docker.internal:8188"
    comfy_save_node_id: str = "9"

    worker_poll_interval_sec: float = 2.0
    worker_comfy_poll_interval_sec: float = 2.0
    worker_comfy_timeout_sec: int = 600

    worker_lease_ttl_sec: int = Field(default=90, gt=0)
    worker_heartbeat_interval_sec: int = Field(default=30, gt=0)

    worker_max_attempts: int = Field(default=3, ge=1)
    worker_retry_backoff_base_sec: float = Field(default=10.0, ge=0)
    worker_retry_backoff_max_sec: float = Field(default=300.0, ge=0)

    worker_reaper_interval_sec: float = Field(default=15.0, gt=0)
    worker_reaper_batch_size: int = Field(default=100, gt=0)

    @model_validator(mode="after")
    def validate_heartbeat_interval(self):
        if self.worker_heartbeat_interval_sec >= self.worker_lease_ttl_sec:
            raise ValueError(
                "worker_heartbeat_interval_sec must be less than worker_lease_ttl_sec"
            )
        return self

    model_config = SettingsConfigDict(
        env_file=".env",
        case_sensitive=False,
        extra="ignore",
    )


settings = WorkerSettings()

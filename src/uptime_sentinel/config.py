"""Application settings, loaded from environment variables (prefix ``SENTINEL_``) or ``.env``."""

from __future__ import annotations

from functools import lru_cache
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="SENTINEL_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # --- core -----------------------------------------------------------------
    database_url: str = Field(
        default="sqlite:///./sentinel.db",
        validation_alias="DATABASE_URL",
        description="SQLAlchemy URL. PostgreSQL in production, SQLite for dev/tests.",
    )
    redis_url: str = Field(default="redis://localhost:6379/0", validation_alias="REDIS_URL")
    api_token: str = Field(
        default="change-me",
        description="Bearer token required for write endpoints.",
    )
    public_read: bool = Field(
        default=True,
        description="If false, read endpoints under /api also require the API token.",
    )
    site_title: str = "Service Status"
    public_base_url: str = "http://localhost:8000"

    # --- scheduling -------------------------------------------------------------
    queue_name: str = "sentinel-checks"
    queue_mode: Literal["rq", "inline"] = Field(
        default="rq",
        description="'rq' enqueues checks to Redis; 'inline' runs them in the scheduler process.",
    )
    scheduler_tick_seconds: float = 5.0
    check_job_timeout_seconds: int = 60
    result_retention_days: int = 120

    # --- incident state machine ----------------------------------------------
    failures_to_open: int = Field(default=3, ge=1)
    successes_to_resolve: int = Field(default=2, ge=1)

    # --- agent thresholds (percent / per-CPU load) -----------------------------
    agent_disk_threshold: float = 90.0
    agent_inodes_threshold: float = 90.0
    agent_mem_threshold: float = 95.0
    agent_swap_threshold: float = 80.0
    agent_load_per_cpu_threshold: float = 2.0
    agent_hysteresis: float = 5.0
    agent_stale_after_seconds: int = 300

    # --- email (SMTP) channel defaults ----------------------------------------
    smtp_host: str = "localhost"
    smtp_port: int = 587
    smtp_username: str | None = None
    smtp_password: str | None = None
    smtp_starttls: bool = True
    smtp_from: str = "sentinel@localhost"

    # --- HTTP client ------------------------------------------------------------
    user_agent: str = "uptime-sentinel/0.1 (+https://github.com/DevVratCSE/uptime-sentinel)"


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()

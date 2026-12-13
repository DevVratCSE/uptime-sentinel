"""Pydantic request/response models for the REST API."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from uptime_sentinel.checks.base import split_host_port
from uptime_sentinel.checks.dns import SUPPORTED_RECORD_TYPES
from uptime_sentinel.models import ChannelType, MonitorType

# ---------------------------------------------------------------------------- monitors


class _MonitorFields(BaseModel):
    interval_seconds: int = Field(60, ge=10, le=86_400)
    timeout_seconds: float = Field(10.0, gt=0, le=60)
    expected_status: int | None = Field(None, ge=100, le=599)
    keyword: str | None = Field(None, max_length=256)
    dns_record_type: str | None = Field(None, max_length=8)
    expected_value: str | None = Field(None, max_length=512)
    ssl_warn_days: int = Field(14, ge=0, le=365)
    slo_target: float = Field(99.9, ge=50, lt=100)
    enabled: bool = True
    public: bool = True


def _validate_target(mtype: MonitorType, target: str, record_type: str | None) -> None:
    if mtype is MonitorType.HTTP and not target.startswith(("http://", "https://")):
        raise ValueError("http monitors need a target starting with http:// or https://")
    if mtype is MonitorType.TCP:
        try:
            _, port = split_host_port(target, default_port=-1)
        except ValueError as exc:
            raise ValueError("tcp monitors need a host:port target") from exc
        if port <= 0 or port > 65535:
            raise ValueError("tcp monitors need a host:port target")
    if (
        mtype is MonitorType.DNS
        and record_type
        and record_type.upper() not in SUPPORTED_RECORD_TYPES
    ):
        raise ValueError(f"dns_record_type must be one of {sorted(SUPPORTED_RECORD_TYPES)}")


class MonitorCreate(_MonitorFields):
    name: str = Field(..., min_length=1, max_length=120)
    type: MonitorType
    target: str = Field(..., min_length=1, max_length=512)

    @model_validator(mode="after")
    def _check(self) -> Self:
        _validate_target(self.type, self.target, self.dns_record_type)
        if self.type is MonitorType.DNS and not self.dns_record_type:
            self.dns_record_type = "A"
        return self


class MonitorUpdate(BaseModel):
    name: str | None = Field(None, min_length=1, max_length=120)
    target: str | None = Field(None, min_length=1, max_length=512)
    interval_seconds: int | None = Field(None, ge=10, le=86_400)
    timeout_seconds: float | None = Field(None, gt=0, le=60)
    expected_status: int | None = Field(None, ge=100, le=599)
    keyword: str | None = Field(None, max_length=256)
    dns_record_type: str | None = Field(None, max_length=8)
    expected_value: str | None = Field(None, max_length=512)
    ssl_warn_days: int | None = Field(None, ge=0, le=365)
    slo_target: float | None = Field(None, ge=50, lt=100)
    enabled: bool | None = None
    public: bool | None = None


class MonitorOut(_MonitorFields):
    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    type: MonitorType
    target: str
    last_ok: bool | None
    last_checked_at: datetime | None
    next_check_at: datetime | None
    consecutive_failures: int
    consecutive_successes: int
    created_at: datetime


class CheckResultOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    checked_at: datetime
    ok: bool
    latency_ms: float | None
    status_code: int | None
    detail: str


# ---------------------------------------------------------------------------- incidents


class IncidentOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    dedupe_key: str
    source: str
    monitor_id: int | None
    agent_id: int | None
    title: str
    status: str
    opened_at: datetime
    resolved_at: datetime | None
    last_error: str


# ---------------------------------------------------------------------------- SLO


class SLOWindowOut(BaseModel):
    window_days: int
    total_checks: int
    good_checks: int
    availability_pct: float | None
    error_budget_remaining_pct: float | None
    burn_rate: float | None
    allowed_downtime_minutes: float


class SLOOut(BaseModel):
    monitor_id: int
    name: str
    target_pct: float
    burn_rate_1h: float | None
    windows: list[SLOWindowOut]


# ---------------------------------------------------------------------------- agents


class AgentCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=120, pattern=r"^[A-Za-z0-9_.\-]+$")


class AgentOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    hostname: str | None
    last_seen_at: datetime | None
    created_at: datetime


class AgentCreated(AgentOut):
    token: str = Field(..., description="Shown once. Store it in the agent's env file.")


class MetricIn(BaseModel):
    """Payload POSTed by ``agent/sentinel_agent.py``. Every metric is optional."""

    model_config = ConfigDict(extra="ignore")

    hostname: str | None = Field(None, max_length=255)
    collected_at: datetime | None = None
    load1: float | None = Field(None, ge=0)
    load5: float | None = Field(None, ge=0)
    load15: float | None = Field(None, ge=0)
    cpu_count: int | None = Field(None, ge=1, le=4096)
    mem_used_pct: float | None = Field(None, ge=0, le=100)
    swap_used_pct: float | None = Field(None, ge=0, le=100)
    disk_used_pct: float | None = Field(None, ge=0, le=100)
    inodes_used_pct: float | None = Field(None, ge=0, le=100)


class MetricAccepted(BaseModel):
    agent_id: int
    metric_id: int
    incidents_opened: int
    incidents_resolved: int


class AgentMetricOut(MetricIn):
    model_config = ConfigDict(from_attributes=True)

    id: int


# ---------------------------------------------------------------------------- channels

REQUIRED_CHANNEL_KEYS: dict[ChannelType, tuple[str, ...]] = {
    ChannelType.TELEGRAM: ("bot_token", "chat_id"),
    ChannelType.SLACK: ("webhook_url",),
    ChannelType.EMAIL: ("to",),
    ChannelType.WEBHOOK: ("url",),
}


class ChannelCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=120)
    type: ChannelType
    config: dict[str, Any]
    enabled: bool = True

    @model_validator(mode="after")
    def _check(self) -> Self:
        missing = [k for k in REQUIRED_CHANNEL_KEYS[self.type] if not self.config.get(k)]
        if missing:
            raise ValueError(f"{self.type.value} channel config needs: {', '.join(missing)}")
        return self


class ChannelOut(BaseModel):
    id: int
    name: str
    type: ChannelType
    config: dict[str, Any] = Field(description="Secrets are redacted.")
    enabled: bool
    created_at: datetime

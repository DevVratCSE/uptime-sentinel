"""Server-agent helpers: token hashing and threshold evaluation for ingested metrics."""

from __future__ import annotations

import hashlib
import secrets
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy.orm import Session

from uptime_sentinel.config import Settings
from uptime_sentinel.db import utcnow
from uptime_sentinel.incidents import (
    IncidentEvent,
    find_open_incident,
    open_incident,
    resolve_incident,
)
from uptime_sentinel.models import Agent, AgentMetric, AlertEvent, IncidentSource


def generate_token() -> str:
    return "sa_" + secrets.token_urlsafe(32)


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class Threshold:
    key: str
    label: str
    limit: float
    value: float | None

    @property
    def unit(self) -> str:
        return "" if self.key == "load" else "%"


@dataclass(frozen=True, slots=True)
class ThresholdVerdict:
    key: str
    breached: bool
    recovered: bool
    message: str


def thresholds_for(metric: AgentMetric, settings: Settings) -> list[Threshold]:
    load_per_cpu: float | None = None
    if metric.load5 is not None:
        cpus = metric.cpu_count or 1
        load_per_cpu = metric.load5 / max(cpus, 1)
    return [
        Threshold("disk", "Disk usage", settings.agent_disk_threshold, metric.disk_used_pct),
        Threshold("inodes", "Inode usage", settings.agent_inodes_threshold, metric.inodes_used_pct),
        Threshold("mem", "Memory usage", settings.agent_mem_threshold, metric.mem_used_pct),
        Threshold("swap", "Swap usage", settings.agent_swap_threshold, metric.swap_used_pct),
        Threshold(
            "load", "5-min load per CPU", settings.agent_load_per_cpu_threshold, load_per_cpu
        ),
    ]


def evaluate_threshold(t: Threshold, hysteresis: float) -> ThresholdVerdict:
    """Breach above ``limit``; recover only once below ``limit - hysteresis``.

    Load uses a proportional hysteresis (hysteresis% of the limit) because it is
    not a percentage. Missing values neither breach nor recover.
    """
    if t.value is None:
        return ThresholdVerdict(t.key, False, False, f"{t.label}: no data")
    margin = t.limit * hysteresis / 100.0 if t.key == "load" else hysteresis
    breached = t.value > t.limit
    recovered = t.value < t.limit - margin
    msg = f"{t.label} {t.value:.1f}{t.unit} (threshold {t.limit:g}{t.unit})"
    return ThresholdVerdict(t.key, breached, recovered, msg)


def dedupe_key_for(agent_id: int, key: str) -> str:
    return f"agent:{agent_id}:{key}"


def heartbeat_key(agent_id: int) -> str:
    return dedupe_key_for(agent_id, "heartbeat")


def apply_agent_metric(
    session: Session,
    agent: Agent,
    metric: AgentMetric,
    settings: Settings,
    *,
    now: datetime | None = None,
) -> list[IncidentEvent]:
    """Open/resolve one incident per (agent, threshold). Does not commit."""
    now = now or utcnow()
    events: list[IncidentEvent] = []
    # Any report proves the agent is alive again.
    if find_open_incident(session, heartbeat_key(agent.id)) is not None:
        hb = resolve_incident(session, heartbeat_key(agent.id), now=now)
        if hb is not None:
            events.append(IncidentEvent(hb.id, AlertEvent.RESOLVED))
    for threshold in thresholds_for(metric, settings):
        verdict = evaluate_threshold(threshold, settings.agent_hysteresis)
        key = dedupe_key_for(agent.id, verdict.key)
        if verdict.breached:
            incident, created = open_incident(
                session,
                dedupe_key=key,
                title=f"{agent.name}: {threshold.label.lower()} high",
                error=verdict.message,
                source=IncidentSource.AGENT,
                agent_id=agent.id,
                now=now,
            )
            if created:
                events.append(IncidentEvent(incident.id, AlertEvent.OPENED))
        elif verdict.recovered and find_open_incident(session, key) is not None:
            resolved = resolve_incident(session, key, now=now)
            if resolved is not None:
                events.append(IncidentEvent(resolved.id, AlertEvent.RESOLVED))
    return events

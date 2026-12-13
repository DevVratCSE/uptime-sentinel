"""Job bodies executed by the RQ worker (or inline by the scheduler in dev mode).

Jobs receive only primitive arguments (IDs) so they serialise cleanly and
always read fresh state from the database.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import datetime, timedelta

import httpx
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from uptime_sentinel.agents import heartbeat_key
from uptime_sentinel.alerts.dispatcher import (
    MAX_ATTEMPTS,
    DispatchReport,
    SenderFactory,
    default_sender_factory,
    dispatch_events,
)
from uptime_sentinel.checks import MonitorSpec, run_check
from uptime_sentinel.checks.base import CheckOutcome
from uptime_sentinel.config import Settings, get_settings
from uptime_sentinel.db import get_sessionmaker, utcnow
from uptime_sentinel.incidents import IncidentEvent, open_incident, record_check_result
from uptime_sentinel.models import (
    Agent,
    AgentMetric,
    AlertDelivery,
    AlertEvent,
    CheckResult,
    IncidentSource,
    Monitor,
)

log = logging.getLogger(__name__)


def spec_for(monitor: Monitor) -> MonitorSpec:
    return MonitorSpec(
        type=monitor.type,
        target=monitor.target,
        timeout_seconds=monitor.timeout_seconds,
        expected_status=monitor.expected_status,
        keyword=monitor.keyword,
        dns_record_type=monitor.dns_record_type,
        expected_value=monitor.expected_value,
        ssl_warn_days=monitor.ssl_warn_days,
    )


def execute_monitor_check(
    session: Session,
    monitor_id: int,
    settings: Settings,
    *,
    checker: Callable[[MonitorSpec], CheckOutcome] | None = None,
    sender_factory: SenderFactory | None = None,
) -> tuple[CheckOutcome | None, DispatchReport]:
    """Run one check, store it, update incidents and send alerts.

    ``checker`` and ``sender_factory`` are injectable for tests.
    """
    monitor = session.get(Monitor, monitor_id)
    if monitor is None or not monitor.enabled:
        return None, DispatchReport()
    spec = spec_for(monitor)
    if checker is not None:
        outcome = checker(spec)
    else:
        outcome = run_check(spec, user_agent=settings.user_agent)
    events = record_check_result(
        session,
        monitor,
        outcome,
        failures_to_open=settings.failures_to_open,
        successes_to_resolve=settings.successes_to_resolve,
    )
    session.commit()
    return outcome, _dispatch(session, events, settings, sender_factory)


def _dispatch(
    session: Session,
    events: list[IncidentEvent],
    settings: Settings,
    sender_factory: SenderFactory | None,
) -> DispatchReport:
    if not events:
        return DispatchReport()
    if sender_factory is not None:
        return dispatch_events(session, events, settings, sender_factory)
    with httpx.Client(timeout=10.0) as client:
        return dispatch_events(session, events, settings, default_sender_factory(settings, client))


def retry_failed_alerts(
    session: Session, settings: Settings, sender_factory: SenderFactory | None = None
) -> DispatchReport:
    rows = session.execute(
        select(AlertDelivery.incident_id, AlertDelivery.event)
        .where(AlertDelivery.success.is_(False), AlertDelivery.attempts < MAX_ATTEMPTS)
        .distinct()
    ).all()
    events = [IncidentEvent(incident_id, AlertEvent(event)) for incident_id, event in rows]
    return _dispatch(session, events, settings, sender_factory)


def check_stale_agents(
    session: Session, settings: Settings, now: datetime | None = None
) -> list[IncidentEvent]:
    """Open a heartbeat incident for agents that stopped reporting. Commits."""
    now = now or utcnow()
    cutoff = now - timedelta(seconds=settings.agent_stale_after_seconds)
    events: list[IncidentEvent] = []
    stale = session.scalars(
        select(Agent).where(Agent.last_seen_at.is_not(None), Agent.last_seen_at < cutoff)
    ).all()
    for agent in stale:
        incident, created = open_incident(
            session,
            dedupe_key=heartbeat_key(agent.id),
            title=f"{agent.name}: agent not reporting",
            error=f"last metrics received at {agent.last_seen_at:%Y-%m-%d %H:%M:%S} UTC",
            source=IncidentSource.AGENT,
            agent_id=agent.id,
            now=now,
        )
        if created:
            events.append(IncidentEvent(incident.id, AlertEvent.OPENED))
    session.commit()
    return events


def prune_old_data(session: Session, settings: Settings) -> int:
    cutoff = utcnow() - timedelta(days=settings.result_retention_days)
    r1 = session.execute(delete(CheckResult).where(CheckResult.checked_at < cutoff))
    r2 = session.execute(delete(AgentMetric).where(AgentMetric.collected_at < cutoff))
    session.commit()
    return int(getattr(r1, "rowcount", 0) or 0) + int(getattr(r2, "rowcount", 0) or 0)


# --- RQ entry points (module-level functions, primitive args) -----------------------


def run_monitor_check(monitor_id: int) -> str:
    settings = get_settings()
    with get_sessionmaker()() as session:
        outcome, report = execute_monitor_check(session, monitor_id, settings)
    if outcome is None:
        return "skipped"
    return f"ok={outcome.ok} {outcome.detail} alerts_sent={report.sent} failed={report.failed}"


def run_dispatch(events: list[tuple[int, str]]) -> str:
    """Deliver incident events raised outside the worker (e.g. by agent ingest)."""
    settings = get_settings()
    parsed = [IncidentEvent(incident_id, AlertEvent(ev)) for incident_id, ev in events]
    with get_sessionmaker()() as session:
        report = _dispatch(session, parsed, settings, None)
    return f"sent={report.sent} failed={report.failed}"


def run_agent_staleness() -> str:
    settings = get_settings()
    with get_sessionmaker()() as session:
        events = check_stale_agents(session, settings)
        report = _dispatch(session, events, settings, None)
    return f"opened={len(events)} sent={report.sent}"


def run_alert_retries() -> str:
    settings = get_settings()
    with get_sessionmaker()() as session:
        report = retry_failed_alerts(session, settings)
    return f"sent={report.sent} failed={report.failed}"


def run_prune() -> str:
    settings = get_settings()
    with get_sessionmaker()() as session:
        return f"deleted={prune_old_data(session, settings)}"

"""Incident lifecycle.

The decision logic (:func:`next_state`) is a pure function so it can be tested
exhaustively. :func:`record_check_result` applies it to the database and
returns the incident events the alert dispatcher must deliver.
"""

from __future__ import annotations

import enum
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from uptime_sentinel.checks.base import CheckOutcome
from uptime_sentinel.db import utcnow
from uptime_sentinel.models import (
    AlertEvent,
    CheckResult,
    Incident,
    IncidentSource,
    IncidentStatus,
    Monitor,
)


class Transition(enum.Enum):
    NONE = "none"
    OPEN = "open"
    RESOLVE = "resolve"


@dataclass(frozen=True, slots=True)
class StreakState:
    consecutive_failures: int = 0
    consecutive_successes: int = 0
    incident_open: bool = False


def next_state(
    state: StreakState, ok: bool, *, failures_to_open: int, successes_to_resolve: int
) -> tuple[StreakState, Transition]:
    """Advance the streak counters for one check result.

    * An incident opens on exactly the N-th consecutive failure (never twice).
    * An open incident resolves on exactly the M-th consecutive success.
    * A single opposite result resets the other streak (flap protection).
    """
    if ok:
        successes = state.consecutive_successes + 1
        new = StreakState(0, successes, state.incident_open)
        if state.incident_open and successes >= successes_to_resolve:
            return StreakState(0, successes, False), Transition.RESOLVE
        return new, Transition.NONE

    failures = state.consecutive_failures + 1
    new = StreakState(failures, 0, state.incident_open)
    if not state.incident_open and failures >= failures_to_open:
        return StreakState(failures, 0, True), Transition.OPEN
    return new, Transition.NONE


@dataclass(frozen=True, slots=True)
class IncidentEvent:
    incident_id: int
    event: AlertEvent


def find_open_incident(session: Session, dedupe_key: str) -> Incident | None:
    stmt = (
        select(Incident)
        .where(Incident.dedupe_key == dedupe_key, Incident.status == IncidentStatus.OPEN.value)
        .order_by(Incident.opened_at.desc())
        .limit(1)
    )
    return session.scalars(stmt).first()


def open_incident(
    session: Session,
    *,
    dedupe_key: str,
    title: str,
    error: str,
    source: IncidentSource,
    monitor_id: int | None = None,
    agent_id: int | None = None,
    now: datetime | None = None,
) -> tuple[Incident, bool]:
    """Open an incident unless one with the same dedupe key is already open.

    Returns ``(incident, created)``.
    """
    existing = find_open_incident(session, dedupe_key)
    if existing is not None:
        existing.last_error = error
        return existing, False
    incident = Incident(
        dedupe_key=dedupe_key,
        source=source.value,
        monitor_id=monitor_id,
        agent_id=agent_id,
        title=title,
        status=IncidentStatus.OPEN.value,
        opened_at=now or utcnow(),
        last_error=error,
    )
    session.add(incident)
    session.flush()
    return incident, True


def resolve_incident(
    session: Session, dedupe_key: str, *, now: datetime | None = None
) -> Incident | None:
    incident = find_open_incident(session, dedupe_key)
    if incident is None:
        return None
    incident.status = IncidentStatus.RESOLVED.value
    incident.resolved_at = now or utcnow()
    session.flush()
    return incident


def record_check_result(
    session: Session,
    monitor: Monitor,
    outcome: CheckOutcome,
    *,
    failures_to_open: int,
    successes_to_resolve: int,
    now: datetime | None = None,
) -> list[IncidentEvent]:
    """Persist ``outcome`` for ``monitor`` and open/resolve incidents. Does not commit."""
    now = now or utcnow()
    session.add(
        CheckResult(
            monitor_id=monitor.id,
            checked_at=now,
            ok=outcome.ok,
            latency_ms=outcome.latency_ms,
            status_code=outcome.status_code,
            detail=outcome.detail[:2000],
        )
    )
    incident_open = find_open_incident(session, monitor.dedupe_key) is not None
    state = StreakState(
        monitor.consecutive_failures or 0, monitor.consecutive_successes or 0, incident_open
    )
    new_state, transition = next_state(
        state,
        outcome.ok,
        failures_to_open=failures_to_open,
        successes_to_resolve=successes_to_resolve,
    )
    monitor.consecutive_failures = new_state.consecutive_failures
    monitor.consecutive_successes = new_state.consecutive_successes
    monitor.last_ok = outcome.ok
    monitor.last_checked_at = now

    events: list[IncidentEvent] = []
    if transition is Transition.OPEN:
        incident, created = open_incident(
            session,
            dedupe_key=monitor.dedupe_key,
            title=f"{monitor.name} is down",
            error=outcome.detail,
            source=IncidentSource.MONITOR,
            monitor_id=monitor.id,
            now=now,
        )
        if created:
            events.append(IncidentEvent(incident.id, AlertEvent.OPENED))
    elif transition is Transition.RESOLVE:
        resolved = resolve_incident(session, monitor.dedupe_key, now=now)
        if resolved is not None:
            events.append(IncidentEvent(resolved.id, AlertEvent.RESOLVED))
    elif not outcome.ok and incident_open:
        open_inc = find_open_incident(session, monitor.dedupe_key)
        if open_inc is not None:
            open_inc.last_error = outcome.detail
    session.flush()
    return events

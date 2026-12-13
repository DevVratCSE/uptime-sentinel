from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from tests.conftest import NOW, make_monitor
from uptime_sentinel.checks.base import CheckOutcome
from uptime_sentinel.incidents import (
    StreakState,
    Transition,
    find_open_incident,
    next_state,
    open_incident,
    record_check_result,
    resolve_incident,
)
from uptime_sentinel.models import AlertEvent, CheckResult, Incident, IncidentSource

UP = CheckOutcome(True, "status 200", latency_ms=12.0, status_code=200)
DOWN = CheckOutcome(False, "status 503", latency_ms=30.0, status_code=503)


def run_sequence(results: str, n: int = 3, m: int = 2) -> list[Transition]:
    """'F' = failure, 'S' = success. Returns the transition after each result."""
    state = StreakState()
    transitions = []
    for ch in results:
        state, t = next_state(state, ch == "S", failures_to_open=n, successes_to_resolve=m)
        transitions.append(t)
    return transitions


def opens(ts: list[Transition]) -> int:
    return ts.count(Transition.OPEN)


def resolves(ts: list[Transition]) -> int:
    return ts.count(Transition.RESOLVE)


# ------------------------------------------------------------------------------ pure


def test_opens_exactly_on_nth_failure() -> None:
    ts = run_sequence("FFF")
    assert ts == [Transition.NONE, Transition.NONE, Transition.OPEN]


def test_never_opens_twice_while_down() -> None:
    assert opens(run_sequence("F" * 20)) == 1


def test_flapping_below_threshold_never_opens() -> None:
    assert opens(run_sequence("FFSFFSFFS")) == 0


def test_resolves_exactly_on_mth_success() -> None:
    ts = run_sequence("FFFSS")
    assert ts[-2:] == [Transition.NONE, Transition.RESOLVE]


def test_single_success_does_not_resolve_and_resets_resolve_streak() -> None:
    ts = run_sequence("FFFSFS")
    assert resolves(ts) == 0
    assert opens(ts) == 1  # the F in the middle does not open a second incident


def test_full_cycle_twice() -> None:
    ts = run_sequence("FFFSSFFFSS")
    assert opens(ts) == 2 and resolves(ts) == 2


def test_success_without_incident_is_noop() -> None:
    assert run_sequence("SSSS") == [Transition.NONE] * 4


@pytest.mark.parametrize(("n", "m"), [(1, 1), (2, 3), (5, 1)])
def test_thresholds_are_configurable(n: int, m: int) -> None:
    ts = run_sequence("F" * n + "S" * m, n=n, m=m)
    assert ts[n - 1] is Transition.OPEN
    assert ts[-1] is Transition.RESOLVE
    assert opens(ts) == 1 and resolves(ts) == 1


def test_counters_reset_on_opposite_result() -> None:
    state, _ = next_state(
        StreakState(2, 0, False), True, failures_to_open=3, successes_to_resolve=2
    )
    assert state == StreakState(0, 1, False)


# ------------------------------------------------------------------------------ DB


def feed(session: Session, monitor_id: int, pattern: str) -> list[list[AlertEvent]]:
    from uptime_sentinel.models import Monitor

    out = []
    for i, ch in enumerate(pattern):
        monitor = session.get(Monitor, monitor_id)
        assert monitor is not None
        events = record_check_result(
            session,
            monitor,
            UP if ch == "S" else DOWN,
            failures_to_open=3,
            successes_to_resolve=2,
            now=NOW + timedelta(minutes=i),
        )
        session.commit()
        out.append([e.event for e in events])
    return out


def test_record_check_result_persists_and_updates_monitor(session: Session) -> None:
    m = make_monitor(session)
    feed(session, m.id, "SF")
    session.refresh(m)
    assert m.consecutive_failures == 1 and m.consecutive_successes == 0
    assert m.last_ok is False and m.last_checked_at == NOW + timedelta(minutes=1)
    assert session.scalar(select(func.count(CheckResult.id))) == 2


def test_record_opens_one_incident_and_emits_one_event(session: Session) -> None:
    m = make_monitor(session)
    events = feed(session, m.id, "FFFFFF")
    assert sum(len(e) for e in events) == 1
    assert events[2] == [AlertEvent.OPENED]
    incidents = session.scalars(select(Incident)).all()
    assert len(incidents) == 1
    assert incidents[0].title == "Example is down"
    assert incidents[0].dedupe_key == f"monitor:{m.id}"
    assert incidents[0].opened_at == NOW + timedelta(minutes=2)


def test_record_resolves_and_emits_one_event(session: Session) -> None:
    m = make_monitor(session)
    events = feed(session, m.id, "FFFSSSS")
    flat = [e for batch in events for e in batch]
    assert flat == [AlertEvent.OPENED, AlertEvent.RESOLVED]
    inc = session.scalars(select(Incident)).one()
    assert inc.status == "resolved"
    assert inc.resolved_at == NOW + timedelta(minutes=4)


def test_record_updates_last_error_while_open(session: Session) -> None:
    m = make_monitor(session)
    feed(session, m.id, "FFF")
    from uptime_sentinel.models import Monitor

    monitor = session.get(Monitor, m.id)
    assert monitor is not None
    record_check_result(
        session,
        monitor,
        CheckOutcome(False, "timeout after 5s"),
        failures_to_open=3,
        successes_to_resolve=2,
        now=NOW,
    )
    session.commit()
    inc = find_open_incident(session, m.dedupe_key)
    assert inc is not None and inc.last_error == "timeout after 5s"


def test_reopen_after_resolve_creates_new_incident(session: Session) -> None:
    m = make_monitor(session)
    feed(session, m.id, "FFFSSFFF")
    rows = session.scalars(select(Incident).order_by(Incident.id)).all()
    assert [r.status for r in rows] == ["resolved", "open"]


def test_open_incident_is_deduplicated_by_key(session: Session) -> None:
    a, created_a = open_incident(
        session, dedupe_key="k", title="t", error="e1", source=IncidentSource.MONITOR
    )
    b, created_b = open_incident(
        session, dedupe_key="k", title="t", error="e2", source=IncidentSource.MONITOR
    )
    assert created_a and not created_b and a.id == b.id
    assert b.last_error == "e2"
    assert resolve_incident(session, "k") is not None
    assert resolve_incident(session, "k") is None  # already resolved
    _, created_c = open_incident(
        session, dedupe_key="k", title="t", error="e3", source=IncidentSource.MONITOR
    )
    assert created_c

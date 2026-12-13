from __future__ import annotations

import math
from datetime import timedelta

import pytest
from sqlalchemy.orm import Session

from tests.conftest import NOW, make_monitor
from uptime_sentinel.models import CheckResult
from uptime_sentinel.slo import (
    allowed_downtime,
    availability,
    burn_rate,
    daily_buckets,
    error_budget_remaining,
    monitor_slo,
    window_slo,
)


def test_availability() -> None:
    assert availability(0, 0) is None
    assert availability(999, 1000) == pytest.approx(0.999)
    assert availability(10, 10) == 1.0


def test_error_budget_untouched_half_and_overspent() -> None:
    assert error_budget_remaining(1.0, 99.9) == pytest.approx(1.0)
    # 99.95% against a 99.9% target: half of the 0.1% budget used.
    assert error_budget_remaining(0.9995, 99.9) == pytest.approx(0.5)
    assert error_budget_remaining(0.999, 99.9) == pytest.approx(0.0, abs=1e-9)
    # 99.8% against 99.9%: spent twice the budget -> -100%.
    assert error_budget_remaining(0.998, 99.9) == pytest.approx(-1.0)
    assert error_budget_remaining(None, 99.9) is None


def test_burn_rate() -> None:
    assert burn_rate(1.0, 99.9) == 0.0
    assert burn_rate(0.999, 99.9) == pytest.approx(1.0)
    # 14.4x is the classic fast-burn page threshold for a 30d 99.9% SLO.
    assert burn_rate(1 - 0.0144, 99.9) == pytest.approx(14.4)
    assert burn_rate(None, 99.9) is None


def test_degenerate_100_percent_target() -> None:
    assert error_budget_remaining(1.0, 100.0) == 1.0
    assert math.isinf(error_budget_remaining(0.99, 100.0) or 0)
    assert burn_rate(1.0, 100.0) == 0.0
    assert math.isinf(burn_rate(0.5, 100.0) or 0)


def test_allowed_downtime() -> None:
    assert allowed_downtime(timedelta(days=30), 99.9) == timedelta(minutes=43, seconds=12)
    assert allowed_downtime(timedelta(days=7), 99.0) == timedelta(hours=1, minutes=40, seconds=48)


def add_results(session: Session, monitor_id: int, *, ago: timedelta, good: int, bad: int) -> None:
    ts = NOW - ago
    session.add_all(
        [CheckResult(monitor_id=monitor_id, checked_at=ts, ok=True) for _ in range(good)]
        + [CheckResult(monitor_id=monitor_id, checked_at=ts, ok=False) for _ in range(bad)]
    )
    session.commit()


def test_window_slo_counts_only_inside_window(session: Session) -> None:
    m = make_monitor(session, slo_target=99.0)
    add_results(session, m.id, ago=timedelta(days=2), good=99, bad=1)
    add_results(session, m.id, ago=timedelta(days=20), good=0, bad=100)
    w7 = window_slo(session, m, 7, now=NOW)
    assert (w7.total_checks, w7.good_checks) == (100, 99)
    assert w7.availability == pytest.approx(0.99)
    assert w7.error_budget_remaining == pytest.approx(0.0, abs=1e-9)
    w30 = window_slo(session, m, 30, now=NOW)
    assert w30.total_checks == 200 and w30.availability == pytest.approx(0.495)
    assert w30.burn_rate == pytest.approx(50.5)


def test_monitor_slo_without_data(session: Session) -> None:
    m = make_monitor(session)
    s = monitor_slo(session, m, now=NOW)
    assert s.burn_rate_1h is None
    assert set(s.windows) == {7, 30}
    assert s.windows[7].availability is None and s.windows[7].error_budget_remaining is None


def test_monitor_slo_short_window_burn(session: Session) -> None:
    m = make_monitor(session, slo_target=99.9)
    add_results(session, m.id, ago=timedelta(minutes=30), good=9, bad=1)
    s = monitor_slo(session, m, now=NOW)
    assert s.burn_rate_1h == pytest.approx(100.0)


def test_daily_buckets_fill_gaps_and_order(session: Session) -> None:
    m = make_monitor(session)
    add_results(session, m.id, ago=timedelta(days=0, hours=1), good=3, bad=1)
    add_results(session, m.id, ago=timedelta(days=5), good=2, bad=0)
    add_results(session, m.id, ago=timedelta(days=200), good=5, bad=5)  # outside window
    buckets = daily_buckets(session, m.id, days=90, now=NOW)
    assert len(buckets) == 90
    assert buckets[-1].day == NOW.date()
    assert buckets[0].day == (NOW - timedelta(days=89)).date()
    assert (buckets[-1].total, buckets[-1].good) == (4, 3)
    assert buckets[-1].uptime == pytest.approx(0.75)
    assert buckets[-6].uptime == 1.0
    assert sum(b.total for b in buckets) == 6
    assert buckets[0].uptime is None

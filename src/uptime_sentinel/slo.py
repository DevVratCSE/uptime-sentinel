"""SLO maths: availability, error budget and burn rate.

Availability is *check-based*: ``good checks / total checks`` in the window.
With a fixed check interval this approximates time-based availability; the
README discusses the trade-off.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta

from sqlalchemy import Integer, case, func, select
from sqlalchemy.orm import Session

from uptime_sentinel.db import utcnow
from uptime_sentinel.models import CheckResult, Monitor


def availability(good: int, total: int) -> float | None:
    """Fraction of good events, or ``None`` when there is no data."""
    if total <= 0:
        return None
    return good / total


def error_budget_remaining(avail: float | None, target_pct: float) -> float | None:
    """Fraction of the error budget left (1.0 = untouched, 0 = spent, negative = overspent).

    budget = 1 - target; consumed = (1 - availability) / budget.
    """
    if avail is None:
        return None
    budget = 1.0 - target_pct / 100.0
    if budget <= 0:
        return 1.0 if avail >= 1.0 else float("-inf")
    return 1.0 - (1.0 - avail) / budget


def burn_rate(avail: float | None, target_pct: float) -> float | None:
    """How fast the budget is being consumed relative to plan.

    1.0 means the budget will be exactly used up at the end of the window;
    14.4 over one hour is the classic "page now" threshold for a 30-day 99.9% SLO.
    """
    if avail is None:
        return None
    budget = 1.0 - target_pct / 100.0
    if budget <= 0:
        return 0.0 if avail >= 1.0 else float("inf")
    return (1.0 - avail) / budget


def allowed_downtime(window: timedelta, target_pct: float) -> timedelta:
    return window * (1.0 - target_pct / 100.0)


@dataclass(frozen=True, slots=True)
class WindowSLO:
    window_days: int
    total_checks: int
    good_checks: int
    availability: float | None
    error_budget_remaining: float | None
    burn_rate: float | None


@dataclass(frozen=True, slots=True)
class MonitorSLO:
    monitor_id: int
    name: str
    target: float
    windows: dict[int, WindowSLO]
    burn_rate_1h: float | None


def _counts(session: Session, monitor_id: int, since: datetime) -> tuple[int, int]:
    good_expr = func.sum(case((CheckResult.ok.is_(True), 1), else_=0))
    row = session.execute(
        select(func.count(CheckResult.id), func.coalesce(good_expr, 0).cast(Integer)).where(
            CheckResult.monitor_id == monitor_id, CheckResult.checked_at >= since
        )
    ).one()
    return int(row[1] or 0), int(row[0] or 0)


def window_slo(
    session: Session, monitor: Monitor, days: int, *, now: datetime | None = None
) -> WindowSLO:
    now = now or utcnow()
    good, total = _counts(session, monitor.id, now - timedelta(days=days))
    avail = availability(good, total)
    return WindowSLO(
        window_days=days,
        total_checks=total,
        good_checks=good,
        availability=avail,
        error_budget_remaining=error_budget_remaining(avail, monitor.slo_target),
        burn_rate=burn_rate(avail, monitor.slo_target),
    )


def monitor_slo(
    session: Session,
    monitor: Monitor,
    *,
    windows: tuple[int, ...] = (7, 30),
    now: datetime | None = None,
) -> MonitorSLO:
    now = now or utcnow()
    good_1h, total_1h = _counts(session, monitor.id, now - timedelta(hours=1))
    return MonitorSLO(
        monitor_id=monitor.id,
        name=monitor.name,
        target=monitor.slo_target,
        windows={d: window_slo(session, monitor, d, now=now) for d in windows},
        burn_rate_1h=burn_rate(availability(good_1h, total_1h), monitor.slo_target),
    )


@dataclass(frozen=True, slots=True)
class DayBucket:
    day: date
    total: int
    good: int

    @property
    def uptime(self) -> float | None:
        return availability(self.good, self.total)


def daily_buckets(
    session: Session, monitor_id: int, *, days: int = 90, now: datetime | None = None
) -> list[DayBucket]:
    """Per-UTC-day check counts for the last ``days`` days, oldest first, gaps filled."""
    now = now or utcnow()
    first_day = (now - timedelta(days=days - 1)).date()
    since = datetime.combine(first_day, datetime.min.time(), tzinfo=now.tzinfo)
    day_expr = func.date(CheckResult.checked_at)
    good_expr = func.sum(case((CheckResult.ok.is_(True), 1), else_=0))
    rows = session.execute(
        select(day_expr, func.count(CheckResult.id), good_expr)
        .where(CheckResult.monitor_id == monitor_id, CheckResult.checked_at >= since)
        .group_by(day_expr)
    ).all()
    by_day: dict[date, tuple[int, int]] = {}
    for raw_day, total, good in rows:
        d = raw_day if isinstance(raw_day, date) else date.fromisoformat(str(raw_day))
        by_day[d] = (int(total), int(good or 0))
    out: list[DayBucket] = []
    for i in range(days):
        d = first_day + timedelta(days=i)
        total, good = by_day.get(d, (0, 0))
        out.append(DayBucket(d, total, good))
    return out

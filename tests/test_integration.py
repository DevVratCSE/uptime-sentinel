"""Tests that need real PostgreSQL / Redis. Skipped unless the URLs are set (CI sets them).

TEST_DATABASE_URL=postgresql+psycopg://sentinel:sentinel@localhost:5432/sentinel_test
TEST_REDIS_URL=redis://localhost:6379/1
"""

from __future__ import annotations

import os
from datetime import timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from tests.conftest import NOW, make_monitor
from uptime_sentinel.config import Settings
from uptime_sentinel.models import CheckResult, Monitor
from uptime_sentinel.slo import daily_buckets
from uptime_sentinel.worker.scheduler import RQEnqueuer, claim_due_monitors

pytestmark = pytest.mark.integration

needs_postgres = pytest.mark.skipif(
    not os.environ.get("TEST_DATABASE_URL", "").startswith("postgresql"),
    reason="TEST_DATABASE_URL does not point at PostgreSQL",
)
needs_redis = pytest.mark.skipif(
    not os.environ.get("TEST_REDIS_URL"), reason="TEST_REDIS_URL not set"
)


@needs_postgres
def test_skip_locked_prevents_double_claim(
    engine: Engine, session_factory: sessionmaker[Session]
) -> None:
    with session_factory() as setup:
        a = make_monitor(setup, name="a")
        b = make_monitor(setup, name="b")

    with session_factory() as scheduler_one, session_factory() as scheduler_two:
        # Scheduler one locks monitor `a` and has not committed yet.
        locked = scheduler_one.scalars(
            select(Monitor).where(Monitor.id == a.id).with_for_update(skip_locked=True)
        ).all()
        assert [m.id for m in locked] == [a.id]
        # Scheduler two must skip the locked row instead of claiming it again.
        assert claim_due_monitors(scheduler_two, now=NOW) == [b.id]
        scheduler_one.rollback()


@needs_postgres
def test_daily_buckets_use_utc_days_on_postgres(session: Session) -> None:
    m = make_monitor(session)
    # 00:30 UTC belongs to "today" in UTC even if the server's local zone is behind UTC.
    ts = NOW.replace(hour=0, minute=30)
    session.add(CheckResult(monitor_id=m.id, checked_at=ts, ok=True))
    session.commit()
    buckets = daily_buckets(session, m.id, days=2, now=NOW)
    assert buckets[-1].day == NOW.date() and buckets[-1].total == 1


@needs_redis
def test_rq_round_trip_with_real_redis(
    settings: Settings,
    session: Session,
    monkeypatch: pytest.MonkeyPatch,
    session_factory: sessionmaker[Session],
) -> None:
    from redis import Redis
    from rq import SimpleWorker

    from uptime_sentinel.worker import jobs

    monkeypatch.setattr(jobs, "get_sessionmaker", lambda: session_factory)
    monkeypatch.setattr(jobs, "get_settings", lambda: settings)

    old = NOW - timedelta(days=settings.result_retention_days + 30)
    m = make_monitor(session)
    session.add(CheckResult(monitor_id=m.id, checked_at=old, ok=True))
    session.commit()

    conn = Redis.from_url(os.environ["TEST_REDIS_URL"])
    conn.flushdb()
    enq = RQEnqueuer(settings.model_copy(update={"queue_name": "sentinel-it"}), connection=conn)
    enq.enqueue_maintenance("run_prune")
    worker = SimpleWorker([enq.queue], connection=conn)
    assert worker.work(burst=True)
    session.expire_all()
    assert session.scalars(select(CheckResult)).all() == []

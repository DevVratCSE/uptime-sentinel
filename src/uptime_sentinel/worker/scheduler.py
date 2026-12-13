"""Scheduler: find monitors that are due and hand them to the queue.

Claiming works by moving ``next_check_at`` forward *before* enqueueing, inside
one transaction. On PostgreSQL the due rows are selected ``FOR UPDATE SKIP
LOCKED`` so two scheduler replicas never claim the same monitor. On SQLite the
locking clause is simply omitted (single-process dev only).
"""

from __future__ import annotations

import logging
import signal
import time
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Protocol

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from uptime_sentinel.config import Settings
from uptime_sentinel.db import utcnow
from uptime_sentinel.models import Monitor

log = logging.getLogger(__name__)


class Enqueuer(Protocol):
    def enqueue_check(self, monitor_id: int) -> None: ...
    def enqueue_maintenance(self, name: str) -> None: ...


class RQEnqueuer:
    def __init__(self, settings: Settings, connection: object | None = None) -> None:
        from redis import Redis
        from rq import Queue

        conn = connection if connection is not None else Redis.from_url(settings.redis_url)
        self.queue = Queue(settings.queue_name, connection=conn)  # type: ignore[arg-type]
        self.job_timeout = settings.check_job_timeout_seconds

    def enqueue_check(self, monitor_id: int) -> None:
        self.queue.enqueue(
            "uptime_sentinel.worker.jobs.run_monitor_check",
            monitor_id,
            job_timeout=self.job_timeout,
            result_ttl=300,
            failure_ttl=86400,
        )

    def enqueue_maintenance(self, name: str) -> None:
        self.queue.enqueue(f"uptime_sentinel.worker.jobs.{name}", job_timeout=300)


class InlineEnqueuer:
    """Runs jobs synchronously. For local dev without Redis, and for tests."""

    def __init__(self, run_check: Callable[[int], object] | None = None) -> None:
        from uptime_sentinel.worker import jobs

        self._run_check = run_check or jobs.run_monitor_check
        self._jobs = jobs
        self.ran: list[int] = []

    def enqueue_check(self, monitor_id: int) -> None:
        self.ran.append(monitor_id)
        self._run_check(monitor_id)

    def enqueue_maintenance(self, name: str) -> None:
        getattr(self._jobs, name)()


def claim_due_monitors(
    session: Session, now: datetime | None = None, limit: int = 500
) -> list[int]:
    """Return IDs of due monitors and push their ``next_check_at`` forward. Commits."""
    now = now or utcnow()
    stmt = (
        select(Monitor)
        .where(Monitor.enabled.is_(True))
        .where(or_(Monitor.next_check_at.is_(None), Monitor.next_check_at <= now))
        .order_by(Monitor.next_check_at.asc().nulls_first(), Monitor.id)
        .limit(limit)
        .with_for_update(skip_locked=True)
    )
    due = list(session.scalars(stmt).all())
    for monitor in due:
        monitor.next_check_at = now + timedelta(seconds=max(monitor.interval_seconds, 10))
    session.commit()
    return [m.id for m in due]


def tick(session: Session, enqueuer: Enqueuer, now: datetime | None = None) -> list[int]:
    ids = claim_due_monitors(session, now)
    for monitor_id in ids:
        try:
            enqueuer.enqueue_check(monitor_id)
        except Exception:
            log.exception("failed to enqueue monitor %s", monitor_id)
    return ids


class _Stop:
    def __init__(self) -> None:
        self.requested = False

    def __call__(self, *_: object) -> None:
        self.requested = True


def run_forever(
    session_factory: Callable[[], Session],
    enqueuer: Enqueuer,
    settings: Settings,
) -> None:  # pragma: no cover - long-running loop, covered by tick() tests
    stop = _Stop()
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    last_retry = last_prune = 0.0
    log.info(
        "scheduler started (mode=%s, tick=%ss)",
        settings.queue_mode,
        settings.scheduler_tick_seconds,
    )
    while not stop.requested:
        started = time.monotonic()
        try:
            with session_factory() as session:
                ids = tick(session, enqueuer)
            if ids:
                log.info("enqueued %d checks", len(ids))
            if started - last_retry > 60:
                enqueuer.enqueue_maintenance("run_alert_retries")
                enqueuer.enqueue_maintenance("run_agent_staleness")
                last_retry = started
            if started - last_prune > 3600:
                enqueuer.enqueue_maintenance("run_prune")
                last_prune = started
        except Exception:
            log.exception("scheduler tick failed")
        remaining = settings.scheduler_tick_seconds - (time.monotonic() - started)
        if remaining > 0:
            time.sleep(remaining)
    log.info("scheduler stopped")

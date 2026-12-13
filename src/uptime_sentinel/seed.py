"""Demo data: a handful of monitors against public test endpoints.

``--with-history`` additionally writes *synthetic* check results for the last
90 days so the status page has something to draw. That data is fake by design
and labelled as such in the README; never use it to claim real uptime.
"""

from __future__ import annotations

import random
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from uptime_sentinel.agents import generate_token, hash_token
from uptime_sentinel.db import utcnow
from uptime_sentinel.models import Agent, CheckResult, Monitor

DEMO_MONITORS: list[dict[str, object]] = [
    {
        "name": "Example website",
        "type": "http",
        "target": "https://example.com/",
        "expected_status": 200,
        "keyword": "Example Domain",
        "interval_seconds": 60,
        "slo_target": 99.9,
    },
    {
        "name": "Example.org website",
        "type": "http",
        "target": "https://example.org/",
        "interval_seconds": 120,
        "slo_target": 99.5,
    },
    {
        "name": "HTTP test endpoint",
        "type": "http",
        "target": "https://httpbin.org/status/200",
        "expected_status": 200,
        "interval_seconds": 300,
        "slo_target": 99.0,
    },
    {
        "name": "Example DNS (A record)",
        "type": "dns",
        "target": "example.com",
        "dns_record_type": "A",
        "interval_seconds": 300,
        "slo_target": 99.9,
    },
    {
        "name": "Example HTTPS port",
        "type": "tcp",
        "target": "example.com:443",
        "interval_seconds": 120,
        "slo_target": 99.9,
    },
    {
        "name": "Example TLS certificate",
        "type": "ssl",
        "target": "example.com:443",
        "ssl_warn_days": 14,
        "interval_seconds": 3600,
        "slo_target": 99.0,
    },
]


@dataclass
class SeedReport:
    monitors_created: int
    agent_token: str | None
    synthetic_results: int


def seed_demo(
    session: Session,
    *,
    with_history: bool = False,
    rng_seed: int = 7,
    now: datetime | None = None,
) -> SeedReport:
    created = 0
    for spec in DEMO_MONITORS:
        if session.scalars(select(Monitor).where(Monitor.name == spec["name"])).first():
            continue
        session.add(Monitor(**spec))
        created += 1

    token: str | None = None
    if session.scalars(select(Agent).where(Agent.name == "demo-server")).first() is None:
        token = generate_token()
        session.add(Agent(name="demo-server", token_hash=hash_token(token)))
    session.commit()

    written = 0
    if with_history:
        written = _synthetic_history(session, random.Random(rng_seed), now or utcnow())  # noqa: S311
    return SeedReport(created, token, written)


def _synthetic_history(session: Session, rng: random.Random, now: datetime) -> int:
    """~24 results per day per monitor with an occasional bad day. Synthetic!"""
    written = 0
    monitors = session.scalars(select(Monitor)).all()
    for monitor in monitors:
        has_history = session.scalars(
            select(CheckResult.id).where(CheckResult.monitor_id == monitor.id).limit(1)
        ).first()
        if has_history:
            continue
        rows = []
        for day in range(90, 0, -1):
            bad_day = rng.random() < 0.05
            for hour in range(24):
                ts = now - timedelta(days=day, hours=-hour)
                ok = not (bad_day and rng.random() < 0.25)
                rows.append(
                    CheckResult(
                        monitor_id=monitor.id,
                        checked_at=ts,
                        ok=ok,
                        latency_ms=round(rng.uniform(40, 400), 1),
                        status_code=200 if ok and monitor.type == "http" else None,
                        detail="synthetic demo data",
                    )
                )
        session.add_all(rows)
        written += len(rows)
    session.commit()
    return written

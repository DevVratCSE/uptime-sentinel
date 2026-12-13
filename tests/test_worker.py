"""Scheduler, maintenance jobs, agent thresholds, seed data and CLI."""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from tests.conftest import NOW, make_monitor
from uptime_sentinel import cli
from uptime_sentinel.agents import (
    Threshold,
    apply_agent_metric,
    evaluate_threshold,
    hash_token,
    heartbeat_key,
    thresholds_for,
)
from uptime_sentinel.config import Settings
from uptime_sentinel.db import utcnow
from uptime_sentinel.incidents import find_open_incident
from uptime_sentinel.models import Agent, AgentMetric, AlertEvent, CheckResult, Monitor
from uptime_sentinel.seed import DEMO_MONITORS, seed_demo
from uptime_sentinel.worker.jobs import check_stale_agents, prune_old_data
from uptime_sentinel.worker.scheduler import InlineEnqueuer, RQEnqueuer, claim_due_monitors, tick

# ------------------------------------------------------------------------------ scheduler


def test_claim_due_monitors(session: Session) -> None:
    never = make_monitor(session, name="never-checked")
    due = make_monitor(session, name="due", next_check_at=NOW - timedelta(seconds=1))
    make_monitor(session, name="future", next_check_at=NOW + timedelta(minutes=5))
    make_monitor(session, name="disabled", enabled=False)

    ids = claim_due_monitors(session, now=NOW)
    assert sorted(ids) == sorted([never.id, due.id])
    session.refresh(due)
    assert due.next_check_at == NOW + timedelta(seconds=60)
    # Claimed monitors are not handed out again in the same interval.
    assert claim_due_monitors(session, now=NOW + timedelta(seconds=30)) == []
    assert sorted(claim_due_monitors(session, now=NOW + timedelta(seconds=61))) == sorted(
        [never.id, due.id]
    )


def test_tick_enqueues_and_survives_enqueue_errors(session: Session) -> None:
    a = make_monitor(session, name="a")
    b = make_monitor(session, name="b")
    calls: list[int] = []

    def run(monitor_id: int) -> None:
        calls.append(monitor_id)
        if monitor_id == a.id:
            raise RuntimeError("redis down")

    enq = InlineEnqueuer(run_check=run)
    assert sorted(tick(session, enq, now=NOW)) == sorted([a.id, b.id])
    assert sorted(calls) == sorted([a.id, b.id])


def test_rq_enqueuer_puts_jobs_on_queue(settings: Settings) -> None:
    fakeredis = pytest.importorskip("fakeredis")
    enq = RQEnqueuer(settings, connection=fakeredis.FakeStrictRedis())
    enq.enqueue_check(42)
    enq.enqueue_maintenance("run_prune")
    jobs = enq.queue.get_jobs()
    assert [j.func_name for j in jobs] == [
        "uptime_sentinel.worker.jobs.run_monitor_check",
        "uptime_sentinel.worker.jobs.run_prune",
    ]
    assert jobs[0].args == (42,)
    assert jobs[0].timeout == settings.check_job_timeout_seconds


# ------------------------------------------------------------------------------ thresholds


def metric(**kw: float | int | None) -> AgentMetric:
    return AgentMetric(**kw)


def test_thresholds_for_computes_load_per_cpu(settings: Settings) -> None:
    ts = {t.key: t for t in thresholds_for(metric(load5=6.0, cpu_count=4), settings)}
    assert ts["load"].value == 1.5
    assert ts["disk"].value is None
    assert ts["disk"].unit == "%" and ts["load"].unit == ""


@pytest.mark.parametrize(
    ("value", "breached", "recovered"),
    [
        (95.0, True, False),
        (90.0, False, False),
        (87.0, False, False),
        (84.9, False, True),
        (None, False, False),
    ],
)
def test_evaluate_threshold_hysteresis(
    value: float | None, breached: bool, recovered: bool
) -> None:
    v = evaluate_threshold(Threshold("disk", "Disk usage", 90.0, value), hysteresis=5.0)
    assert (v.breached, v.recovered) == (breached, recovered)


def test_load_hysteresis_is_proportional() -> None:
    v = evaluate_threshold(Threshold("load", "Load", 2.0, 1.85), hysteresis=5.0)
    assert not v.breached and v.recovered is True  # 1.85 < 2.0 - 0.1
    v = evaluate_threshold(Threshold("load", "Load", 2.0, 1.95), hysteresis=5.0)
    assert not v.recovered


def make_agent(session: Session, name: str = "web-1") -> Agent:
    agent = Agent(name=name, token_hash=hash_token(name), last_seen_at=utcnow())
    session.add(agent)
    session.commit()
    return agent


def test_apply_agent_metric_opens_per_resource(session: Session, settings: Settings) -> None:
    agent = make_agent(session)
    m = metric(
        disk_used_pct=95,
        inodes_used_pct=97,
        mem_used_pct=50,
        swap_used_pct=90,
        load5=10,
        cpu_count=2,
    )
    events = apply_agent_metric(session, agent, m, settings)
    session.commit()
    assert len(events) == 4 and all(e.event is AlertEvent.OPENED for e in events)
    assert find_open_incident(session, f"agent:{agent.id}:mem") is None
    assert apply_agent_metric(session, agent, m, settings) == []  # deduped


def test_stale_agent_heartbeat_incident(session: Session, settings: Settings) -> None:
    agent = make_agent(session)
    agent.last_seen_at = NOW - timedelta(minutes=30)
    session.commit()
    events = check_stale_agents(session, settings, now=NOW)
    assert len(events) == 1
    assert check_stale_agents(session, settings, now=NOW) == []  # deduped
    # The next report resolves it.
    resolved = apply_agent_metric(session, agent, metric(disk_used_pct=10), settings, now=NOW)
    assert [e.event for e in resolved] == [AlertEvent.RESOLVED]
    assert find_open_incident(session, heartbeat_key(agent.id)) is None


# ------------------------------------------------------------------------------ maintenance


def test_prune_old_data(session: Session, settings: Settings) -> None:
    m = make_monitor(session)
    agent = make_agent(session)
    old = utcnow() - timedelta(days=settings.result_retention_days + 1)
    session.add_all(
        [
            CheckResult(monitor_id=m.id, checked_at=old, ok=True),
            CheckResult(monitor_id=m.id, checked_at=utcnow(), ok=True),
            AgentMetric(agent_id=agent.id, collected_at=old),
        ]
    )
    session.commit()
    assert prune_old_data(session, settings) == 2
    assert session.scalar(select(func.count(CheckResult.id))) == 1


def test_deleting_monitor_cascades(session: Session) -> None:
    m = make_monitor(session)
    session.add(CheckResult(monitor_id=m.id, ok=True))
    session.commit()
    session.delete(m)
    session.commit()
    assert session.scalar(select(func.count(CheckResult.id))) == 0


# ------------------------------------------------------------------------------ seed + CLI


def test_seed_demo_is_idempotent(session: Session) -> None:
    first = seed_demo(session, with_history=True, now=NOW)
    assert first.monitors_created == len(DEMO_MONITORS)
    assert first.agent_token is not None
    assert first.synthetic_results == len(DEMO_MONITORS) * 90 * 24
    second = seed_demo(session, with_history=True, now=NOW)
    assert (second.monitors_created, second.agent_token, second.synthetic_results) == (0, None, 0)
    targets = [m.target for m in session.scalars(select(Monitor))]
    assert all("example" in t or "httpbin.org" in t for t in targets)


def test_cli_seed_and_create_agent(
    session_factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(cli, "get_sessionmaker", lambda: session_factory)
    assert cli.main(["seed-demo"]) == 0
    assert "monitors created: 6" in capsys.readouterr().out
    assert cli.main(["create-agent", "edge-1"]) == 0
    token = capsys.readouterr().out.strip()
    with session_factory() as s:
        agent = s.scalars(select(Agent).where(Agent.name == "edge-1")).one()
        assert agent.token_hash == hash_token(token)


def test_cli_check_missing_monitor(
    session_factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
    settings: Settings,
) -> None:
    monkeypatch.setattr(cli, "get_sessionmaker", lambda: session_factory)
    monkeypatch.setattr(cli, "get_settings", lambda: settings)
    assert cli.main(["check", "999"]) == 1


# ------------------------------------------------------------------------------ entry points


@pytest.fixture
def patched_jobs(
    monkeypatch: pytest.MonkeyPatch, session_factory: sessionmaker[Session], settings: Settings
) -> list[str]:
    """Point the RQ entry points at the test DB and record alert deliveries."""
    from uptime_sentinel.worker import jobs

    delivered: list[str] = []

    class Sender:
        def send(self, message: object) -> None:
            delivered.append(getattr(message, "event", "?"))

    monkeypatch.setattr(jobs, "get_sessionmaker", lambda: session_factory)
    monkeypatch.setattr(jobs, "get_settings", lambda: settings)
    monkeypatch.setattr(
        jobs, "default_sender_factory", lambda s, c, f=None: lambda channel: Sender()
    )
    return delivered


def test_rq_entry_points(
    patched_jobs: list[str], session_factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    from uptime_sentinel.checks.base import CheckOutcome
    from uptime_sentinel.models import AlertChannel
    from uptime_sentinel.worker import jobs

    with session_factory() as s:
        m = make_monitor(s)
        s.add(AlertChannel(name="hook", type="webhook", config={"url": "https://h.test"}))
        agent = make_agent(s)
        agent.last_seen_at = utcnow() - timedelta(hours=2)
        s.commit()
        monitor_id = m.id

    monkeypatch.setattr(jobs, "run_check", lambda spec, user_agent: CheckOutcome(False, "down"))
    for _ in range(3):
        assert jobs.run_monitor_check(monitor_id).startswith("ok=False")
    assert patched_jobs == ["opened"]
    assert jobs.run_monitor_check(999) == "skipped"
    assert jobs.run_agent_staleness() == "opened=1 sent=1"
    assert jobs.run_alert_retries() == "sent=0 failed=0"
    assert jobs.run_prune() == "deleted=0"
    assert jobs.run_dispatch([(1, "opened")]) == "sent=0 failed=0"  # already delivered


def test_event_sink_inline_uses_background_task(settings: Settings) -> None:
    from fastapi import BackgroundTasks

    from uptime_sentinel.api.deps import get_event_sink
    from uptime_sentinel.incidents import IncidentEvent

    bg = BackgroundTasks()
    sink = get_event_sink(settings, bg)
    sink([])
    assert bg.tasks == []
    sink([IncidentEvent(1, AlertEvent.OPENED)])
    assert len(bg.tasks) == 1 and bg.tasks[0].args == ([(1, "opened")],)


def test_event_sink_rq_mode_enqueues(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    fakeredis = pytest.importorskip("fakeredis")
    import redis
    from fastapi import BackgroundTasks
    from rq import Queue

    from uptime_sentinel.api.deps import get_event_sink
    from uptime_sentinel.incidents import IncidentEvent

    fake = fakeredis.FakeStrictRedis()
    monkeypatch.setattr(redis.Redis, "from_url", classmethod(lambda cls, url: fake))
    rq_settings = settings.model_copy(update={"queue_mode": "rq"})
    bg = BackgroundTasks()
    get_event_sink(rq_settings, bg)([IncidentEvent(5, AlertEvent.RESOLVED)])
    assert bg.tasks == []
    job = Queue(rq_settings.queue_name, connection=fake).get_jobs()[0]
    assert job.func_name == "uptime_sentinel.worker.jobs.run_dispatch"
    assert job.args == ([(5, "resolved")],)


def test_event_sink_rq_falls_back_when_redis_is_down(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    import redis
    from fastapi import BackgroundTasks

    from uptime_sentinel.api.deps import get_event_sink
    from uptime_sentinel.incidents import IncidentEvent

    def broken(cls: object, url: str) -> None:
        raise redis.ConnectionError("down")

    monkeypatch.setattr(redis.Redis, "from_url", classmethod(broken))
    bg = BackgroundTasks()
    get_event_sink(settings.model_copy(update={"queue_mode": "rq"}), bg)(
        [IncidentEvent(1, AlertEvent.OPENED)]
    )
    assert len(bg.tasks) == 1


def test_rq_worker_executes_check_job_end_to_end(
    patched_jobs: list[str],
    session_factory: sessionmaker[Session],
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Scheduler tick -> RQ queue (fakeredis) -> SimpleWorker -> DB result."""
    fakeredis = pytest.importorskip("fakeredis")
    from rq import SimpleWorker

    from uptime_sentinel.checks.base import CheckOutcome
    from uptime_sentinel.worker import jobs

    monkeypatch.setattr(
        jobs, "run_check", lambda spec, user_agent: CheckOutcome(True, "ok", latency_ms=3.0)
    )
    conn = fakeredis.FakeStrictRedis()
    enq = RQEnqueuer(settings, connection=conn)
    with session_factory() as s:
        make_monitor(s, name="queued")
        assert len(tick(s, enq)) == 1
    assert SimpleWorker([enq.queue], connection=conn).work(burst=True)
    with session_factory() as s:
        result = s.scalars(select(CheckResult)).one()
        assert result.ok and result.latency_ms == 3.0

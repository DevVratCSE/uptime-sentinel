"""REST endpoints under ``/api/v1``."""

from __future__ import annotations

from datetime import timedelta
from typing import Annotated

from fastapi import APIRouter, HTTPException, Query, Response, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from uptime_sentinel.agents import apply_agent_metric, generate_token, hash_token
from uptime_sentinel.alerts.channels import redact_config
from uptime_sentinel.api.deps import (
    AdminDep,
    AgentDep,
    EventSinkDep,
    ReadDep,
    SessionDep,
    SettingsDep,
)
from uptime_sentinel.api.schemas import (
    AgentCreate,
    AgentCreated,
    AgentMetricOut,
    AgentOut,
    ChannelCreate,
    ChannelOut,
    CheckResultOut,
    IncidentOut,
    MetricAccepted,
    MetricIn,
    MonitorCreate,
    MonitorOut,
    MonitorUpdate,
    SLOOut,
    SLOWindowOut,
    _validate_target,
)
from uptime_sentinel.db import utcnow
from uptime_sentinel.models import (
    Agent,
    AgentMetric,
    AlertChannel,
    AlertEvent,
    ChannelType,
    CheckResult,
    Incident,
    IncidentStatus,
    Monitor,
    MonitorType,
)
from uptime_sentinel.slo import MonitorSLO, allowed_downtime, monitor_slo

router = APIRouter(prefix="/api/v1")


def _pct(x: float | None) -> float | None:
    return None if x is None else round(x * 100.0, 4)


def _get_monitor(session: SessionDep, monitor_id: int) -> Monitor:
    monitor = session.get(Monitor, monitor_id)
    if monitor is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "monitor not found")
    return monitor


def _commit_or_conflict(session: SessionDep, what: str) -> None:
    try:
        session.commit()
    except IntegrityError as exc:
        session.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, f"{what} with that name exists") from exc


# ---------------------------------------------------------------------------- monitors


@router.get("/monitors", response_model=list[MonitorOut], tags=["monitors"], dependencies=[ReadDep])
def list_monitors(session: SessionDep) -> list[Monitor]:
    return list(session.scalars(select(Monitor).order_by(Monitor.id)).all())


@router.post(
    "/monitors",
    response_model=MonitorOut,
    status_code=status.HTTP_201_CREATED,
    tags=["monitors"],
    dependencies=[AdminDep],
)
def create_monitor(body: MonitorCreate, session: SessionDep) -> Monitor:
    monitor = Monitor(**body.model_dump(mode="json"))
    session.add(monitor)
    _commit_or_conflict(session, "monitor")
    session.refresh(monitor)
    return monitor


@router.get(
    "/monitors/{monitor_id}", response_model=MonitorOut, tags=["monitors"], dependencies=[ReadDep]
)
def get_monitor(monitor_id: int, session: SessionDep) -> Monitor:
    return _get_monitor(session, monitor_id)


@router.patch(
    "/monitors/{monitor_id}", response_model=MonitorOut, tags=["monitors"], dependencies=[AdminDep]
)
def update_monitor(monitor_id: int, body: MonitorUpdate, session: SessionDep) -> Monitor:
    monitor = _get_monitor(session, monitor_id)
    changes = body.model_dump(exclude_unset=True)
    target = changes.get("target", monitor.target)
    rtype = changes.get("dns_record_type", monitor.dns_record_type)
    try:
        _validate_target(MonitorType(monitor.type), target, rtype)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    for key, value in changes.items():
        setattr(monitor, key, value)
    if {"interval_seconds", "enabled", "target"} & changes.keys():
        monitor.next_check_at = None  # re-check soon with the new settings
    _commit_or_conflict(session, "monitor")
    session.refresh(monitor)
    return monitor


@router.delete(
    "/monitors/{monitor_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    tags=["monitors"],
    dependencies=[AdminDep],
)
def delete_monitor(monitor_id: int, session: SessionDep) -> Response:
    session.delete(_get_monitor(session, monitor_id))
    session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get(
    "/monitors/{monitor_id}/results",
    response_model=list[CheckResultOut],
    tags=["monitors"],
    dependencies=[ReadDep],
)
def list_results(
    monitor_id: int,
    session: SessionDep,
    limit: Annotated[int, Query(ge=1, le=1000)] = 100,
) -> list[CheckResult]:
    _get_monitor(session, monitor_id)
    stmt = (
        select(CheckResult)
        .where(CheckResult.monitor_id == monitor_id)
        .order_by(CheckResult.checked_at.desc(), CheckResult.id.desc())
        .limit(limit)
    )
    return list(session.scalars(stmt).all())


# ---------------------------------------------------------------------------- SLO


def _slo_out(s: MonitorSLO) -> SLOOut:
    return SLOOut(
        monitor_id=s.monitor_id,
        name=s.name,
        target_pct=s.target,
        burn_rate_1h=None if s.burn_rate_1h is None else round(s.burn_rate_1h, 4),
        windows=[
            SLOWindowOut(
                window_days=w.window_days,
                total_checks=w.total_checks,
                good_checks=w.good_checks,
                availability_pct=_pct(w.availability),
                error_budget_remaining_pct=_pct(w.error_budget_remaining),
                burn_rate=None if w.burn_rate is None else round(w.burn_rate, 4),
                allowed_downtime_minutes=round(
                    allowed_downtime(timedelta(days=w.window_days), s.target).total_seconds()
                    / 60.0,
                    2,
                ),
            )
            for w in s.windows.values()
        ],
    )


@router.get("/slo", response_model=list[SLOOut], tags=["slo"], dependencies=[ReadDep])
def slo_summary(session: SessionDep) -> list[SLOOut]:
    monitors = session.scalars(select(Monitor).order_by(Monitor.id)).all()
    now = utcnow()
    return [_slo_out(monitor_slo(session, m, now=now)) for m in monitors]


@router.get(
    "/monitors/{monitor_id}/slo", response_model=SLOOut, tags=["slo"], dependencies=[ReadDep]
)
def slo_for_monitor(monitor_id: int, session: SessionDep) -> SLOOut:
    return _slo_out(monitor_slo(session, _get_monitor(session, monitor_id)))


# ---------------------------------------------------------------------------- incidents


@router.get(
    "/incidents", response_model=list[IncidentOut], tags=["incidents"], dependencies=[ReadDep]
)
def list_incidents(
    session: SessionDep,
    status_filter: Annotated[IncidentStatus | None, Query(alias="status")] = None,
    monitor_id: int | None = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
) -> list[Incident]:
    stmt = select(Incident).order_by(Incident.opened_at.desc(), Incident.id.desc()).limit(limit)
    if status_filter is not None:
        stmt = stmt.where(Incident.status == status_filter.value)
    if monitor_id is not None:
        stmt = stmt.where(Incident.monitor_id == monitor_id)
    return list(session.scalars(stmt).all())


@router.get(
    "/incidents/{incident_id}",
    response_model=IncidentOut,
    tags=["incidents"],
    dependencies=[ReadDep],
)
def get_incident(incident_id: int, session: SessionDep) -> Incident:
    incident = session.get(Incident, incident_id)
    if incident is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "incident not found")
    return incident


# ---------------------------------------------------------------------------- agents


@router.post(
    "/agents",
    response_model=AgentCreated,
    status_code=status.HTTP_201_CREATED,
    tags=["agents"],
    dependencies=[AdminDep],
)
def create_agent(body: AgentCreate, session: SessionDep) -> AgentCreated:
    token = generate_token()
    agent = Agent(name=body.name, token_hash=hash_token(token))
    session.add(agent)
    _commit_or_conflict(session, "agent")
    session.refresh(agent)
    return AgentCreated(
        id=agent.id,
        name=agent.name,
        hostname=agent.hostname,
        last_seen_at=agent.last_seen_at,
        created_at=agent.created_at,
        token=token,
    )


@router.get("/agents", response_model=list[AgentOut], tags=["agents"], dependencies=[ReadDep])
def list_agents(session: SessionDep) -> list[Agent]:
    return list(session.scalars(select(Agent).order_by(Agent.id)).all())


@router.delete(
    "/agents/{agent_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    tags=["agents"],
    dependencies=[AdminDep],
)
def delete_agent(agent_id: int, session: SessionDep) -> Response:
    agent = session.get(Agent, agent_id)
    if agent is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "agent not found")
    session.delete(agent)
    session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get(
    "/agents/{agent_id}/metrics",
    response_model=list[AgentMetricOut],
    tags=["agents"],
    dependencies=[ReadDep],
)
def list_agent_metrics(
    agent_id: int,
    session: SessionDep,
    limit: Annotated[int, Query(ge=1, le=1000)] = 60,
) -> list[AgentMetric]:
    if session.get(Agent, agent_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "agent not found")
    stmt = (
        select(AgentMetric)
        .where(AgentMetric.agent_id == agent_id)
        .order_by(AgentMetric.collected_at.desc(), AgentMetric.id.desc())
        .limit(limit)
    )
    return list(session.scalars(stmt).all())


@router.post(
    "/ingest/metrics",
    response_model=MetricAccepted,
    status_code=status.HTTP_202_ACCEPTED,
    tags=["agents"],
)
def ingest_metrics(
    body: MetricIn,
    session: SessionDep,
    settings: SettingsDep,
    sink: EventSinkDep,
    agent: AgentDep,
) -> MetricAccepted:
    """Agent ingest. Authenticated with the per-agent token, not the admin token."""
    now = utcnow()
    collected = body.collected_at or now
    if collected > now + timedelta(minutes=5):
        collected = now  # don't trust clocks that run ahead
    metric = AgentMetric(
        agent_id=agent.id,
        collected_at=collected,
        **body.model_dump(exclude={"hostname", "collected_at"}),
    )
    session.add(metric)
    agent.last_seen_at = now
    if body.hostname:
        agent.hostname = body.hostname
    session.flush()
    events = apply_agent_metric(session, agent, metric, settings, now=now)
    session.commit()
    sink(events)
    return MetricAccepted(
        agent_id=agent.id,
        metric_id=metric.id,
        incidents_opened=sum(1 for e in events if e.event is AlertEvent.OPENED),
        incidents_resolved=sum(1 for e in events if e.event is AlertEvent.RESOLVED),
    )


# ---------------------------------------------------------------------------- channels


def _channel_out(c: AlertChannel) -> ChannelOut:
    return ChannelOut(
        id=c.id,
        name=c.name,
        type=ChannelType(c.type),
        config=redact_config(c.config or {}),
        enabled=c.enabled,
        created_at=c.created_at,
    )


@router.get(
    "/channels", response_model=list[ChannelOut], tags=["channels"], dependencies=[AdminDep]
)
def list_channels(session: SessionDep) -> list[ChannelOut]:
    rows = session.scalars(select(AlertChannel).order_by(AlertChannel.id)).all()
    return [_channel_out(c) for c in rows]


@router.post(
    "/channels",
    response_model=ChannelOut,
    status_code=status.HTTP_201_CREATED,
    tags=["channels"],
    dependencies=[AdminDep],
)
def create_channel(body: ChannelCreate, session: SessionDep) -> ChannelOut:
    channel = AlertChannel(
        name=body.name, type=body.type.value, config=body.config, enabled=body.enabled
    )
    session.add(channel)
    _commit_or_conflict(session, "channel")
    session.refresh(channel)
    return _channel_out(channel)


@router.delete(
    "/channels/{channel_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    tags=["channels"],
    dependencies=[AdminDep],
)
def delete_channel(channel_id: int, session: SessionDep) -> Response:
    channel = session.get(AlertChannel, channel_id)
    if channel is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "channel not found")
    session.delete(channel)
    session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)

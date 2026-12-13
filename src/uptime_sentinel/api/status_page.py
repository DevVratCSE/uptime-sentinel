"""Public status page (server-rendered, no JavaScript) and its JSON twin."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import select
from sqlalchemy.orm import Session

from uptime_sentinel.api.deps import SessionDep, SettingsDep
from uptime_sentinel.db import utcnow
from uptime_sentinel.models import Incident, IncidentSource, IncidentStatus, Monitor
from uptime_sentinel.slo import daily_buckets, window_slo

TEMPLATES = Jinja2Templates(directory=str(Path(__file__).resolve().parent.parent / "templates"))

router = APIRouter()


@dataclass(frozen=True, slots=True)
class Bar:
    day: str
    uptime_pct: float | None
    level: str  # up | degraded | down | nodata


@dataclass(frozen=True, slots=True)
class ServiceView:
    id: int
    name: str
    type: str
    state: str  # operational | outage | unknown | paused
    uptime_90d_pct: float | None
    availability_30d_pct: float | None
    slo_target_pct: float
    error_budget_remaining_pct: float | None
    bars: list[Bar]


@dataclass(frozen=True, slots=True)
class IncidentView:
    id: int
    title: str
    status: str
    opened_at: str
    resolved_at: str | None
    duration: str


@dataclass(frozen=True, slots=True)
class StatusView:
    title: str
    overall: str  # operational | partial | major | unknown
    overall_label: str
    generated_at: str
    services: list[ServiceView]
    open_incidents: list[IncidentView]
    recent_incidents: list[IncidentView]


def bar_level(uptime: float | None) -> str:
    if uptime is None:
        return "nodata"
    if uptime >= 0.999:
        return "up"
    if uptime >= 0.95:
        return "degraded"
    return "down"


def humanize_duration(delta: timedelta) -> str:
    minutes = int(delta.total_seconds() // 60)
    if minutes < 1:
        return "under a minute"
    if minutes < 60:
        return f"{minutes} min"
    hours, mins = divmod(minutes, 60)
    if hours < 48:
        return f"{hours} h {mins} min" if mins else f"{hours} h"
    return f"{hours // 24} days"


def _incident_view(i: Incident, now: datetime) -> IncidentView:
    end = i.resolved_at or now
    return IncidentView(
        id=i.id,
        title=i.title,
        status=i.status,
        opened_at=i.opened_at.strftime("%Y-%m-%d %H:%M UTC"),
        resolved_at=i.resolved_at.strftime("%Y-%m-%d %H:%M UTC") if i.resolved_at else None,
        duration=humanize_duration(end - i.opened_at),
    )


def _pct(x: float | None, digits: int = 3) -> float | None:
    return None if x is None else round(x * 100.0, digits)


def build_status(session: Session, title: str, now: datetime | None = None) -> StatusView:
    now = now or utcnow()
    monitors = session.scalars(
        select(Monitor).where(Monitor.public.is_(True)).order_by(Monitor.name)
    ).all()
    public_ids = {m.id for m in monitors}

    # Only monitor incidents are public; agent incidents may reveal internal hostnames.
    incident_rows = session.scalars(
        select(Incident)
        .where(Incident.source == IncidentSource.MONITOR.value)
        .where(
            (Incident.status == IncidentStatus.OPEN.value)
            | (Incident.resolved_at >= now - timedelta(days=7))
        )
        .order_by(Incident.opened_at.desc())
    ).all()
    incidents = [i for i in incident_rows if i.monitor_id in public_ids]
    open_by_monitor = {i.monitor_id for i in incidents if i.is_open}

    services: list[ServiceView] = []
    for m in monitors:
        buckets = daily_buckets(session, m.id, days=90, now=now)
        total = sum(b.total for b in buckets)
        good = sum(b.good for b in buckets)
        w30 = window_slo(session, m, 30, now=now)
        if not m.enabled:
            state = "paused"
        elif m.id in open_by_monitor:
            state = "outage"
        elif m.last_ok is None:
            state = "unknown"
        else:
            state = "operational"
        services.append(
            ServiceView(
                id=m.id,
                name=m.name,
                type=m.type,
                state=state,
                uptime_90d_pct=_pct(good / total) if total else None,
                availability_30d_pct=_pct(w30.availability),
                slo_target_pct=m.slo_target,
                error_budget_remaining_pct=_pct(w30.error_budget_remaining, 1),
                bars=[
                    Bar(b.day.isoformat(), _pct(b.uptime, 2), bar_level(b.uptime)) for b in buckets
                ],
            )
        )

    active = [s for s in services if s.state != "paused"]
    down = sum(1 for s in active if s.state == "outage")
    if not active:
        overall, label = "unknown", "No services are being monitored yet"
    elif down == 0:
        overall, label = "operational", "All systems operational"
    elif down == len(active):
        overall, label = "major", "Major outage"
    else:
        overall, label = "partial", "Partial outage"

    return StatusView(
        title=title,
        overall=overall,
        overall_label=label,
        generated_at=now.strftime("%Y-%m-%d %H:%M UTC"),
        services=services,
        open_incidents=[_incident_view(i, now) for i in incidents if i.is_open],
        recent_incidents=[_incident_view(i, now) for i in incidents if not i.is_open],
    )


@router.get("/", response_class=HTMLResponse, include_in_schema=False)
def status_page(request: Request, session: SessionDep, settings: SettingsDep) -> HTMLResponse:
    view = build_status(session, settings.site_title)
    response = TEMPLATES.TemplateResponse(request, "status.html", {"view": view})
    response.headers["Cache-Control"] = "public, max-age=30"
    return response


@router.get("/api/v1/status", tags=["status"])
def status_json(session: SessionDep, settings: SettingsDep) -> dict[str, Any]:
    """The status page data as JSON (public monitors only)."""
    return asdict(build_status(session, settings.site_title))

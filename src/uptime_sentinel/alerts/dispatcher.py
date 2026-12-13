"""Deliver incident events to every enabled channel exactly once.

Dedupe works at two levels:

1. The incident layer only emits an ``opened`` event when a new incident row is
   created, and a ``resolved`` event when an open one is closed.
2. Here, an :class:`AlertDelivery` row (unique on incident, channel, event)
   records each successful send. Retries of the same job — e.g. after a worker
   crash — skip channels that already succeeded and only retry failed ones.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable
from dataclasses import dataclass

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from uptime_sentinel.alerts.channels import (
    AlertMessage,
    Sender,
    SMTPFactory,
    build_sender,
)
from uptime_sentinel.config import Settings
from uptime_sentinel.db import utcnow
from uptime_sentinel.incidents import IncidentEvent
from uptime_sentinel.models import AlertChannel, AlertDelivery, Incident

log = logging.getLogger(__name__)

SenderFactory = Callable[[AlertChannel], Sender]

MAX_ATTEMPTS = 5


@dataclass(frozen=True, slots=True)
class DispatchReport:
    sent: int = 0
    skipped: int = 0
    failed: int = 0


def build_message(incident: Incident, event: str, settings: Settings) -> AlertMessage:
    return AlertMessage(
        event=event,
        incident_id=incident.id,
        title=incident.title,
        detail=incident.last_error or "",
        dedupe_key=incident.dedupe_key,
        opened_at=incident.opened_at.isoformat(),
        resolved_at=incident.resolved_at.isoformat() if incident.resolved_at else None,
        url=f"{settings.public_base_url.rstrip('/')}/",
    )


def default_sender_factory(
    settings: Settings, http_client: httpx.Client, smtp_factory: SMTPFactory | None = None
) -> SenderFactory:
    def factory(channel: AlertChannel) -> Sender:
        return build_sender(
            channel.type,
            channel.config or {},
            settings,
            http_client=http_client,
            smtp_factory=smtp_factory,
        )

    return factory


def dispatch_event(
    session: Session,
    event: IncidentEvent,
    settings: Settings,
    sender_factory: SenderFactory,
) -> DispatchReport:
    """Send ``event`` to all enabled channels, recording each delivery. Commits per channel."""
    incident = session.get(Incident, event.incident_id)
    if incident is None:
        log.warning("incident %s vanished before dispatch", event.incident_id)
        return DispatchReport()
    channels = session.scalars(
        select(AlertChannel).where(AlertChannel.enabled.is_(True)).order_by(AlertChannel.id)
    ).all()
    message = build_message(incident, event.event.value, settings)
    sent = skipped = failed = 0
    for channel in channels:
        delivery = session.scalars(
            select(AlertDelivery).where(
                AlertDelivery.incident_id == incident.id,
                AlertDelivery.channel_id == channel.id,
                AlertDelivery.event == event.event.value,
            )
        ).first()
        if delivery is not None and (delivery.success or delivery.attempts >= MAX_ATTEMPTS):
            skipped += 1
            continue
        if delivery is None:
            delivery = AlertDelivery(
                incident_id=incident.id,
                channel_id=channel.id,
                event=event.event.value,
                attempts=0,
                success=False,
                error="",
            )
            session.add(delivery)
        delivery.attempts += 1
        try:
            sender_factory(channel).send(message)
        except Exception as exc:  # one broken channel must not block the others
            delivery.error = f"{type(exc).__name__}: {exc}"[:1000]
            failed += 1
            log.warning("alert via %s (%s) failed: %s", channel.name, channel.type, exc)
        else:
            delivery.success = True
            delivery.error = ""
            delivery.sent_at = utcnow()
            sent += 1
        session.commit()
    return DispatchReport(sent=sent, skipped=skipped, failed=failed)


def dispatch_events(
    session: Session,
    events: Iterable[IncidentEvent],
    settings: Settings,
    sender_factory: SenderFactory,
) -> DispatchReport:
    total = DispatchReport()
    for ev in events:
        r = dispatch_event(session, ev, settings, sender_factory)
        total = DispatchReport(
            total.sent + r.sent, total.skipped + r.skipped, total.failed + r.failed
        )
    return total

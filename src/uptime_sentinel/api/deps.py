"""FastAPI dependencies: auth and the incident-event sink."""

from __future__ import annotations

import logging
import secrets
from collections.abc import Callable
from typing import Annotated

from fastapi import BackgroundTasks, Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select
from sqlalchemy.orm import Session

from uptime_sentinel.agents import hash_token
from uptime_sentinel.config import Settings, get_settings
from uptime_sentinel.db import get_session
from uptime_sentinel.incidents import IncidentEvent
from uptime_sentinel.models import Agent

log = logging.getLogger(__name__)

bearer = HTTPBearer(auto_error=False, description="`Authorization: Bearer <token>`")

SessionDep = Annotated[Session, Depends(get_session)]
SettingsDep = Annotated[Settings, Depends(get_settings)]
Credentials = Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)]

_UNAUTHORIZED = HTTPException(
    status_code=status.HTTP_401_UNAUTHORIZED,
    detail="missing or invalid bearer token",
    headers={"WWW-Authenticate": "Bearer"},
)


def require_admin(creds: Credentials, settings: SettingsDep) -> None:
    if creds is None or not secrets.compare_digest(
        creds.credentials.encode(), settings.api_token.encode()
    ):
        raise _UNAUTHORIZED


def require_read(creds: Credentials, settings: SettingsDep) -> None:
    if not settings.public_read:
        require_admin(creds, settings)


def require_agent(creds: Credentials, session: SessionDep) -> Agent:
    if creds is None:
        raise _UNAUTHORIZED
    agent = session.scalars(
        select(Agent).where(Agent.token_hash == hash_token(creds.credentials))
    ).first()
    if agent is None:
        raise _UNAUTHORIZED
    return agent


AgentDep = Annotated[Agent, Depends(require_agent)]

EventSink = Callable[[list[IncidentEvent]], None]


def get_event_sink(settings: SettingsDep, background: BackgroundTasks) -> EventSink:
    """Where incident events raised inside a request go.

    In ``rq`` mode they are enqueued so the worker sends alerts; in ``inline``
    mode they are dispatched after the response by a background task.
    """

    def sink(events: list[IncidentEvent]) -> None:
        if not events:
            return
        from uptime_sentinel.worker import jobs

        payload = [(e.incident_id, e.event.value) for e in events]
        if settings.queue_mode == "rq":
            try:
                from redis import Redis
                from rq import Queue

                queue = Queue(settings.queue_name, connection=Redis.from_url(settings.redis_url))
                queue.enqueue("uptime_sentinel.worker.jobs.run_dispatch", payload)
                return
            except Exception:
                log.exception("could not enqueue alert dispatch; sending in-process instead")
        background.add_task(jobs.run_dispatch, payload)

    return sink


EventSinkDep = Annotated[EventSink, Depends(get_event_sink)]
AdminDep = Depends(require_admin)
ReadDep = Depends(require_read)

from __future__ import annotations

import os
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from uptime_sentinel import models
from uptime_sentinel.api.app import create_app
from uptime_sentinel.api.deps import get_event_sink
from uptime_sentinel.config import Settings, get_settings
from uptime_sentinel.db import Base, get_session, make_engine
from uptime_sentinel.incidents import IncidentEvent

API_TOKEN = "test-admin-token"
NOW = datetime(2026, 6, 15, 12, 0, tzinfo=UTC)


@pytest.fixture
def settings() -> Settings:
    return Settings(
        _env_file=None,  # type: ignore[call-arg]
        DATABASE_URL=os.environ.get("TEST_DATABASE_URL", "sqlite://"),
        api_token=API_TOKEN,
        queue_mode="inline",
        failures_to_open=3,
        successes_to_resolve=2,
        public_base_url="https://status.test",
    )


@pytest.fixture
def engine(settings: Settings) -> Iterator[Engine]:
    eng = make_engine(settings.database_url)
    Base.metadata.drop_all(eng)
    Base.metadata.create_all(eng)
    yield eng
    Base.metadata.drop_all(eng)
    eng.dispose()


@pytest.fixture
def session_factory(engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(bind=engine, expire_on_commit=False)


@pytest.fixture
def session(session_factory: sessionmaker[Session]) -> Iterator[Session]:
    with session_factory() as s:
        yield s


class CapturedEvents(list[IncidentEvent]):
    pass


@pytest.fixture
def captured_events() -> CapturedEvents:
    return CapturedEvents()


@pytest.fixture
def client(
    settings: Settings,
    session_factory: sessionmaker[Session],
    captured_events: CapturedEvents,
) -> Iterator[TestClient]:
    app = create_app()

    def _session() -> Iterator[Session]:
        with session_factory() as s:
            yield s

    app.dependency_overrides[get_session] = _session
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_event_sink] = lambda: captured_events.extend
    with TestClient(app) as c:
        yield c


@pytest.fixture
def auth() -> dict[str, str]:
    return {"Authorization": f"Bearer {API_TOKEN}"}


def make_monitor(session: Session, **overrides: Any) -> models.Monitor:
    fields: dict[str, Any] = {
        "name": "Example",
        "type": "http",
        "target": "https://example.com/",
        "interval_seconds": 60,
        "timeout_seconds": 5.0,
        "slo_target": 99.9,
        "enabled": True,
        "public": True,
    }
    fields.update(overrides)
    monitor = models.Monitor(**fields)
    session.add(monitor)
    session.commit()
    return monitor

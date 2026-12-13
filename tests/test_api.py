from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker

from tests.conftest import CapturedEvents
from uptime_sentinel.config import Settings, get_settings
from uptime_sentinel.db import utcnow
from uptime_sentinel.models import AlertEvent, CheckResult, Monitor

HTTP_MONITOR = {
    "name": "Website",
    "type": "http",
    "target": "https://example.com/",
    "expected_status": 200,
    "keyword": "Example Domain",
}


def create(client: TestClient, auth: dict[str, str], body: dict[str, Any]) -> dict[str, Any]:
    r = client.post("/api/v1/monitors", json=body, headers=auth)
    assert r.status_code == 201, r.text
    data: dict[str, Any] = r.json()
    return data


# ------------------------------------------------------------------------------ meta


def test_healthz(client: TestClient) -> None:
    r = client.get("/healthz")
    assert r.status_code == 200 and r.json()["status"] == "ok"


def test_openapi_documents_endpoints(client: TestClient) -> None:
    paths = client.get("/openapi.json").json()["paths"]
    assert "/api/v1/monitors" in paths and "/api/v1/ingest/metrics" in paths
    assert client.get("/docs").status_code == 200


# ------------------------------------------------------------------------------ auth


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("post", "/api/v1/monitors"),
        ("patch", "/api/v1/monitors/1"),
        ("delete", "/api/v1/monitors/1"),
        ("post", "/api/v1/agents"),
        ("get", "/api/v1/channels"),
        ("post", "/api/v1/channels"),
    ],
)
def test_write_endpoints_require_token(client: TestClient, method: str, path: str) -> None:
    r = client.request(method, path, json={})
    assert r.status_code == 401
    r = client.request(method, path, json={}, headers={"Authorization": "Bearer wrong"})
    assert r.status_code == 401


def test_reads_are_public_by_default(client: TestClient) -> None:
    assert client.get("/api/v1/monitors").status_code == 200
    assert client.get("/api/v1/incidents").status_code == 200


def test_reads_can_require_token(
    client: TestClient, settings: Settings, auth: dict[str, str]
) -> None:
    private = settings.model_copy(update={"public_read": False})
    client.app.dependency_overrides[get_settings] = lambda: private  # type: ignore[attr-defined]
    assert client.get("/api/v1/monitors").status_code == 401
    assert client.get("/api/v1/monitors", headers=auth).status_code == 200


# ------------------------------------------------------------------------------ monitors


def test_monitor_crud(client: TestClient, auth: dict[str, str]) -> None:
    m = create(client, auth, HTTP_MONITOR)
    assert m["slo_target"] == 99.9 and m["interval_seconds"] == 60 and m["last_ok"] is None

    assert [x["name"] for x in client.get("/api/v1/monitors").json()] == ["Website"]
    assert client.get(f"/api/v1/monitors/{m['id']}").json()["keyword"] == "Example Domain"

    r = client.patch(
        f"/api/v1/monitors/{m['id']}",
        json={"interval_seconds": 300, "slo_target": 99.5},
        headers=auth,
    )
    assert r.status_code == 200
    assert r.json()["interval_seconds"] == 300 and r.json()["slo_target"] == 99.5

    assert client.delete(f"/api/v1/monitors/{m['id']}", headers=auth).status_code == 204
    assert client.get(f"/api/v1/monitors/{m['id']}").status_code == 404


def test_create_all_monitor_types(client: TestClient, auth: dict[str, str]) -> None:
    create(client, auth, {"name": "tcp", "type": "tcp", "target": "db.example.test:5432"})
    dns = create(client, auth, {"name": "dns", "type": "dns", "target": "example.com"})
    assert dns["dns_record_type"] == "A"
    create(
        client, auth, {"name": "ssl", "type": "ssl", "target": "example.com", "ssl_warn_days": 21}
    )
    assert len(client.get("/api/v1/monitors").json()) == 3


@pytest.mark.parametrize(
    "body",
    [
        {"name": "x", "type": "http", "target": "example.com"},
        {"name": "x", "type": "tcp", "target": "example.com"},
        {"name": "x", "type": "dns", "target": "example.com", "dns_record_type": "SRV"},
        {"name": "x", "type": "icmp", "target": "example.com"},
        {"name": "x", "type": "http", "target": "https://e.test", "interval_seconds": 1},
        {"name": "x", "type": "http", "target": "https://e.test", "slo_target": 100},
    ],
)
def test_monitor_validation(client: TestClient, auth: dict[str, str], body: dict[str, Any]) -> None:
    assert client.post("/api/v1/monitors", json=body, headers=auth).status_code == 422


def test_patch_validates_target(client: TestClient, auth: dict[str, str]) -> None:
    m = create(client, auth, HTTP_MONITOR)
    r = client.patch(f"/api/v1/monitors/{m['id']}", json={"target": "ftp://x"}, headers=auth)
    assert r.status_code == 422


def test_duplicate_name_conflict(client: TestClient, auth: dict[str, str]) -> None:
    create(client, auth, HTTP_MONITOR)
    r = client.post("/api/v1/monitors", json=HTTP_MONITOR, headers=auth)
    assert r.status_code == 409


def test_results_and_slo_endpoints(
    client: TestClient, auth: dict[str, str], session_factory: sessionmaker[Session]
) -> None:
    m = create(client, auth, HTTP_MONITOR)
    now = utcnow()
    with session_factory() as s:
        s.add_all(
            [
                CheckResult(
                    monitor_id=m["id"],
                    checked_at=now - timedelta(hours=i),
                    ok=i % 10 != 0,
                    latency_ms=50.0,
                )
                for i in range(100)
            ]
        )
        s.commit()

    results = client.get(f"/api/v1/monitors/{m['id']}/results?limit=5").json()
    assert len(results) == 5 and results[0]["ok"] is False  # i=0 is the newest and failed

    slo = client.get(f"/api/v1/monitors/{m['id']}/slo").json()
    w7 = next(w for w in slo["windows"] if w["window_days"] == 7)
    assert w7["total_checks"] == 100 and w7["good_checks"] == 90
    assert w7["availability_pct"] == pytest.approx(90.0)
    assert w7["burn_rate"] == pytest.approx(100.0)
    assert w7["error_budget_remaining_pct"] == pytest.approx(-9900.0)
    assert w7["allowed_downtime_minutes"] == pytest.approx(10.08)

    summary = client.get("/api/v1/slo").json()
    assert len(summary) == 1 and summary[0]["target_pct"] == 99.9
    assert client.get("/api/v1/monitors/999/slo").status_code == 404


# ------------------------------------------------------------------------------ incidents


def test_incident_listing_and_filters(
    client: TestClient, auth: dict[str, str], session_factory: sessionmaker[Session]
) -> None:
    from uptime_sentinel.incidents import open_incident, resolve_incident
    from uptime_sentinel.models import IncidentSource

    m = create(client, auth, HTTP_MONITOR)
    with session_factory() as s:
        open_incident(
            s,
            dedupe_key="monitor:x",
            title="old",
            error="e",
            source=IncidentSource.MONITOR,
            monitor_id=m["id"],
        )
        resolve_incident(s, "monitor:x")
        inc, _ = open_incident(
            s,
            dedupe_key=f"monitor:{m['id']}",
            title="Website is down",
            error="status 503",
            source=IncidentSource.MONITOR,
            monitor_id=m["id"],
        )
        s.commit()
        inc_id = inc.id

    assert len(client.get("/api/v1/incidents").json()) == 2
    open_only = client.get("/api/v1/incidents?status=open").json()
    assert [i["title"] for i in open_only] == ["Website is down"]
    assert len(client.get(f"/api/v1/incidents?monitor_id={m['id']}").json()) == 2
    assert client.get(f"/api/v1/incidents/{inc_id}").json()["last_error"] == "status 503"
    assert client.get("/api/v1/incidents/999").status_code == 404
    assert client.get("/api/v1/incidents?status=bogus").status_code == 422


# ------------------------------------------------------------------------------ agents


def register_agent(client: TestClient, auth: dict[str, str], name: str = "web-1") -> str:
    r = client.post("/api/v1/agents", json={"name": name}, headers=auth)
    assert r.status_code == 201
    token: str = r.json()["token"]
    assert token.startswith("sa_")
    return token


def test_agent_ingest_happy_path(
    client: TestClient, auth: dict[str, str], captured_events: CapturedEvents
) -> None:
    token = register_agent(client, auth)
    payload = {
        "hostname": "web-1.internal.test",
        "load1": 0.4,
        "load5": 0.3,
        "load15": 0.2,
        "cpu_count": 2,
        "mem_used_pct": 41.5,
        "swap_used_pct": 0.0,
        "disk_used_pct": 55.0,
        "inodes_used_pct": 3.1,
        "agent_version": "0.1.0",
    }
    r = client.post(
        "/api/v1/ingest/metrics", json=payload, headers={"Authorization": f"Bearer {token}"}
    )
    assert r.status_code == 202, r.text
    assert r.json()["incidents_opened"] == 0
    assert captured_events == []

    agents = client.get("/api/v1/agents").json()
    assert agents[0]["hostname"] == "web-1.internal.test" and agents[0]["last_seen_at"]
    metrics = client.get(f"/api/v1/agents/{agents[0]['id']}/metrics").json()
    assert metrics[0]["mem_used_pct"] == 41.5


def test_agent_ingest_rejects_bad_tokens(client: TestClient, auth: dict[str, str]) -> None:
    register_agent(client, auth)
    assert client.post("/api/v1/ingest/metrics", json={}).status_code == 401
    r = client.post("/api/v1/ingest/metrics", json={}, headers={"Authorization": "Bearer sa_nope"})
    assert r.status_code == 401
    # The admin token is not an agent token.
    assert client.post("/api/v1/ingest/metrics", json={}, headers=auth).status_code == 401


def test_agent_ingest_validates_ranges(client: TestClient, auth: dict[str, str]) -> None:
    token = register_agent(client, auth)
    r = client.post(
        "/api/v1/ingest/metrics",
        json={"disk_used_pct": 140},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert r.status_code == 422


def test_disk_threshold_opens_then_resolves_incident(
    client: TestClient, auth: dict[str, str], captured_events: CapturedEvents
) -> None:
    token = register_agent(client, auth, "db-1")
    h = {"Authorization": f"Bearer {token}"}

    r = client.post("/api/v1/ingest/metrics", json={"disk_used_pct": 93.2}, headers=h)
    assert r.json()["incidents_opened"] == 1
    # Still high: deduplicated, no new incident/event.
    r = client.post("/api/v1/ingest/metrics", json={"disk_used_pct": 94.0}, headers=h)
    assert r.json()["incidents_opened"] == 0
    # Inside the hysteresis band (85-90): stays open.
    r = client.post("/api/v1/ingest/metrics", json={"disk_used_pct": 88.0}, headers=h)
    assert r.json()["incidents_resolved"] == 0
    r = client.post("/api/v1/ingest/metrics", json={"disk_used_pct": 70.0}, headers=h)
    assert r.json()["incidents_resolved"] == 1

    assert [e.event for e in captured_events] == [AlertEvent.OPENED, AlertEvent.RESOLVED]
    incidents = client.get("/api/v1/incidents").json()
    assert len(incidents) == 1 and incidents[0]["title"] == "db-1: disk usage high"
    assert incidents[0]["source"] == "agent" and incidents[0]["status"] == "resolved"


def test_duplicate_agent_and_delete(client: TestClient, auth: dict[str, str]) -> None:
    register_agent(client, auth)
    assert client.post("/api/v1/agents", json={"name": "web-1"}, headers=auth).status_code == 409
    assert (
        client.post("/api/v1/agents", json={"name": "bad name!"}, headers=auth).status_code == 422
    )
    agent_id = client.get("/api/v1/agents").json()[0]["id"]
    assert client.delete(f"/api/v1/agents/{agent_id}", headers=auth).status_code == 204
    assert client.delete(f"/api/v1/agents/{agent_id}", headers=auth).status_code == 404
    assert client.get(f"/api/v1/agents/{agent_id}/metrics").status_code == 404


# ------------------------------------------------------------------------------ channels


def test_channel_crud_redacts_secrets(client: TestClient, auth: dict[str, str]) -> None:
    body = {
        "name": "ops-telegram",
        "type": "telegram",
        "config": {"bot_token": "123456:SECRETVALUE", "chat_id": "-1001"},
    }
    r = client.post("/api/v1/channels", json=body, headers=auth)
    assert r.status_code == 201
    cfg = r.json()["config"]
    assert cfg["bot_token"] == "****ALUE" and cfg["chat_id"] == "-1001"
    listed = client.get("/api/v1/channels", headers=auth).json()
    assert "SECRET" not in str(listed)
    assert client.delete(f"/api/v1/channels/{r.json()['id']}", headers=auth).status_code == 204
    assert client.delete(f"/api/v1/channels/{r.json()['id']}", headers=auth).status_code == 404


def test_channel_config_validation(client: TestClient, auth: dict[str, str]) -> None:
    r = client.post(
        "/api/v1/channels", json={"name": "s", "type": "slack", "config": {}}, headers=auth
    )
    assert r.status_code == 422 and "webhook_url" in r.text


# ------------------------------------------------------------------------------ status page


def test_status_page_renders(
    client: TestClient, auth: dict[str, str], session_factory: sessionmaker[Session]
) -> None:
    m = create(client, auth, HTTP_MONITOR)
    create(client, auth, {**HTTP_MONITOR, "name": "Hidden internal", "public": False})
    with session_factory() as s:
        s.add(CheckResult(monitor_id=m["id"], checked_at=utcnow(), ok=True))
        monitor = s.get(Monitor, m["id"])
        assert monitor is not None
        monitor.last_ok = True
        s.commit()

    r = client.get("/")
    assert r.status_code == 200 and "text/html" in r.headers["content-type"]
    html = r.text
    assert "Website" in html and "Hidden internal" not in html
    assert "All systems operational" in html
    assert html.count('class="bar ') == 90
    assert "<script" not in html


def test_status_json_reports_outage(
    client: TestClient, auth: dict[str, str], session_factory: sessionmaker[Session]
) -> None:
    from uptime_sentinel.incidents import open_incident
    from uptime_sentinel.models import IncidentSource

    a = create(client, auth, HTTP_MONITOR)
    create(client, auth, {**HTTP_MONITOR, "name": "Docs"})
    with session_factory() as s:
        open_incident(
            s,
            dedupe_key=f"monitor:{a['id']}",
            title="Website is down",
            error="503",
            source=IncidentSource.MONITOR,
            monitor_id=a["id"],
        )
        s.commit()
    data = client.get("/api/v1/status").json()
    assert data["overall"] == "partial"
    assert [i["title"] for i in data["open_incidents"]] == ["Website is down"]
    states = {svc["name"]: svc["state"] for svc in data["services"]}
    assert states == {"Website": "outage", "Docs": "unknown"}
    assert "Website is down" in client.get("/").text


def test_status_page_shows_exhausted_budget_instead_of_negative_percent(
    client: TestClient, auth: dict[str, str], session_factory: sessionmaker[Session]
) -> None:
    m = create(client, auth, HTTP_MONITOR)
    with session_factory() as s:
        s.add(CheckResult(monitor_id=m["id"], checked_at=utcnow(), ok=False))
        s.commit()

    # The API keeps the raw (negative) figure for tooling...
    services = client.get("/api/v1/status").json()["services"]
    assert services[0]["error_budget_remaining_pct"] < 0
    # ...the public page says it in words.
    html = client.get("/").text
    assert "error budget exhausted" in html
    assert "budget left -" not in html


def test_status_page_empty(client: TestClient) -> None:
    assert "No services are being monitored yet" in client.get("/").text

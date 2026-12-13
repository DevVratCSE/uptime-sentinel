from __future__ import annotations

import hashlib
import hmac
import json
import smtplib
from dataclasses import replace
from datetime import timedelta
from email.message import EmailMessage
from typing import Any, ClassVar

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from tests.conftest import NOW, make_monitor
from uptime_sentinel.alerts.channels import (
    AlertMessage,
    ChannelConfigError,
    DeliveryError,
    EmailSender,
    SlackSender,
    TelegramSender,
    WebhookSender,
    build_sender,
    redact_config,
)
from uptime_sentinel.alerts.dispatcher import (
    MAX_ATTEMPTS,
    DispatchReport,
    dispatch_event,
)
from uptime_sentinel.checks.base import CheckOutcome, MonitorSpec
from uptime_sentinel.config import Settings
from uptime_sentinel.incidents import IncidentEvent, open_incident
from uptime_sentinel.models import (
    AlertChannel,
    AlertDelivery,
    AlertEvent,
    IncidentSource,
)
from uptime_sentinel.worker.jobs import execute_monitor_check, retry_failed_alerts

MSG = AlertMessage(
    event="opened",
    incident_id=7,
    title="API is down",
    detail="status 503",
    dedupe_key="monitor:1",
    opened_at="2026-06-15T12:00:00+00:00",
    url="https://status.test/",
)


class Recorder:
    def __init__(self, status: int = 200, body: Any = None) -> None:
        self.requests: list[httpx.Request] = []
        self.status = status
        self.body = body if body is not None else {"ok": True}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return httpx.Response(self.status, json=self.body)

    def client(self) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(self))


# ------------------------------------------------------------------------------ message


def test_message_subject_and_text() -> None:
    assert MSG.subject == "[DOWN] API is down"
    resolved = replace(MSG, event="resolved", resolved_at="b")
    assert resolved.subject.startswith("[RESOLVED]")
    assert "Resolved: b" in resolved.as_text()
    assert "https://status.test/" in MSG.as_text()


# ------------------------------------------------------------------------------ adapters


def test_telegram_sender() -> None:
    rec = Recorder()
    TelegramSender({"bot_token": "123:abc", "chat_id": "-100"}, rec.client()).send(MSG)
    req = rec.requests[0]
    assert str(req.url) == "https://api.telegram.org/bot123:abc/sendMessage"
    body = json.loads(req.content)
    assert body["chat_id"] == "-100" and "[DOWN] API is down" in body["text"]


def test_telegram_api_error() -> None:
    rec = Recorder(body={"ok": False, "description": "chat not found"})
    with pytest.raises(DeliveryError, match="chat not found"):
        TelegramSender({"bot_token": "t", "chat_id": "c"}, rec.client()).send(MSG)


def test_slack_sender_and_http_error() -> None:
    rec = Recorder()
    SlackSender({"webhook_url": "https://hooks.slack.test/T/B/X"}, rec.client()).send(MSG)
    payload = json.loads(rec.requests[0].content)
    assert "API is down" in payload["text"] and payload["blocks"]
    with pytest.raises(DeliveryError, match="HTTP 500"):
        SlackSender(
            {"webhook_url": "https://hooks.slack.test/x"}, Recorder(status=500).client()
        ).send(MSG)


def test_webhook_sender_signs_body() -> None:
    rec = Recorder()
    WebhookSender({"url": "https://hooks.test/in", "secret": "s3cret"}, rec.client()).send(MSG)
    req = rec.requests[0]
    expected = "sha256=" + hmac.new(b"s3cret", req.content, hashlib.sha256).hexdigest()
    assert req.headers["X-Sentinel-Signature"] == expected
    assert json.loads(req.content)["event"] == "opened"


def test_webhook_sender_without_secret_has_no_signature() -> None:
    rec = Recorder()
    WebhookSender({"url": "https://hooks.test/in"}, rec.client()).send(MSG)
    assert "X-Sentinel-Signature" not in rec.requests[0].headers


class FakeSMTP:
    instances: ClassVar[list[FakeSMTP]] = []

    def __init__(self, host: str, port: int, fail: bool = False) -> None:
        self.host, self.port, self.fail = host, port, fail
        self.sent: list[EmailMessage] = []
        self.tls = False
        self.login_user: str | None = None
        FakeSMTP.instances.append(self)

    def __enter__(self) -> FakeSMTP:
        return self

    def __exit__(self, *a: object) -> None:
        return None

    def starttls(self) -> None:
        self.tls = True

    def login(self, user: str, password: str) -> None:
        self.login_user = user

    def send_message(self, msg: EmailMessage) -> None:
        if self.fail:
            raise smtplib.SMTPRecipientsRefused({})
        self.sent.append(msg)


def test_email_sender(settings: Settings) -> None:
    FakeSMTP.instances.clear()
    s = settings.model_copy(update={"smtp_username": "bot", "smtp_password": "pw"})
    sender = EmailSender(
        {"to": ["ops@example.test"], "from": "alerts@example.test"},
        s,
        smtp_factory=lambda h, p: FakeSMTP(h, p),
    )  # type: ignore[arg-type,return-value]
    sender.send(MSG)
    smtp = FakeSMTP.instances[0]
    assert smtp.tls and smtp.login_user == "bot"
    msg = smtp.sent[0]
    assert msg["Subject"] == "[DOWN] API is down"
    assert msg["To"] == "ops@example.test" and msg["From"] == "alerts@example.test"


def test_email_sender_wraps_smtp_errors(settings: Settings) -> None:
    sender = EmailSender(
        {"to": "ops@example.test"}, settings, smtp_factory=lambda h, p: FakeSMTP(h, p, fail=True)
    )  # type: ignore[arg-type,return-value]
    with pytest.raises(DeliveryError, match="SMTP"):
        sender.send(MSG)


def test_build_sender_validates(settings: Settings) -> None:
    client = httpx.Client()
    with pytest.raises(ChannelConfigError, match="chat_id"):
        build_sender("telegram", {"bot_token": "x"}, settings, http_client=client)
    with pytest.raises(ChannelConfigError, match="unknown"):
        build_sender("pager", {}, settings, http_client=client)
    assert isinstance(
        build_sender("slack", {"webhook_url": "u"}, settings, http_client=client), SlackSender
    )
    assert isinstance(
        build_sender("email", {"to": "a@b.test"}, settings, http_client=client), EmailSender
    )


def test_redact_config() -> None:
    out = redact_config({"bot_token": "123456:ABCDEFGH", "chat_id": "-100", "secret": "short"})
    assert out == {"bot_token": "****EFGH", "chat_id": "-100", "secret": "****"}


# ------------------------------------------------------------------------------ dispatcher


class FakeSender:
    def __init__(self, fail_times: int = 0) -> None:
        self.messages: list[AlertMessage] = []
        self.fail_times = fail_times

    def send(self, message: AlertMessage) -> None:
        if self.fail_times > 0:
            self.fail_times -= 1
            raise DeliveryError("boom")
        self.messages.append(message)


def add_channel(session: Session, name: str, enabled: bool = True) -> AlertChannel:
    ch = AlertChannel(
        name=name, type="webhook", config={"url": "https://hooks.test"}, enabled=enabled
    )
    session.add(ch)
    session.commit()
    return ch


def factory_for(senders: dict[str, FakeSender]):  # type: ignore[no-untyped-def]
    return lambda channel: senders[channel.name]


def test_dispatch_sends_once_per_channel_and_dedupes(session: Session, settings: Settings) -> None:
    add_channel(session, "a")
    add_channel(session, "b")
    add_channel(session, "off", enabled=False)
    inc, _ = open_incident(
        session, dedupe_key="k", title="X down", error="e", source=IncidentSource.MONITOR
    )
    session.commit()
    senders = {"a": FakeSender(), "b": FakeSender(), "off": FakeSender()}
    ev = IncidentEvent(inc.id, AlertEvent.OPENED)

    first = dispatch_event(session, ev, settings, factory_for(senders))
    second = dispatch_event(session, ev, settings, factory_for(senders))

    assert first == DispatchReport(sent=2, skipped=0, failed=0)
    assert second == DispatchReport(sent=0, skipped=2, failed=0)
    assert len(senders["a"].messages) == 1 and len(senders["b"].messages) == 1
    assert senders["off"].messages == []
    assert senders["a"].messages[0].url == "https://status.test/"


def test_failed_channel_does_not_block_others_and_is_retried(
    session: Session, settings: Settings
) -> None:
    add_channel(session, "flaky")
    add_channel(session, "good")
    inc, _ = open_incident(
        session, dedupe_key="k", title="X down", error="e", source=IncidentSource.MONITOR
    )
    session.commit()
    senders = {"flaky": FakeSender(fail_times=1), "good": FakeSender()}
    ev = IncidentEvent(inc.id, AlertEvent.OPENED)

    r1 = dispatch_event(session, ev, settings, factory_for(senders))
    assert r1 == DispatchReport(sent=1, skipped=0, failed=1)
    delivery = session.scalars(select(AlertDelivery).where(AlertDelivery.success.is_(False))).one()
    assert delivery.attempts == 1 and "boom" in delivery.error

    r2 = retry_failed_alerts(session, settings, factory_for(senders))
    assert r2 == DispatchReport(sent=1, skipped=1, failed=0)
    assert len(senders["flaky"].messages) == 1 and len(senders["good"].messages) == 1


def test_gives_up_after_max_attempts(session: Session, settings: Settings) -> None:
    add_channel(session, "dead")
    inc, _ = open_incident(
        session, dedupe_key="k", title="X", error="e", source=IncidentSource.MONITOR
    )
    session.commit()
    senders = {"dead": FakeSender(fail_times=100)}
    ev = IncidentEvent(inc.id, AlertEvent.OPENED)
    for _ in range(MAX_ATTEMPTS + 3):
        dispatch_event(session, ev, settings, factory_for(senders))
    delivery = session.scalars(select(AlertDelivery)).one()
    assert delivery.attempts == MAX_ATTEMPTS and not delivery.success


def test_missing_incident_is_ignored(session: Session, settings: Settings) -> None:
    r = dispatch_event(session, IncidentEvent(999, AlertEvent.OPENED), settings, factory_for({}))
    assert r == DispatchReport()


# ------------------------------------------------------------------------------ end to end


def test_monitor_outage_sends_exactly_one_open_and_one_resolve(
    session: Session, settings: Settings
) -> None:
    """Checks -> incident state machine -> dispatcher, with a scripted checker."""
    m = make_monitor(session, name="Checkout API")
    add_channel(session, "ops")
    sender = FakeSender()
    script = iter("SFFFFFFSFSS")

    def checker(spec: MonitorSpec) -> CheckOutcome:
        return CheckOutcome(next(script) == "S", "scripted")

    for _ in range(11):
        execute_monitor_check(
            session, m.id, settings, checker=checker, sender_factory=lambda ch: sender
        )
    assert [msg.event for msg in sender.messages] == ["opened", "resolved"]
    assert sender.messages[0].title == "Checkout API is down"
    assert sender.messages[1].resolved_at is not None


def test_disabled_or_missing_monitor_is_skipped(session: Session, settings: Settings) -> None:
    m = make_monitor(session, enabled=False)
    outcome, report = execute_monitor_check(
        session, m.id, settings, checker=lambda s: CheckOutcome(True, "x")
    )
    assert outcome is None and report == DispatchReport()
    outcome, _ = execute_monitor_check(session, 12345, settings)
    assert outcome is None


def test_open_event_timestamp_uses_incident_time(session: Session, settings: Settings) -> None:
    inc, _ = open_incident(
        session,
        dedupe_key="k",
        title="X",
        error="e",
        source=IncidentSource.MONITOR,
        now=NOW - timedelta(minutes=3),
    )
    session.commit()
    add_channel(session, "a")
    sender = FakeSender()
    dispatch_event(session, IncidentEvent(inc.id, AlertEvent.OPENED), settings, lambda ch: sender)
    assert sender.messages[0].opened_at.startswith("2026-06-15T11:57")

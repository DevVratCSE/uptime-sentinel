"""Alert channel adapters.

Each adapter takes its I/O dependency (an ``httpx.Client`` or an SMTP factory)
as a constructor argument so tests can substitute fakes; nothing here opens a
network connection at import time.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import smtplib
from collections.abc import Callable
from dataclasses import asdict, dataclass
from email.message import EmailMessage
from typing import Any, Protocol

import httpx

from uptime_sentinel.config import Settings


class ChannelConfigError(ValueError):
    pass


class DeliveryError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class AlertMessage:
    event: str  # "opened" | "resolved"
    incident_id: int
    title: str
    detail: str
    dedupe_key: str
    opened_at: str
    resolved_at: str | None = None
    url: str | None = None

    @property
    def subject(self) -> str:
        prefix = "[RESOLVED]" if self.event == "resolved" else "[DOWN]"
        return f"{prefix} {self.title}"

    def as_text(self) -> str:
        lines = [self.subject, "", self.detail, "", f"Opened: {self.opened_at}"]
        if self.resolved_at:
            lines.append(f"Resolved: {self.resolved_at}")
        if self.url:
            lines.append(self.url)
        return "\n".join(lines)


class Sender(Protocol):
    def send(self, message: AlertMessage) -> None: ...


def _require(config: dict[str, Any], *keys: str) -> None:
    missing = [k for k in keys if not config.get(k)]
    if missing:
        raise ChannelConfigError(f"missing config keys: {', '.join(missing)}")


def _raise_for_status(response: httpx.Response, what: str) -> None:
    if response.status_code >= 400:
        raise DeliveryError(f"{what} returned HTTP {response.status_code}: {response.text[:200]}")


class TelegramSender:
    API = "https://api.telegram.org"

    def __init__(self, config: dict[str, Any], client: httpx.Client) -> None:
        _require(config, "bot_token", "chat_id")
        self.bot_token = str(config["bot_token"])
        self.chat_id = str(config["chat_id"])
        self.client = client

    def send(self, message: AlertMessage) -> None:
        url = f"{self.API}/bot{self.bot_token}/sendMessage"
        resp = self.client.post(
            url,
            json={
                "chat_id": self.chat_id,
                "text": message.as_text(),
                "disable_web_page_preview": True,
            },
        )
        _raise_for_status(resp, "Telegram")
        body = resp.json()
        if not body.get("ok", False):
            raise DeliveryError(f"Telegram error: {body.get('description', body)}")


class SlackSender:
    def __init__(self, config: dict[str, Any], client: httpx.Client) -> None:
        _require(config, "webhook_url")
        self.webhook_url = str(config["webhook_url"])
        self.client = client

    def send(self, message: AlertMessage) -> None:
        emoji = ":white_check_mark:" if message.event == "resolved" else ":rotating_light:"
        payload = {
            "text": f"{emoji} {message.subject}",
            "blocks": [
                {
                    "type": "section",
                    "text": {"type": "mrkdwn", "text": f"{emoji} *{message.subject}*"},
                },
                {"type": "section", "text": {"type": "plain_text", "text": message.detail[:2900]}},
            ],
        }
        _raise_for_status(self.client.post(self.webhook_url, json=payload), "Slack")


class WebhookSender:
    """POSTs JSON. If ``secret`` is configured, adds ``X-Sentinel-Signature: sha256=<hmac>``."""

    def __init__(self, config: dict[str, Any], client: httpx.Client) -> None:
        _require(config, "url")
        self.url = str(config["url"])
        self.secret = config.get("secret")
        self.client = client

    @staticmethod
    def sign(secret: str, body: bytes) -> str:
        return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()

    def send(self, message: AlertMessage) -> None:
        body = json.dumps(asdict(message), sort_keys=True).encode()
        headers = {"Content-Type": "application/json"}
        if self.secret:
            headers["X-Sentinel-Signature"] = self.sign(str(self.secret), body)
        _raise_for_status(self.client.post(self.url, content=body, headers=headers), "Webhook")


SMTPFactory = Callable[[str, int], smtplib.SMTP]


class EmailSender:
    def __init__(
        self, config: dict[str, Any], settings: Settings, smtp_factory: SMTPFactory | None = None
    ) -> None:
        _require(config, "to")
        to = config["to"]
        self.recipients: list[str] = [to] if isinstance(to, str) else [str(x) for x in to]
        self.host = str(config.get("smtp_host") or settings.smtp_host)
        self.port = int(config.get("smtp_port") or settings.smtp_port)
        self.sender = str(config.get("from") or settings.smtp_from)
        self.username = settings.smtp_username
        self.password = settings.smtp_password
        self.starttls = settings.smtp_starttls
        self.smtp_factory: SMTPFactory = smtp_factory or (
            lambda host, port: smtplib.SMTP(host, port, timeout=15)
        )

    def build(self, message: AlertMessage) -> EmailMessage:
        msg = EmailMessage()
        msg["Subject"] = message.subject
        msg["From"] = self.sender
        msg["To"] = ", ".join(self.recipients)
        msg.set_content(message.as_text())
        return msg

    def send(self, message: AlertMessage) -> None:
        try:
            with self.smtp_factory(self.host, self.port) as smtp:
                if self.starttls:
                    smtp.starttls()
                if self.username and self.password:
                    smtp.login(self.username, self.password)
                smtp.send_message(self.build(message))
        except (smtplib.SMTPException, OSError) as exc:
            raise DeliveryError(f"SMTP error: {exc}") from exc


def build_sender(
    channel_type: str,
    config: dict[str, Any],
    settings: Settings,
    *,
    http_client: httpx.Client,
    smtp_factory: SMTPFactory | None = None,
) -> Sender:
    if channel_type == "telegram":
        return TelegramSender(config, http_client)
    if channel_type == "slack":
        return SlackSender(config, http_client)
    if channel_type == "webhook":
        return WebhookSender(config, http_client)
    if channel_type == "email":
        return EmailSender(config, settings, smtp_factory)
    raise ChannelConfigError(f"unknown channel type {channel_type!r}")


SECRET_KEYS = frozenset({"bot_token", "webhook_url", "secret", "url"})


def redact_config(config: dict[str, Any]) -> dict[str, Any]:
    """Mask secrets for API responses (keeps a short suffix so users can tell them apart)."""
    out: dict[str, Any] = {}
    for key, value in config.items():
        if key in SECRET_KEYS and isinstance(value, str) and value:
            out[key] = "****" + value[-4:] if len(value) > 8 else "****"
        else:
            out[key] = value
    return out

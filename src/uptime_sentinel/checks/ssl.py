"""TLS certificate expiry check."""

from __future__ import annotations

import socket
import ssl
import time
from collections.abc import Callable
from datetime import UTC, datetime

from uptime_sentinel.checks.base import CheckOutcome, elapsed_ms, split_host_port

CertFetcher = Callable[[str, int, float], datetime]


def _fetch_not_after(host: str, port: int, timeout: float) -> datetime:
    """Return the leaf certificate's ``notAfter`` (verifies the chain and hostname)."""
    context = ssl.create_default_context()
    with (
        socket.create_connection((host, port), timeout=timeout) as sock,
        context.wrap_socket(sock, server_hostname=host) as tls,
    ):
        cert = tls.getpeercert()
    if not cert or "notAfter" not in cert:
        raise ssl.SSLError("peer certificate has no notAfter field")
    not_after = cert["notAfter"]
    assert isinstance(not_after, str)
    return datetime.fromtimestamp(ssl.cert_time_to_seconds(not_after), tz=UTC)


def days_until(not_after: datetime, now: datetime) -> float:
    return (not_after - now).total_seconds() / 86400.0


def check_ssl(
    target: str,
    *,
    timeout: float = 10.0,
    warn_days: int = 14,
    now: datetime | None = None,
    fetch: CertFetcher = _fetch_not_after,
) -> CheckOutcome:
    """Fail if the certificate is invalid, unreachable or expires within ``warn_days``."""
    host, port = split_host_port(target, default_port=443)
    now = now or datetime.now(UTC)
    start = time.perf_counter()
    try:
        not_after = fetch(host, port, timeout)
    except ssl.SSLCertVerificationError as exc:
        return CheckOutcome(False, f"certificate invalid: {exc.verify_message}", elapsed_ms(start))
    except (ssl.SSLError, OSError) as exc:
        return CheckOutcome(False, f"TLS handshake failed: {exc}", elapsed_ms(start))
    latency = elapsed_ms(start)
    days = days_until(not_after, now)
    extra = {"days_remaining": round(days, 2), "not_after": not_after.isoformat()}
    if days < 0:
        return CheckOutcome(
            False, f"certificate expired {abs(days):.1f} days ago", latency, extra=extra
        )
    if days < warn_days:
        return CheckOutcome(
            False, f"certificate expires in {days:.1f} days (< {warn_days})", latency, extra=extra
        )
    return CheckOutcome(True, f"certificate valid for {days:.1f} days", latency, extra=extra)

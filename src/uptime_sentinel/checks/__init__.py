"""Check implementations and a dispatcher that maps a monitor spec to its check."""

from __future__ import annotations

from uptime_sentinel.checks.base import CheckOutcome, MonitorSpec
from uptime_sentinel.checks.dns import check_dns
from uptime_sentinel.checks.http import check_http
from uptime_sentinel.checks.ssl import check_ssl
from uptime_sentinel.checks.tcp import check_tcp

__all__ = [
    "CheckOutcome",
    "MonitorSpec",
    "check_dns",
    "check_http",
    "check_ssl",
    "check_tcp",
    "run_check",
]


def run_check(spec: MonitorSpec, *, user_agent: str = "uptime-sentinel/0.1") -> CheckOutcome:
    """Run the right check for ``spec``. Unexpected exceptions become a failed outcome."""
    try:
        if spec.type == "http":
            return check_http(
                spec.target,
                timeout=spec.timeout_seconds,
                expected_status=spec.expected_status,
                keyword=spec.keyword,
                user_agent=user_agent,
            )
        if spec.type == "tcp":
            return check_tcp(spec.target, timeout=spec.timeout_seconds)
        if spec.type == "dns":
            return check_dns(
                spec.target,
                record_type=spec.dns_record_type or "A",
                expected=spec.expected_value,
                timeout=spec.timeout_seconds,
            )
        if spec.type == "ssl":
            return check_ssl(
                spec.target, timeout=spec.timeout_seconds, warn_days=spec.ssl_warn_days
            )
    except Exception as exc:  # a bug in a check must never kill the worker
        return CheckOutcome(False, f"internal check error: {type(exc).__name__}: {exc}")
    return CheckOutcome(False, f"unknown monitor type {spec.type!r}")

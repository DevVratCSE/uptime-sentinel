"""DNS resolution check, optionally asserting an expected record value."""

from __future__ import annotations

import time
from collections.abc import Callable

from uptime_sentinel.checks.base import CheckOutcome, elapsed_ms

Resolver = Callable[[str, str, float], list[str]]

SUPPORTED_RECORD_TYPES = frozenset({"A", "AAAA", "CNAME", "MX", "NS", "TXT"})


class DNSLookupError(Exception):
    """Raised by resolvers for NXDOMAIN, no answer, timeouts, etc."""


def _dnspython_resolve(name: str, record_type: str, timeout: float) -> list[str]:
    import dns.exception
    import dns.resolver

    resolver = dns.resolver.Resolver()
    resolver.lifetime = timeout
    try:
        answer = resolver.resolve(name, record_type)
    except (dns.resolver.NXDOMAIN, dns.resolver.NoAnswer, dns.resolver.NoNameservers) as exc:
        raise DNSLookupError(str(exc)) from exc
    except dns.exception.Timeout as exc:
        raise DNSLookupError(f"timeout after {timeout:g}s") from exc
    return [rdata.to_text() for rdata in answer]


def normalise_record(value: str) -> str:
    """Lower-case, strip quotes and the trailing root dot so comparisons are stable."""
    value = value.strip().strip('"').lower()
    return value[:-1] if value.endswith(".") else value


def check_dns(
    name: str,
    *,
    record_type: str = "A",
    expected: str | None = None,
    timeout: float = 5.0,
    resolve: Resolver = _dnspython_resolve,
) -> CheckOutcome:
    """Resolve ``name``. If ``expected`` is set, one of the answers must match it.

    For MX records the expected value may omit the preference (``mail.example.com``).
    """
    rtype = record_type.upper()
    if rtype not in SUPPORTED_RECORD_TYPES:
        return CheckOutcome(False, f"unsupported record type {record_type!r}")
    start = time.perf_counter()
    try:
        answers = resolve(name, rtype, timeout)
    except DNSLookupError as exc:
        return CheckOutcome(False, f"lookup failed: {exc}", elapsed_ms(start))
    latency = elapsed_ms(start)
    if not answers:
        return CheckOutcome(False, "no records returned", latency)

    normalised = [normalise_record(a) for a in answers]
    if expected is not None:
        want = normalise_record(expected)
        candidates = set(normalised)
        if rtype == "MX":
            candidates |= {a.split()[-1] for a in normalised}
        if want not in candidates:
            return CheckOutcome(
                False,
                f"{rtype} {name}: expected {expected!r}, got {', '.join(answers)}",
                latency,
                extra={"answers": answers},
            )
    return CheckOutcome(
        True, f"{rtype} {name} -> {', '.join(answers)}", latency, extra={"answers": answers}
    )

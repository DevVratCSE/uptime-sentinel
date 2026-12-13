"""Shared types for checks.

Every check is a plain function that takes its inputs (plus injectable I/O
callables for testing) and returns a :class:`CheckOutcome`. Checks never touch
the database and never raise for expected network failures.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True, slots=True)
class CheckOutcome:
    ok: bool
    detail: str
    latency_ms: float | None = None
    status_code: int | None = None
    extra: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class MonitorSpec:
    """ORM-independent description of what to check."""

    type: str
    target: str
    timeout_seconds: float = 10.0
    expected_status: int | None = None
    keyword: str | None = None
    dns_record_type: str | None = None
    expected_value: str | None = None
    ssl_warn_days: int = 14


Clock = Callable[[], float]


def elapsed_ms(start: float, clock: Clock = time.perf_counter) -> float:
    return round((clock() - start) * 1000.0, 2)


def split_host_port(target: str, default_port: int) -> tuple[str, int]:
    """Parse ``host``, ``host:port`` or ``[v6]:port``."""
    target = target.strip()
    for prefix in ("tcp://", "ssl://", "https://"):
        if target.startswith(prefix):
            target = target[len(prefix) :]
    target = target.split("/", 1)[0]
    if target.startswith("["):
        host, _, rest = target[1:].partition("]")
        port = int(rest[1:]) if rest.startswith(":") else default_port
        return host, port
    if target.count(":") == 1:
        host, port_s = target.split(":")
        return host, int(port_s)
    return target, default_port

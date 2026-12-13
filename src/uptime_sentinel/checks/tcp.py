"""TCP connect check."""

from __future__ import annotations

import socket
import time
from collections.abc import Callable
from typing import Protocol

from uptime_sentinel.checks.base import CheckOutcome, elapsed_ms, split_host_port


class _Closeable(Protocol):
    def close(self) -> None: ...


Connector = Callable[[tuple[str, int], float], _Closeable]


def _default_connect(address: tuple[str, int], timeout: float) -> _Closeable:
    return socket.create_connection(address, timeout=timeout)


def check_tcp(
    target: str,
    *,
    timeout: float = 5.0,
    connect: Connector = _default_connect,
) -> CheckOutcome:
    """Open a TCP connection to ``host:port`` and close it again."""
    try:
        host, port = split_host_port(target, default_port=80)
    except ValueError:
        return CheckOutcome(False, f"invalid target {target!r}, expected host:port")
    start = time.perf_counter()
    try:
        conn = connect((host, port), timeout)
    except TimeoutError:
        return CheckOutcome(False, f"connect timeout after {timeout:g}s", elapsed_ms(start))
    except OSError as exc:
        return CheckOutcome(False, f"connect failed: {exc}", elapsed_ms(start))
    latency = elapsed_ms(start)
    conn.close()
    return CheckOutcome(True, f"connected to {host}:{port}", latency)

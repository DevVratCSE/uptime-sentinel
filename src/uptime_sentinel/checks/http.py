"""HTTP(S) check: status code, latency and optional body keyword."""

from __future__ import annotations

import time

import httpx

from uptime_sentinel.checks.base import CheckOutcome, elapsed_ms

DEFAULT_USER_AGENT = "uptime-sentinel/0.1"


def check_http(
    url: str,
    *,
    timeout: float = 10.0,
    expected_status: int | None = None,
    keyword: str | None = None,
    client: httpx.Client | None = None,
    user_agent: str = DEFAULT_USER_AGENT,
) -> CheckOutcome:
    """GET ``url`` and judge the response.

    * ``expected_status`` set: the status must match exactly.
    * otherwise any status < 400 counts as up.
    * ``keyword`` set: it must appear in the response body.

    ``client`` is injectable so tests can pass an ``httpx.MockTransport``.
    """
    own_client = client is None
    http = client or httpx.Client(follow_redirects=True, timeout=timeout)
    start = time.perf_counter()
    try:
        response = http.get(url, headers={"User-Agent": user_agent}, timeout=timeout)
    except httpx.TimeoutException:
        return CheckOutcome(False, f"timeout after {timeout:g}s", latency_ms=elapsed_ms(start))
    except httpx.HTTPError as exc:
        return CheckOutcome(
            False, f"request error: {type(exc).__name__}: {exc}", latency_ms=elapsed_ms(start)
        )
    finally:
        if own_client:
            http.close()

    latency = elapsed_ms(start)
    code = response.status_code
    if expected_status is not None and code != expected_status:
        return CheckOutcome(
            False,
            f"status {code}, expected {expected_status}",
            latency_ms=latency,
            status_code=code,
        )
    if expected_status is None and code >= 400:
        return CheckOutcome(False, f"status {code}", latency_ms=latency, status_code=code)
    if keyword and keyword not in response.text:
        return CheckOutcome(
            False, f"keyword {keyword!r} not found", latency_ms=latency, status_code=code
        )
    return CheckOutcome(True, f"status {code}", latency_ms=latency, status_code=code)

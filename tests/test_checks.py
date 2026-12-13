from __future__ import annotations

import socket
import ssl
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from uptime_sentinel import checks
from uptime_sentinel.checks import MonitorSpec, run_check
from uptime_sentinel.checks.base import CheckOutcome, split_host_port
from uptime_sentinel.checks.dns import DNSLookupError, check_dns, normalise_record
from uptime_sentinel.checks.http import check_http
from uptime_sentinel.checks.ssl import check_ssl, days_until
from uptime_sentinel.checks.tcp import check_tcp

# ------------------------------------------------------------------------------- helpers


def mock_client(handler: httpx.MockTransport | None = None, **kw: object) -> httpx.Client:
    return httpx.Client(transport=handler, follow_redirects=True)


def responder(status: int = 200, body: str = "hello world") -> httpx.MockTransport:
    return httpx.MockTransport(lambda req: httpx.Response(status, text=body))


# ------------------------------------------------------------------------------- split


@pytest.mark.parametrize(
    ("target", "default", "expected"),
    [
        ("example.com", 443, ("example.com", 443)),
        ("example.com:8443", 443, ("example.com", 8443)),
        ("https://example.com/path", 443, ("example.com", 443)),
        ("tcp://db.internal.test:5432", 80, ("db.internal.test", 5432)),
        ("[2001:db8::1]:22", 80, ("2001:db8::1", 22)),
        ("[2001:db8::1]", 80, ("2001:db8::1", 80)),
    ],
)
def test_split_host_port(target: str, default: int, expected: tuple[str, int]) -> None:
    assert split_host_port(target, default) == expected


# ------------------------------------------------------------------------------- HTTP


def test_http_ok() -> None:
    out = check_http("https://svc.test/", client=mock_client(responder(200)))
    assert out.ok and out.status_code == 200
    assert out.latency_ms is not None and out.latency_ms >= 0


def test_http_server_error_is_down() -> None:
    out = check_http("https://svc.test/", client=mock_client(responder(503)))
    assert not out.ok and out.status_code == 503 and "503" in out.detail


def test_http_expected_status_mismatch() -> None:
    out = check_http("https://svc.test/", expected_status=204, client=mock_client(responder(200)))
    assert not out.ok and "expected 204" in out.detail


def test_http_expected_non_2xx_status_is_up() -> None:
    out = check_http("https://svc.test/", expected_status=401, client=mock_client(responder(401)))
    assert out.ok


def test_http_keyword_found_and_missing() -> None:
    client = mock_client(responder(200, "<h1>All good</h1>"))
    assert check_http("https://svc.test/", keyword="All good", client=client).ok
    out = check_http("https://svc.test/", keyword="Maintenance", client=client)
    assert not out.ok and "not found" in out.detail


def test_http_timeout() -> None:
    def boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=request)

    out = check_http("https://svc.test/", timeout=2, client=mock_client(httpx.MockTransport(boom)))
    assert not out.ok and out.detail == "timeout after 2s"


def test_http_connection_error() -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    out = check_http("https://svc.test/", client=mock_client(httpx.MockTransport(refuse)))
    assert not out.ok and "ConnectError" in out.detail


def test_http_sends_user_agent_and_follows_redirects() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path == "/old":
            return httpx.Response(301, headers={"Location": "https://svc.test/new"})
        return httpx.Response(200, text="moved here")

    out = check_http(
        "https://svc.test/old",
        client=mock_client(httpx.MockTransport(handler)),
        user_agent="probe/1",
    )
    assert out.ok
    assert [r.url.path for r in seen] == ["/old", "/new"]
    assert seen[0].headers["User-Agent"] == "probe/1"


# ------------------------------------------------------------------------------- TCP


class FakeConn:
    closed = False

    def close(self) -> None:
        self.closed = True


def test_tcp_ok_closes_connection() -> None:
    conn = FakeConn()
    calls: list[tuple[tuple[str, int], float]] = []

    def connect(addr: tuple[str, int], timeout: float) -> FakeConn:
        calls.append((addr, timeout))
        return conn

    out = check_tcp("db.test:5432", timeout=3, connect=connect)
    assert out.ok and conn.closed
    assert calls == [(("db.test", 5432), 3)]


@pytest.mark.parametrize(
    ("exc", "fragment"),
    [
        (TimeoutError(), "timeout"),
        (ConnectionRefusedError("refused"), "connect failed"),
        (socket.gaierror("no such host"), "connect failed"),
    ],
)
def test_tcp_failures(exc: Exception, fragment: str) -> None:
    def connect(addr: tuple[str, int], timeout: float) -> FakeConn:
        raise exc

    out = check_tcp("db.test:5432", connect=connect)
    assert not out.ok and fragment in out.detail


def test_tcp_invalid_port() -> None:
    out = check_tcp("db.test:notaport", connect=lambda a, t: FakeConn())
    assert not out.ok and "invalid target" in out.detail


# ------------------------------------------------------------------------------- DNS


def fake_resolver(answers: dict[tuple[str, str], list[str]]):  # type: ignore[no-untyped-def]
    def resolve(name: str, rtype: str, timeout: float) -> list[str]:
        if (name, rtype) not in answers:
            raise DNSLookupError("NXDOMAIN")
        return answers[(name, rtype)]

    return resolve


def test_dns_resolves() -> None:
    out = check_dns("svc.test", resolve=fake_resolver({("svc.test", "A"): ["192.0.2.10"]}))
    assert out.ok and out.extra["answers"] == ["192.0.2.10"]


def test_dns_expected_value_match_and_mismatch() -> None:
    r = fake_resolver({("svc.test", "A"): ["192.0.2.10", "192.0.2.11"]})
    assert check_dns("svc.test", expected="192.0.2.11", resolve=r).ok
    out = check_dns("svc.test", expected="198.51.100.1", resolve=r)
    assert not out.ok and "expected" in out.detail


def test_dns_cname_trailing_dot_and_case_insensitive() -> None:
    r = fake_resolver({("www.svc.test", "CNAME"): ["Edge.CDN.test."]})
    assert check_dns("www.svc.test", record_type="cname", expected="edge.cdn.test", resolve=r).ok


def test_dns_mx_expected_without_preference() -> None:
    r = fake_resolver({("svc.test", "MX"): ["10 mail.svc.test."]})
    assert check_dns("svc.test", record_type="MX", expected="mail.svc.test", resolve=r).ok


def test_dns_txt_quotes_are_ignored() -> None:
    r = fake_resolver({("svc.test", "TXT"): ['"v=spf1 -all"']})
    assert check_dns("svc.test", record_type="TXT", expected="v=spf1 -all", resolve=r).ok


def test_dns_nxdomain_and_empty_and_unsupported() -> None:
    assert not check_dns("missing.test", resolve=fake_resolver({})).ok
    empty = check_dns("svc.test", resolve=fake_resolver({("svc.test", "A"): []}))
    assert not empty.ok and "no records" in empty.detail
    bad = check_dns("svc.test", record_type="SRV", resolve=fake_resolver({}))
    assert not bad.ok and "unsupported" in bad.detail


def test_normalise_record() -> None:
    assert normalise_record(' "Host.Example.TEST." ') == "host.example.test"


# ------------------------------------------------------------------------------- SSL

NOW = datetime(2026, 6, 1, tzinfo=UTC)


def fetch_returning(days: float):  # type: ignore[no-untyped-def]
    def fetch(host: str, port: int, timeout: float) -> datetime:
        return NOW + timedelta(days=days)

    return fetch


def test_ssl_valid() -> None:
    out = check_ssl("svc.test", now=NOW, fetch=fetch_returning(60))
    assert out.ok and out.extra["days_remaining"] == 60


def test_ssl_expiring_soon_fails() -> None:
    out = check_ssl("svc.test:8443", warn_days=14, now=NOW, fetch=fetch_returning(5.5))
    assert not out.ok and "expires in 5.5 days" in out.detail


def test_ssl_expired() -> None:
    out = check_ssl("svc.test", now=NOW, fetch=fetch_returning(-2))
    assert not out.ok and "expired" in out.detail


def test_ssl_passes_host_and_port() -> None:
    seen: list[tuple[str, int]] = []

    def fetch(host: str, port: int, timeout: float) -> datetime:
        seen.append((host, port))
        return NOW + timedelta(days=90)

    check_ssl("svc.test:8443", now=NOW, fetch=fetch)
    check_ssl("svc.test", now=NOW, fetch=fetch)
    assert seen == [("svc.test", 8443), ("svc.test", 443)]


def test_ssl_verification_error() -> None:
    def fetch(host: str, port: int, timeout: float) -> datetime:
        err = ssl.SSLCertVerificationError("bad cert")
        err.verify_message = "self-signed certificate"
        raise err

    out = check_ssl("svc.test", now=NOW, fetch=fetch)
    assert not out.ok and "self-signed" in out.detail


def test_ssl_connection_error() -> None:
    def fetch(host: str, port: int, timeout: float) -> datetime:
        raise ConnectionResetError("reset")

    out = check_ssl("svc.test", now=NOW, fetch=fetch)
    assert not out.ok and "handshake failed" in out.detail


def test_days_until() -> None:
    assert days_until(NOW + timedelta(hours=36), NOW) == pytest.approx(1.5)


# ------------------------------------------------------------------------------- dispatch


@pytest.mark.parametrize("mtype", ["http", "tcp", "dns", "ssl"])
def test_run_check_dispatches_by_type(mtype: str, monkeypatch: pytest.MonkeyPatch) -> None:
    called: list[str] = []

    def fake(name: str):  # type: ignore[no-untyped-def]
        def inner(*args: object, **kwargs: object) -> CheckOutcome:
            called.append(name)
            return CheckOutcome(True, name)

        return inner

    for name in ("http", "tcp", "dns", "ssl"):
        monkeypatch.setattr(checks, f"check_{name}", fake(name))
    out = run_check(MonitorSpec(type=mtype, target="svc.test:443"))
    assert out.ok and called == [mtype]


def test_run_check_unknown_type() -> None:
    out = run_check(MonitorSpec(type="icmp", target="svc.test"))
    assert not out.ok and "unknown monitor type" in out.detail


def test_run_check_wraps_unexpected_exceptions(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(*args: object, **kwargs: object) -> CheckOutcome:
        raise KeyError("oops")

    monkeypatch.setattr(checks, "check_tcp", broken)
    out = run_check(MonitorSpec(type="tcp", target="svc.test:1"))
    assert not out.ok and "internal check error" in out.detail

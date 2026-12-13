"""Tests for the stdlib-only agent script and its contract with the server schema."""

from __future__ import annotations

import importlib.util
import io
import json
import sys
import urllib.error
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

from uptime_sentinel.api.schemas import MetricIn

AGENT_PATH = Path(__file__).resolve().parent.parent / "agent" / "sentinel_agent.py"


@pytest.fixture(scope="module")
def agent() -> ModuleType:
    spec = importlib.util.spec_from_file_location("sentinel_agent", AGENT_PATH)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules["sentinel_agent"] = module
    spec.loader.exec_module(module)
    return module


MEMINFO = """\
MemTotal:        8000000 kB
MemFree:          500000 kB
MemAvailable:    2000000 kB
Buffers:          100000 kB
Cached:          1000000 kB
SwapTotal:       2000000 kB
SwapFree:        1500000 kB
HugePages_Total:       0
"""

MEMINFO_OLD_KERNEL = """\
MemTotal:        1000 kB
MemFree:          100 kB
Buffers:          100 kB
Cached:           200 kB
SwapTotal:          0 kB
SwapFree:           0 kB
"""


def test_parse_loadavg(agent: ModuleType) -> None:
    assert agent.parse_loadavg("0.42 0.37 0.30 1/123 4567\n") == (0.42, 0.37, 0.30)
    with pytest.raises(ValueError):
        agent.parse_loadavg("garbage")


def test_parse_meminfo(agent: ModuleType) -> None:
    info = agent.parse_meminfo(MEMINFO)
    assert info["MemTotal"] == 8_000_000 and info["HugePages_Total"] == 0
    assert "not a line" not in agent.parse_meminfo("not a line\n")


def test_memory_percentages_uses_memavailable(agent: ModuleType) -> None:
    mem, swap = agent.memory_percentages(agent.parse_meminfo(MEMINFO))
    assert mem == 75.0  # (8_000_000 - 2_000_000) / 8_000_000
    assert swap == 25.0


def test_memory_percentages_old_kernel_and_no_swap(agent: ModuleType) -> None:
    mem, swap = agent.memory_percentages(agent.parse_meminfo(MEMINFO_OLD_KERNEL))
    assert mem == 60.0  # 1000 - (100 + 100 + 200)
    assert swap == 0.0


def test_statvfs_percentages(agent: ModuleType) -> None:
    st = SimpleNamespace(f_blocks=1000, f_bfree=150, f_bavail=100, f_files=500, f_ffree=400)
    disk, inodes = agent.statvfs_percentages(st)
    assert disk == pytest.approx(89.47, abs=0.01)  # 850 / (850 + 100), like df
    assert inodes == 20.0
    zero = SimpleNamespace(f_blocks=0, f_bfree=0, f_bavail=0, f_files=0, f_ffree=0)
    assert agent.statvfs_percentages(zero) == (None, None)


def test_collect_reads_fake_proc(agent: ModuleType, tmp_path: Path) -> None:
    (tmp_path / "loadavg").write_text("1.50 1.00 0.50 2/300 999\n")
    (tmp_path / "meminfo").write_text(MEMINFO)
    payload = agent.collect(str(tmp_path), proc_root=str(tmp_path))
    assert (payload["load1"], payload["load5"], payload["load15"]) == (1.5, 1.0, 0.5)
    assert payload["mem_used_pct"] == 75.0 and payload["swap_used_pct"] == 25.0
    assert payload["disk_used_pct"] is not None
    # The server accepts exactly what the agent produces.
    parsed = MetricIn.model_validate(payload)
    assert parsed.load5 == 1.0 and parsed.mem_used_pct == 75.0


def test_collect_falls_back_without_proc(agent: ModuleType, tmp_path: Path) -> None:
    payload = agent.collect(str(tmp_path), proc_root=str(tmp_path / "missing"))
    assert payload["mem_used_pct"] is None and payload["swap_used_pct"] is None
    assert "load1" in payload  # from os.getloadavg() where available, else None
    MetricIn.model_validate(payload)


def test_collect_bad_disk_path(agent: ModuleType, tmp_path: Path) -> None:
    payload = agent.collect(str(tmp_path / "nope"), proc_root=str(tmp_path))
    assert payload["disk_used_pct"] is None and payload["inodes_used_pct"] is None


class FakeResponse(io.BytesIO):
    def __enter__(self) -> FakeResponse:
        return self

    def __exit__(self, *a: object) -> None:
        return None


def test_post_sends_bearer_token(agent: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}

    def fake_urlopen(request: Any, timeout: float) -> FakeResponse:
        captured["url"] = request.full_url
        captured["auth"] = request.get_header("Authorization")
        captured["body"] = json.loads(request.data)
        return FakeResponse(b'{"incidents_opened": 0}')

    monkeypatch.setattr(agent.urllib.request, "urlopen", fake_urlopen)
    out = agent.post("https://status.example.test/", "sa_tok", {"load1": 1.0})
    assert out == {"incidents_opened": 0}
    assert captured["url"] == "https://status.example.test/api/v1/ingest/metrics"
    assert captured["auth"] == "Bearer sa_tok"
    assert captured["body"] == {"load1": 1.0}


def test_post_rejects_non_http_url(agent: ModuleType) -> None:
    with pytest.raises(ValueError):
        agent.post("file:///etc/passwd", "t", {})


def test_main_dry_run_prints_json(agent: ModuleType, capsys: pytest.CaptureFixture[str]) -> None:
    assert agent.main(["--dry-run"]) == 0
    assert "collected_at" in json.loads(capsys.readouterr().out)


def test_main_requires_url_and_token(agent: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SENTINEL_URL", raising=False)
    monkeypatch.delenv("SENTINEL_AGENT_TOKEN", raising=False)
    assert agent.main([]) == 2


def test_main_reports_http_errors(agent: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(*a: object, **k: object) -> None:
        raise urllib.error.HTTPError("u", 401, "unauthorized", None, None)  # type: ignore[arg-type]

    monkeypatch.setattr(agent.urllib.request, "urlopen", fail)
    assert agent.main(["--url", "https://s.test", "--token", "x"]) == 1

    def unreachable(*a: object, **k: object) -> None:
        raise urllib.error.URLError("no route")

    monkeypatch.setattr(agent.urllib.request, "urlopen", unreachable)
    assert agent.main(["--url", "https://s.test", "--token", "x"]) == 1


def test_main_success_verbose(
    agent: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(
        agent.urllib.request, "urlopen", lambda req, timeout: FakeResponse(b'{"metric_id": 1}')
    )
    assert agent.main(["--url", "https://s.test", "--token", "x", "-v"]) == 0
    assert '"metric_id": 1' in capsys.readouterr().out

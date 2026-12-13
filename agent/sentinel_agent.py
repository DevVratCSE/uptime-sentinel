#!/usr/bin/env python3
"""uptime-sentinel server agent.

Single file, standard library only. Collects load average, memory, swap, disk
and inode usage and POSTs them to an uptime-sentinel server.

On Linux it reads ``/proc``; elsewhere it falls back to ``os.getloadavg`` and
``os.statvfs`` and reports memory/swap as unknown (null) rather than guessing.

Configuration (flags override environment):

    SENTINEL_URL           e.g. https://status.example.com
    SENTINEL_AGENT_TOKEN   token printed by `sentinel create-agent <name>`
    SENTINEL_DISK_PATH     filesystem to measure (default: /)

Usage:

    sentinel_agent.py --dry-run           # print the JSON payload, send nothing
    sentinel_agent.py                     # collect once and POST (cron/systemd timer)
    sentinel_agent.py --loop 60           # collect every 60 s until killed
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import sys
import time
import urllib.error
import urllib.request
from datetime import UTC, datetime
from typing import Any

__version__ = "0.1.0"

INGEST_PATH = "/api/v1/ingest/metrics"


# ----------------------------------------------------------------------------- parsing


def parse_loadavg(text: str) -> tuple[float, float, float]:
    """Parse ``/proc/loadavg`` (``"0.42 0.37 0.30 1/123 4567"``)."""
    parts = text.split()
    if len(parts) < 3:
        raise ValueError(f"unexpected loadavg format: {text!r}")
    return float(parts[0]), float(parts[1]), float(parts[2])


def parse_meminfo(text: str) -> dict[str, int]:
    """Parse ``/proc/meminfo`` into a dict of kB values."""
    values: dict[str, int] = {}
    for line in text.splitlines():
        key, sep, rest = line.partition(":")
        if not sep:
            continue
        fields = rest.split()
        if fields and fields[0].isdigit():
            values[key.strip()] = int(fields[0])
    return values


def _pct(used: float, total: float) -> float | None:
    if total <= 0:
        return None
    return round(100.0 * used / total, 2)


def memory_percentages(meminfo: dict[str, int]) -> tuple[float | None, float | None]:
    """Return ``(mem_used_pct, swap_used_pct)``.

    Uses ``MemAvailable`` (kernel >= 3.14) so page cache is not counted as used;
    falls back to free + buffers + cached on older kernels.
    """
    mem_total = meminfo.get("MemTotal", 0)
    if "MemAvailable" in meminfo:
        available = meminfo["MemAvailable"]
    else:
        available = meminfo.get("MemFree", 0) + meminfo.get("Buffers", 0) + meminfo.get("Cached", 0)
    mem_pct = _pct(mem_total - available, mem_total)
    swap_total = meminfo.get("SwapTotal", 0)
    swap_pct = _pct(swap_total - meminfo.get("SwapFree", 0), swap_total) if swap_total else 0.0
    return mem_pct, swap_pct


def statvfs_percentages(st: Any) -> tuple[float | None, float | None]:
    """Return ``(disk_used_pct, inodes_used_pct)`` from an ``os.statvfs`` result.

    Disk usage matches ``df``: used / (used + available to unprivileged users).
    """
    used_blocks = st.f_blocks - st.f_bfree
    disk = _pct(used_blocks, used_blocks + st.f_bavail)
    inodes = _pct(st.f_files - st.f_ffree, st.f_files) if st.f_files else None
    return disk, inodes


# ----------------------------------------------------------------------------- collection


def _read(path: str) -> str | None:
    try:
        with open(path, encoding="ascii") as fh:
            return fh.read()
    except OSError:
        return None


def collect(disk_path: str = "/", proc_root: str = "/proc") -> dict[str, Any]:
    payload: dict[str, Any] = {
        "hostname": socket.gethostname(),
        "collected_at": datetime.now(UTC).isoformat(),
        "cpu_count": os.cpu_count(),
        "agent_version": __version__,
    }

    loadavg = _read(f"{proc_root}/loadavg")
    try:
        load = parse_loadavg(loadavg) if loadavg else os.getloadavg()
        payload["load1"], payload["load5"], payload["load15"] = (round(x, 2) for x in load)
    except (OSError, ValueError, AttributeError):
        payload["load1"] = payload["load5"] = payload["load15"] = None

    meminfo = _read(f"{proc_root}/meminfo")
    if meminfo:
        payload["mem_used_pct"], payload["swap_used_pct"] = memory_percentages(
            parse_meminfo(meminfo)
        )
    else:
        payload["mem_used_pct"] = payload["swap_used_pct"] = None

    try:
        payload["disk_used_pct"], payload["inodes_used_pct"] = statvfs_percentages(
            os.statvfs(disk_path)
        )
    except (OSError, AttributeError):  # AttributeError: no statvfs on Windows
        payload["disk_used_pct"] = payload["inodes_used_pct"] = None
    return payload


# ----------------------------------------------------------------------------- transport


def post(url: str, token: str, payload: dict[str, Any], timeout: float = 10.0) -> dict[str, Any]:
    if not url.startswith(("http://", "https://")):
        raise ValueError("SENTINEL_URL must start with http:// or https://")
    request = urllib.request.Request(
        url.rstrip("/") + INGEST_PATH,
        data=json.dumps(payload).encode(),
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "User-Agent": f"sentinel-agent/{__version__}",
        },
    )
    with urllib.request.urlopen(request, timeout=timeout) as resp:
        body = resp.read().decode() or "{}"
    result: dict[str, Any] = json.loads(body)
    return result


def run_once(args: argparse.Namespace) -> int:
    payload = collect(args.disk_path)
    if args.dry_run:
        print(json.dumps(payload, indent=2))
        return 0
    if not args.url or not args.token:
        print("error: SENTINEL_URL and SENTINEL_AGENT_TOKEN are required", file=sys.stderr)
        return 2
    try:
        result = post(args.url, args.token, payload, timeout=args.timeout)
    except urllib.error.HTTPError as exc:
        print(f"error: server returned HTTP {exc.code}", file=sys.stderr)
        return 1
    except (urllib.error.URLError, OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if args.verbose:
        print(json.dumps(result))
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="uptime-sentinel server agent")
    p.add_argument("--url", default=os.environ.get("SENTINEL_URL"))
    p.add_argument("--token", default=os.environ.get("SENTINEL_AGENT_TOKEN"))
    p.add_argument("--disk-path", default=os.environ.get("SENTINEL_DISK_PATH", "/"))
    p.add_argument("--timeout", type=float, default=10.0)
    p.add_argument(
        "--loop", type=float, metavar="SECONDS", help="keep running, collecting every SECONDS"
    )
    p.add_argument("--dry-run", action="store_true", help="print payload, do not send")
    p.add_argument("-v", "--verbose", action="store_true")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if not args.loop:
        return run_once(args)
    while True:  # pragma: no cover - long-running
        started = time.monotonic()
        run_once(args)
        time.sleep(max(1.0, args.loop - (time.monotonic() - started)))


if __name__ == "__main__":
    sys.exit(main())

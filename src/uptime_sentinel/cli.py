"""``sentinel`` command line: run the scheduler/worker, seed demo data, manage agents."""

from __future__ import annotations

import argparse
import logging
import sys
from collections.abc import Sequence

from uptime_sentinel.config import get_settings
from uptime_sentinel.db import get_sessionmaker


def _scheduler(args: argparse.Namespace) -> int:  # pragma: no cover - long-running
    from uptime_sentinel.worker.scheduler import (
        Enqueuer,
        InlineEnqueuer,
        RQEnqueuer,
        run_forever,
    )

    settings = get_settings()
    enqueuer: Enqueuer = (
        InlineEnqueuer() if settings.queue_mode == "inline" else RQEnqueuer(settings)
    )
    run_forever(get_sessionmaker(), enqueuer, settings)
    return 0


def _worker(args: argparse.Namespace) -> int:  # pragma: no cover - long-running
    from redis import Redis
    from rq import Queue, Worker

    settings = get_settings()
    conn = Redis.from_url(settings.redis_url)
    worker = Worker([Queue(settings.queue_name, connection=conn)], connection=conn)
    worker.work(burst=args.burst)
    return 0


def _seed(args: argparse.Namespace) -> int:
    from uptime_sentinel.seed import seed_demo

    with get_sessionmaker()() as session:
        report = seed_demo(session, with_history=args.with_history)
    print(f"monitors created: {report.monitors_created}")
    if report.synthetic_results:
        print(f"synthetic check results written: {report.synthetic_results} (demo data)")
    if report.agent_token:
        print("agent 'demo-server' token (shown once):")
        print(f"  {report.agent_token}")
    return 0


def _create_agent(args: argparse.Namespace) -> int:
    from uptime_sentinel.agents import generate_token, hash_token
    from uptime_sentinel.models import Agent

    token = generate_token()
    with get_sessionmaker()() as session:
        session.add(Agent(name=args.name, token_hash=hash_token(token)))
        session.commit()
    print(token)
    return 0


def _check_once(args: argparse.Namespace) -> int:
    from uptime_sentinel.worker.jobs import execute_monitor_check

    settings = get_settings()
    with get_sessionmaker()() as session:
        outcome, report = execute_monitor_check(session, args.monitor_id, settings)
    if outcome is None:
        print("monitor not found or disabled", file=sys.stderr)
        return 1
    print(f"ok={outcome.ok} latency_ms={outcome.latency_ms} detail={outcome.detail}")
    print(f"alerts sent={report.sent} failed={report.failed}")
    return 0 if outcome.ok else 2


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="sentinel", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("scheduler", help="enqueue due checks forever").set_defaults(func=_scheduler)

    w = sub.add_parser("worker", help="run an RQ worker for check jobs")
    w.add_argument("--burst", action="store_true", help="exit when the queue is empty")
    w.set_defaults(func=_worker)

    s = sub.add_parser("seed-demo", help="create demo monitors and a demo agent")
    s.add_argument(
        "--with-history",
        action="store_true",
        help="also write 90 days of SYNTHETIC results for the status page",
    )
    s.set_defaults(func=_seed)

    a = sub.add_parser("create-agent", help="register an agent and print its token")
    a.add_argument("name")
    a.set_defaults(func=_create_agent)

    c = sub.add_parser("check", help="run one monitor's check now (no queue)")
    c.add_argument("monitor_id", type=int)
    c.set_defaults(func=_check_once)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # one line per check is too noisy
    args = build_parser().parse_args(argv)
    result: int = args.func(args)
    return result


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())

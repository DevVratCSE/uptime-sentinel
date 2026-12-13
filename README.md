# uptime-sentinel

[![CI](https://github.com/DevVratCSE/uptime-sentinel/actions/workflows/ci.yml/badge.svg)](https://github.com/DevVratCSE/uptime-sentinel/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/python-3.11%20%7C%203.12%20%7C%203.13-blue)
![License](https://img.shields.io/badge/license-MIT-green)

A self-hosted uptime, SSL-expiry and server-health monitor with **SLOs, error budgets,
deduplicated alerts** and a **public status page**. Built with FastAPI, SQLAlchemy 2,
PostgreSQL, Redis and RQ.

## The problem

Small teams and side projects usually end up with one of two setups:

* a hosted uptime checker that pings URLs but knows nothing about the servers behind them, or
* a full Prometheus + Alertmanager + Grafana stack that takes real time to run well.

Between those, a few things often go missing:

* **"Is it down, or did one probe fail?"** One failed check should not page anyone.
* **Alert storms.** A service that stays down should send one alert, not one per check.
* **Certificates that expire quietly**, and disks that fill up at 3 a.m.
* **"How reliable are we, really?"** Uptime percentages without an SLO and an error budget
  do not tell you whether you can ship risky changes this week.

uptime-sentinel is a small, readable service that covers these: HTTP/TCP/DNS/SSL checks, a
stdlib-only server agent, an incident state machine with dedupe, four alert channels, SLO
maths, and a status page you can show to users.

## Features

| Area | What you get |
|---|---|
| Checks | **HTTP** (status, latency, optional body keyword), **TCP** connect, **DNS** (A/AAAA/CNAME/MX/NS/TXT, optional expected value), **SSL** days-to-expiry with a warning threshold |
| Scheduling | Per-monitor interval; scheduler claims due monitors with `FOR UPDATE SKIP LOCKED` (safe with several schedulers) and enqueues them to RQ |
| Incidents | Opens after **N** consecutive failures, resolves after **M** consecutive successes (both configurable); one open incident per dedupe key |
| Alerts | Telegram, Slack webhook, SMTP email, generic webhook (HMAC-SHA256 signed). One alert on open and one on resolve per channel, enforced by a unique constraint; failed sends are retried up to 5 times |
| Server agent | One Python file, standard library only. Load 1/5/15, memory, swap, disk and inode usage. systemd service + timer included |
| Agent thresholds | Disk, inodes, memory, swap and load per CPU, with hysteresis so values near the line do not flap; a heartbeat incident when an agent stops reporting |
| SLOs | Rolling 7 and 30-day availability, error budget remaining, burn rate (window and 1 h) per monitor |
| API | REST under `/api/v1`, OpenAPI docs at `/docs`, bearer-token auth for writes, per-agent tokens (stored as SHA-256 hashes) for ingest |
| Status page | Server-rendered Jinja2, no JavaScript, responsive, dark-mode aware. 90-day uptime bars, ongoing and recent incidents, SLO and budget per service |
| Ops | Alembic migrations, Docker image, docker-compose stack, Makefile, GitHub Actions CI (ruff, mypy strict, pytest on SQLite and PostgreSQL + Redis) |

## Architecture

```mermaid
flowchart LR
    subgraph Servers
        AG[sentinel_agent.py<br/>systemd timer]
    end

    subgraph uptime-sentinel
        API[FastAPI API<br/>+ status page]
        SCH[Scheduler<br/>claims due monitors]
        Q[(Redis / RQ queue)]
        W[RQ workers<br/>run checks]
        INC[Incident state machine<br/>N fails open, M passes resolve]
        DSP[Alert dispatcher<br/>one delivery per incident, channel, event]
        DB[(PostgreSQL)]
    end

    T[Targets: HTTP / TCP / DNS / TLS]
    CH[Telegram / Slack / Email / Webhook]
    U[Users and admins]

    AG -- POST metrics + agent token --> API
    U -- status page / REST --> API
    API <--> DB
    SCH -- SELECT ... FOR UPDATE SKIP LOCKED --> DB
    SCH -- enqueue check --> Q
    Q --> W
    W -- probe --> T
    W --> INC
    API -- threshold breach --> INC
    INC <--> DB
    INC -- opened / resolved event --> DSP
    DSP --> CH
    DSP <--> DB
```

**Flow of one check:** the scheduler wakes every few seconds, locks the monitors whose
`next_check_at` has passed, moves `next_check_at` forward, commits, and enqueues one job per
monitor. A worker runs the check (a pure function), stores a `CheckResult`, advances the
monitor's failure/success streak and, if that crosses a threshold, opens or resolves an
incident. Only these transitions produce alert events, and the dispatcher records each
delivery so a retried job never alerts twice.

### Code map

```
src/uptime_sentinel/
  checks/          pure check functions (http, tcp, dns, ssl) + run_check dispatcher
  incidents.py     next_state() pure state machine + DB application
  agents.py        agent tokens, thresholds with hysteresis
  alerts/          channel adapters + deduplicating dispatcher
  slo.py           availability, error budget, burn rate, daily buckets
  worker/          scheduler loop (claiming) and RQ job entry points
  api/             REST routes, schemas, auth deps, status page
  templates/ static/
agent/             sentinel_agent.py, systemd unit + timer, install.sh
migrations/        Alembic
```

## Quick start

### Option A: local, no Docker (SQLite, checks run inline)

```bash
make install            # uv venv .venv && uv pip install -e '.[dev]'
cp .env.example .env    # set SENTINEL_API_TOKEN
make seed-demo          # migrate + demo monitors + 90 days of SYNTHETIC history
make dev                # API + status page on http://localhost:8000
make scheduler          # in a second terminal: runs checks on schedule (inline mode)
```

Open <http://localhost:8000> for the status page and <http://localhost:8000/docs> for the API.

> The `--with-history` data written by `make seed-demo` is **synthetic** so the status page has
> something to draw. It is labelled `synthetic demo data` in the database. Do not quote it as
> real uptime.

### Option B: full stack with Docker

```bash
cp .env.example .env    # set SENTINEL_API_TOKEN
make up                 # postgres, redis, migrate (one-shot), api, scheduler, worker
make compose-seed       # optional demo data
docker compose up -d --scale worker=3   # more check throughput
make logs
```

### Install the agent on a Linux server

```bash
# On the uptime-sentinel host: register the server and copy the token (shown once)
curl -s -X POST http://localhost:8000/api/v1/agents \
  -H "Authorization: Bearer $SENTINEL_API_TOKEN" -H 'Content-Type: application/json' \
  -d '{"name": "web-1"}'

# On the server (needs only python3):
cd agent && sudo ./install.sh          # installs to /opt/sentinel-agent + systemd timer
sudoedit /etc/sentinel-agent.env       # SENTINEL_URL and SENTINEL_AGENT_TOKEN
sudo systemctl enable --now sentinel-agent.timer
python3 sentinel_agent.py --dry-run    # see exactly what would be sent
```

On macOS/BSD the agent still reports load and disk/inodes; memory and swap are sent as `null`
rather than guessed.

## Screenshots

![Public status page with one ongoing incident](docs/screenshots/status-page.png)

The public status page from a real run of the Docker Compose stack (Postgres, Redis, API,
scheduler, RQ worker) with five monitors: HTTP with a keyword check, DNS and certificate
checks against example.com, a TCP check of the stack's own Postgres, and an HTTP check of a
deliberately unresolvable host. That one failed three times in a row, so the incident opened
on its own. The bars are grey because the stack had only been running for a few minutes; there
is no synthetic history in this capture. (`make seed-demo` adds 90 days of synthetic history if
you want to see full bars.)

## API examples

```bash
TOKEN=your-api-token
BASE=http://localhost:8000/api/v1

# Create monitors
curl -s -X POST $BASE/monitors -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"name":"Website","type":"http","target":"https://example.com/","expected_status":200,
       "keyword":"Example Domain","interval_seconds":60,"slo_target":99.9}'

curl -s -X POST $BASE/monitors -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"name":"TLS cert","type":"ssl","target":"example.com:443","ssl_warn_days":21,"interval_seconds":3600}'

curl -s -X POST $BASE/monitors -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"name":"MX record","type":"dns","target":"example.com","dns_record_type":"MX"}'

# Change one, list results, see incidents
curl -s -X PATCH $BASE/monitors/1 -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"interval_seconds":30}'
curl -s "$BASE/monitors/1/results?limit=20"
curl -s "$BASE/incidents?status=open"

# SLO summary for every monitor
curl -s $BASE/slo

# Alert channels (secrets are redacted in responses)
curl -s -X POST $BASE/channels -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"name":"ops-slack","type":"slack","config":{"webhook_url":"https://hooks.slack.com/services/..."}}'
curl -s -X POST $BASE/channels -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"name":"pager-hook","type":"webhook","config":{"url":"https://hooks.example.com/sentinel","secret":"shared-secret"}}'

# Agent ingest (normally done by agent/sentinel_agent.py)
curl -s -X POST $BASE/ingest/metrics -H "Authorization: Bearer $AGENT_TOKEN" -H 'Content-Type: application/json' \
  -d '{"hostname":"web-1","load1":0.4,"load5":0.3,"load15":0.2,"cpu_count":2,
       "mem_used_pct":41.5,"swap_used_pct":0,"disk_used_pct":93.0,"inodes_used_pct":3.1}'
# -> {"agent_id":1,"metric_id":1,"incidents_opened":1,"incidents_resolved":0}
```

Example SLO response (shape, numbers from the test suite's fixture data):

```json
{
  "monitor_id": 1, "name": "Website", "target_pct": 99.9, "burn_rate_1h": null,
  "windows": [
    {"window_days": 7, "total_checks": 100, "good_checks": 90, "availability_pct": 90.0,
     "error_budget_remaining_pct": -9900.0, "burn_rate": 100.0, "allowed_downtime_minutes": 10.08}
  ]
}
```

Webhook receivers can verify `X-Sentinel-Signature: sha256=<hex>`, the HMAC-SHA256 of the raw
request body with the configured `secret`.

## SLOs, error budgets and burn rate

For each monitor you set an **SLO target**, for example 99.9%.

* **Availability** over a window = good checks / total checks in that window (7 and 30 days).
* **Error budget** = 1 - target. At 99.9% over 30 days that is 0.1%, or about **43.2 minutes**
  of allowed failure (`allowed_downtime_minutes` in the API).
* **Error budget remaining** = 1 - (1 - availability) / (1 - target).
  100% means untouched, 0% means used up, negative means overspent.
  Example: 99.95% availability against 99.9% leaves **50%** of the budget.
* **Burn rate** = (1 - availability) / (1 - target): how fast the budget is being spent compared
  with spending it evenly across the window. 1.0 uses it up exactly at the end of the window.
  The API also reports a **1-hour burn rate**; a 1-hour burn rate around 14.4 against a 30-day
  99.9% SLO is the common "page someone now" threshold from multi-window burn-rate alerting.

**Check-based vs time-based.** Availability here counts checks, not seconds. With a fixed
interval the two agree closely; they differ if you change a monitor's interval inside the
window, or if checks are missed (missed checks count as neither good nor bad). This keeps the
query a single indexed aggregate; see the roadmap for a time-weighted option.

## Design trade-offs

* **RQ over Celery or arq.** The checks are short, I/O-bound and synchronous (httpx, sockets,
  SQLAlchemy sessions), so RQ's model (one Redis, plain functions, a job per check) fits without
  extra moving parts. Celery brings broker abstraction, beat and a larger configuration
  surface this project does not need. arq is a good fit if the checks become async; one async
  worker could then run many probes at once instead of one per process. Scaling RQ means
  adding worker processes (`--scale worker=N`); for much larger monitor counts, async checks
  are the next step (see roadmap).
* **Own scheduler loop instead of cron or rq-scheduler.** Intervals are per monitor and live in
  the database, so the scheduler is a query: lock due rows (`SKIP LOCKED`), push
  `next_check_at` forward, commit, enqueue. Several scheduler replicas are safe on
  PostgreSQL. A check that is lost (worker crash) simply runs again at the next interval.
* **Pure functions at the core.** Checks take their I/O as injectable callables, and the
  incident logic is `next_state(state, ok) -> (state, transition)`. Most behaviour is unit
  tested without a network or a database.
* **Dedupe in two layers.** The state machine only emits events on transitions, and the
  `alert_deliveries` table (unique on incident, channel and event) makes delivery idempotent,
  so retries and duplicate jobs cannot double-alert. The cost is one small row per alert.
* **Check-based SLOs** (above): cheap and simple, slightly less accurate when intervals change.
* **Public reads by default.** The status page and read API are public so the page works
  without login; set `SENTINEL_PUBLIC_READ=false` to require the token on `/api/v1` reads. Agent
  incidents never appear on the public page because they can reveal internal hostnames.
* **Secrets for channels live in the database** (redacted in API responses). For stricter
  setups, encrypting the `config` column or reading secrets from the environment is on the
  roadmap.
* **SQLite for dev/tests, PostgreSQL in production.** Migrations and queries are written to
  work on both; `SKIP LOCKED` and UTC day bucketing are PostgreSQL behaviours covered by the
  integration tests in CI.

## Configuration

All settings are environment variables (or `.env`); see [`.env.example`](.env.example).
The main ones: `DATABASE_URL`, `REDIS_URL`, `SENTINEL_API_TOKEN`, `SENTINEL_QUEUE_MODE`
(`rq` or `inline`), `SENTINEL_FAILURES_TO_OPEN`, `SENTINEL_SUCCESSES_TO_RESOLVE`, the
`SENTINEL_AGENT_*_THRESHOLD` values, and `SENTINEL_SMTP_*` for email.

## Development

```bash
make check      # ruff + mypy (strict) + pytest
make cov        # coverage report
make migrate    # alembic upgrade head (DATABASE_URL, default SQLite)
```

Tests use SQLite in memory and mocks for every network call (httpx `MockTransport`, fake
sockets/resolvers/SMTP, fakeredis for RQ). Tests marked `integration` run against real
PostgreSQL and Redis when `TEST_DATABASE_URL` / `TEST_REDIS_URL` are set, which CI does.

```bash
TEST_DATABASE_URL=postgresql+psycopg://sentinel:sentinel@localhost:5432/sentinel_test \
TEST_REDIS_URL=redis://localhost:6379/1 .venv/bin/pytest
```

## Deploying on free or low-cost hosting

The stack needs four things: the API (web), the scheduler and a worker (always-on
processes), PostgreSQL and Redis. Free tiers change often, so check current limits before
relying on any of these.

* **Simplest: one small VM** (any provider's free or entry tier) running `docker compose up -d`
  behind Caddy or nginx for TLS. Everything above works unchanged.
* **Platform hosts** (for example Render, Railway, Fly.io or Koyeb): deploy the Docker image
  three times with different commands: `uvicorn ...` (web), `sentinel scheduler` and
  `sentinel worker` (background workers). Run `alembic upgrade head` as a release or pre-deploy
  command.
* **Managed PostgreSQL** with a free tier (for example Neon or Supabase) works via
  `DATABASE_URL=postgresql+psycopg://...`.
* **Managed Redis** (for example Upstash or the host's own key-value service): check that it
  supports the blocking list commands RQ uses before relying on it.
* **Caveat:** free web services that sleep when idle are fine for the status page but not for
  the scheduler. If only a sleeping web tier is available, run the scheduler with
  `SENTINEL_QUEUE_MODE=inline` on an always-on machine instead.

## Roadmap

* Time-weighted availability and maintenance windows excluded from SLOs
* Multi-window burn-rate alerts (for example 1 h and 6 h) as a separate alert type
* Async checks (httpx.AsyncClient / arq) for higher probe density per worker
* Per-monitor alert routing and escalation, plus a "test channel" endpoint
* Encrypted channel secrets and scoped API tokens
* Multi-region probes (agents that run checks and report results)
* Prometheus `/metrics` endpoint and a JSON feed / RSS for the status page
* Incident notes and manual incident creation from the API

## License

[MIT](LICENSE) © 2026 Dev Vrat

"""FastAPI application factory."""

from __future__ import annotations

import logging
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import text

from uptime_sentinel import __version__
from uptime_sentinel.api import routes, status_page
from uptime_sentinel.api.deps import SessionDep

DESCRIPTION = """
Self-hosted uptime, SSL-expiry and server-health monitoring with SLOs and error budgets.

* **Write endpoints** need `Authorization: Bearer <SENTINEL_API_TOKEN>`.
* **Agent ingest** (`POST /api/v1/ingest/metrics`) uses the per-agent token returned
  once by `POST /api/v1/agents`.
* Read endpoints are public unless `SENTINEL_PUBLIC_READ=false`.
"""


def create_app() -> FastAPI:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    app = FastAPI(
        title="uptime-sentinel",
        version=__version__,
        description=DESCRIPTION,
        license_info={"name": "MIT"},
    )
    static_dir = Path(__file__).resolve().parent.parent / "static"
    app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")
    app.include_router(routes.router)
    app.include_router(status_page.router)

    @app.get("/healthz", tags=["meta"])
    def healthz(session: SessionDep) -> JSONResponse:
        try:
            session.execute(text("SELECT 1"))
        except Exception as exc:  # pragma: no cover - only when the DB is down
            return JSONResponse({"status": "error", "database": str(exc)}, status_code=503)
        return JSONResponse({"status": "ok", "version": __version__})

    return app


app = create_app()

"""Alembic environment: uses the app's settings and metadata."""

from __future__ import annotations

from alembic import context

from uptime_sentinel import models  # noqa: F401  (register tables)
from uptime_sentinel.config import get_settings
from uptime_sentinel.db import Base, make_engine

config = context.config
target_metadata = Base.metadata


def _url() -> str:
    # `alembic -x url=...` wins, then DATABASE_URL / .env via settings.
    return context.get_x_argument(as_dictionary=True).get("url") or get_settings().database_url


def run_migrations_offline() -> None:
    context.configure(
        url=_url(),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        render_as_batch=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    engine = make_engine(_url())
    with engine.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            render_as_batch=connection.dialect.name == "sqlite",
        )
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()

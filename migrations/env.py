"""Alembic migration environment for Needlebox."""

from __future__ import annotations

from logging.config import fileConfig

from alembic import context

from app.config import load_settings
from app.db import build_sqlite_url, create_db_engine
from app.models import Base

config = context.config
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = Base.metadata


def _resolve_db_path() -> str:
    override = config.get_main_option("sqlalchemy.url")
    if override:
        return override
    settings = load_settings()
    return settings.database.path


def run_migrations_offline() -> None:
    url = config.get_main_option("sqlalchemy.url") or build_sqlite_url(load_settings().database.path)
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        render_as_batch=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    explicit_url = config.get_main_option("sqlalchemy.url")
    if explicit_url:
        from sqlalchemy import create_engine

        connectable = create_engine(explicit_url, future=True)
    else:
        connectable = create_db_engine(load_settings().database.path)

    with connectable.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            render_as_batch=True,
        )
        with context.begin_transaction():
            context.run_migrations()
    connectable.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()

"""Alembic migration environment for Needlebox (SQLite and PostgreSQL)."""

from __future__ import annotations

from logging.config import fileConfig

from alembic import context
from sqlalchemy import text

from app.config import load_settings
from app.db import (
    MIGRATION_LOCK_ID,
    create_db_engine,
    normalize_database_url,
)
from app.models import Base

config = context.config
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = Base.metadata


def _resolve_target() -> str:
    override = config.get_main_option("sqlalchemy.url")
    if override:
        return override
    return load_settings().database.effective_target


def run_migrations_offline() -> None:
    url = normalize_database_url(_resolve_target())
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        render_as_batch=url.startswith("sqlite"),
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    connectable = create_db_engine(_resolve_target())

    with connectable.connect() as connection:
        is_pg = connection.dialect.name == "postgresql"
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            render_as_batch=(connection.dialect.name == "sqlite"),
        )
        with context.begin_transaction():
            if is_pg:
                # Transaction-scoped advisory lock uses the single migration connection and
                # releases automatically when the migration transaction commits or rolls back.
                connection.execute(
                    text("SELECT pg_advisory_xact_lock(:lock_id)"),
                    {"lock_id": MIGRATION_LOCK_ID},
                )
            context.run_migrations()
    connectable.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()

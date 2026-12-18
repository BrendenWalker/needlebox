"""Tests for PostgreSQL URL normalization, secret safety, DDL parity, advisory locks, and live PG CI."""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.dialects import postgresql
from sqlalchemy.schema import CreateTable

from app.config import DatabaseConfig, clear_settings_cache, load_settings
from app.db import (
    MIGRATION_LOCK_ID,
    POLLER_LOCK_ID,
    advisory_lock,
    create_db_engine,
    create_session_factory,
    is_postgres_url,
    normalize_database_url,
)
from app.main import create_app
from app.models import Base, Listing, SearchProfile, UTCDateTime
from app.services.ingest import ingest_raw_email_bytes
from tests.conftest import FakeForwarder, build_raw_email, make_test_settings


def test_normalize_database_url_and_backend_detection() -> None:
    assert normalize_database_url(
        "postgres://user:pass@pg.internal:5432/needlebox?sslmode=require"
    ) == "postgresql+psycopg://user:pass@pg.internal:5432/needlebox?sslmode=require"
    assert normalize_database_url(
        "postgresql://user:pass@pg.internal:5432/needlebox"
    ) == "postgresql+psycopg://user:pass@pg.internal:5432/needlebox"
    assert normalize_database_url(
        "postgresql+psycopg://user:pass@pg.internal/needlebox"
    ) == "postgresql+psycopg://user:pass@pg.internal/needlebox"
    assert is_postgres_url("postgresql+psycopg://user:pass@host/db") is True
    assert is_postgres_url("./data/classifieds.db") is False
    assert normalize_database_url(":memory:") == "sqlite+pysqlite:///:memory:"

    with pytest.raises(ValueError, match="Unsupported database URL scheme"):
        normalize_database_url("mysql://user:pass@host/db")


def test_database_url_secret_file_loading_and_redaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clear_settings_cache()
    secret_file = tmp_path / "db_url.secret"
    secret_file.write_text(
        "postgresql://needlebox:super-secret-pg-pw@pg.cluster.local:5432/needlebox?sslmode=require\n",
        encoding="utf-8",
    )
    env_file = tmp_path / ".env"
    env_file.write_text("DATABASE_PATH=./data/ignored.db\n", encoding="utf-8")

    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("DATABASE_URL_FILE", str(secret_file))

    settings = load_settings(env_file, force_reload=True)
    assert settings.database.backend_name == "PostgreSQL"
    assert settings.database.effective_target.startswith("postgresql://needlebox:")
    # Credentials must never leak into standard repr().
    assert "super-secret-pg-pw" not in repr(settings)
    clear_settings_cache()


def test_all_models_compile_clean_postgresql_ddl_and_utcdatetime_binds_naive_utc() -> None:
    dialect = postgresql.dialect()
    for table in Base.metadata.sorted_tables:
        ddl = str(CreateTable(table).compile(dialect=dialect))
        assert f"CREATE TABLE {table.name}" in ddl

    decorator = UTCDateTime()
    pst = timezone(timedelta(hours=-8))
    aware_pst = datetime(2026, 12, 18, 10, 0, 0, tzinfo=pst)
    bound = decorator.process_bind_param(aware_pst, dialect)
    assert bound == datetime(2026, 12, 18, 18, 0, 0)
    assert bound.tzinfo is None

    loaded = decorator.process_result_value(bound, dialect)
    assert loaded == datetime(2026, 12, 18, 18, 0, 0, tzinfo=UTC)


def test_advisory_lock_is_transparent_noop_on_sqlite(tmp_db_path: str) -> None:
    engine = create_db_engine(tmp_db_path)
    try:
        with advisory_lock(engine, POLLER_LOCK_ID, blocking=False) as acquired:
            assert acquired is True
    finally:
        engine.dispose()


def test_live_postgresql_migrations_advisory_locks_and_end_to_end() -> None:
    """Runs automatically in CI against PostgreSQL 17 when TEST_POSTGRES_URL is set."""
    pg_url = os.environ.get("TEST_POSTGRES_URL", "").strip()
    if not pg_url:
        pytest.skip("TEST_POSTGRES_URL not set; skipping live PostgreSQL integration test.")

    alembic_cfg = Config("alembic.ini")
    alembic_cfg.set_main_option("sqlalchemy.url", pg_url)
    command.downgrade(alembic_cfg, "base")
    command.upgrade(alembic_cfg, "head")

    engine = create_db_engine(pg_url)
    try:
        # Verify non-blocking advisory lock coordinates cleanly across two connections.
        with advisory_lock(engine, POLLER_LOCK_ID, blocking=False) as first:
            assert first is True
            with advisory_lock(engine, POLLER_LOCK_ID, blocking=False) as second:
                assert second is False
        # Released cleanly after context exit.
        with advisory_lock(engine, MIGRATION_LOCK_ID, blocking=True) as third:
            assert third is True

        session_factory = create_session_factory(engine)
        settings = make_test_settings(":memory:")
        settings.database = DatabaseConfig(path="./data/unused.db", url=SecretStr(pg_url))

        raw = build_raw_email(
            sender="alerts@alerts.craigslist.org",
            subject="(1 new results) cargo",
            plain_body=(
                "2023 Enclosed Cargo Box 6x12 - $4,800 (Tacoma)\n"
                "https://seattle.craigslist.org/tac/tro/d/pg-cargo-box/9988776655.html\n"
            ),
        )
        with session_factory() as session:
            ingest_raw_email_bytes(
                session,
                raw_rfc822=raw,
                mailbox="INBOX",
                uidvalidity=1,
                imap_uid=1,
                settings=settings,
                forwarder=FakeForwarder(),
            )
            listing = session.execute(
                select(Listing).where(Listing.external_id == "9988776655")
            ).scalar_one()
            assert listing.asking_price == 4800
            assert listing.first_seen_at_utc.tzinfo == UTC
            session.add(
                SearchProfile(
                    name="PG Profile",
                    max_price=5000,
                    required_keywords_json='["cargo"]',
                )
            )
            session.commit()

        app = create_app(settings, start_poller=False, auto_create_tables=False)
        with TestClient(app) as client:
            health = client.get("/api/health")
            assert health.status_code == 200
            body = health.json()
            assert body["db_ok"] is True
            assert body["db_backend"] == "PostgreSQL"

            dash = client.get("/?tab=new&sort=price_drop")
            assert dash.status_code == 200
            assert "2023 Enclosed Cargo Box 6x12" in dash.text
    finally:
        engine.dispose()

"""Tests for Alembic database migrations and .env / Docker-secret configuration loading."""

from __future__ import annotations

from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import inspect

from app.config import clear_settings_cache, load_settings
from app.db import build_sqlite_url, create_db_engine


def test_alembic_upgrade_head_creates_all_phase1_tables(tmp_path: Path) -> None:
    db_file = tmp_path / "alembic_test.db"
    alembic_cfg = Config("alembic.ini")
    alembic_cfg.set_main_option("sqlalchemy.url", build_sqlite_url(str(db_file)))

    command.upgrade(alembic_cfg, "head")

    engine = create_db_engine(str(db_file))
    tables = set(inspect(engine).get_table_names())
    engine.dispose()

    expected = {
        "email_messages",
        "search_sources",
        "listings",
        "listing_observations",
        "listing_notes",
        "review_events",
        "forwarding_events",
        "processing_errors",
        "poll_runs",
        "alembic_version",
    }
    assert expected.issubset(tables)


def test_config_loads_dotenv_caches_in_memory_and_reads_docker_secret_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clear_settings_cache()
    env_file = tmp_path / ".env"
    env_file.write_text(
        "APP_TIMEZONE=America/Los_Angeles\n"
        "APP_LOG_LEVEL=DEBUG\n"
        "IMAP_HOST=imap.fastmail.com\n"
        "IMAP_USERNAME=cl-monitor@example.com\n"
        "DELETE_SOURCE_MESSAGES=false\n"
        "FORWARDING_DESTINATION=owner@example.com\n",
        encoding="utf-8",
    )
    pw_file = tmp_path / "imap_pw.secret"
    pw_file.write_text("super-secret-app-pw\n", encoding="utf-8")

    for var in ("IMAP_HOST", "IMAP_USERNAME", "IMAP_PASSWORD", "DELETE_SOURCE_MESSAGES"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("IMAP_PASSWORD_FILE", str(pw_file))

    settings = load_settings(env_file, force_reload=True)
    assert settings.is_imap_configured() is True
    assert settings.email.imap_host == "imap.fastmail.com"
    assert settings.secrets.imap_password.get_secret_value() == "super-secret-app-pw"
    assert settings.email.retention.delete_source_messages is False
    assert settings.email.forwarding.destination == "owner@example.com"
    # Secret value must never leak into standard string representation.
    assert "super-secret-app-pw" not in repr(settings)

    # Subsequent calls return the exact cached instance without re-reading disk/env.
    assert load_settings(env_file) is settings
    clear_settings_cache()


def test_config_rejects_invalid_timezone_and_missing_auth_creds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clear_settings_cache()
    for var in ("APP_TIMEZONE", "WEB_REQUIRE_AUTH", "WEB_AUTH_USERNAME", "WEB_AUTH_PASSWORD"):
        monkeypatch.delenv(var, raising=False)

    bad_tz = tmp_path / "bad_tz.env"
    bad_tz.write_text("APP_TIMEZONE=Mars/Olympus_Mons\n", encoding="utf-8")
    with pytest.raises(Exception):
        load_settings(bad_tz, force_reload=True)

    bad_auth = tmp_path / "bad_auth.env"
    bad_auth.write_text("WEB_REQUIRE_AUTH=true\n", encoding="utf-8")
    with pytest.raises(ValueError, match="WEB_REQUIRE_AUTH"):
        load_settings(bad_auth, force_reload=True)
    clear_settings_cache()

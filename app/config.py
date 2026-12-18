"""Application configuration loaded once from .env, environment variables, and Docker secrets."""

from __future__ import annotations

import os
import secrets
from functools import lru_cache
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import dotenv_values
from pydantic import BaseModel, Field, SecretStr, field_validator


def _resolve_raw_value(
    key: str,
    dotenv_map: dict[str, str | None],
    default: str | None = None,
) -> str | None:
    """Resolve config value with precedence: OS env > <KEY>_FILE secret > .env file > default."""
    direct = os.environ.get(key)
    if direct is not None and direct != "":
        return direct

    secret_file = os.environ.get(f"{key}_FILE") or dotenv_map.get(f"{key}_FILE")
    if secret_file:
        path = Path(secret_file)
        if path.is_file():
            return path.read_text(encoding="utf-8").strip()

    from_dotenv = dotenv_map.get(key)
    if from_dotenv is not None and from_dotenv != "":
        return from_dotenv

    return default


def _read_str(key: str, dotenv_map: dict[str, str | None], default: str = "") -> str:
    val = _resolve_raw_value(key, dotenv_map, default)
    return default if val is None else val.strip()


def _read_int(key: str, dotenv_map: dict[str, str | None], default: int) -> int:
    val = _resolve_raw_value(key, dotenv_map)
    if val is None or val.strip() == "":
        return default
    return int(val.strip())


def _read_bool(key: str, dotenv_map: dict[str, str | None], default: bool) -> bool:
    val = _resolve_raw_value(key, dotenv_map)
    if val is None or val.strip() == "":
        return default
    lowered = val.strip().lower()
    if lowered in {"1", "true", "yes", "on"}:
        return True
    if lowered in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"Invalid boolean value for {key}: {val!r}")


class ApplicationConfig(BaseModel):
    timezone: str = "America/Los_Angeles"
    log_level: str = "INFO"

    @field_validator("timezone")
    @classmethod
    def _validate_timezone(cls, value: str) -> str:
        ZoneInfo(value)
        return value

    @field_validator("log_level")
    @classmethod
    def _validate_log_level(cls, value: str) -> str:
        upper = value.upper()
        if upper not in {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}:
            raise ValueError(f"Unsupported log_level: {value}")
        return upper

    @property
    def tzinfo(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)


class WebConfig(BaseModel):
    host: str = "0.0.0.0"
    port: int = Field(default=8080, ge=1, le=65535)
    require_auth: bool = False


class DatabaseConfig(BaseModel):
    path: str = "./data/classifieds.db"
    url: SecretStr = SecretStr("")

    @property
    def effective_target(self) -> str:
        """Return DATABASE_URL when configured, otherwise the SQLite DATABASE_PATH."""
        raw_url = self.url.get_secret_value().strip()
        return raw_url if raw_url else self.path

    @property
    def backend_name(self) -> str:
        target = self.effective_target.lower()
        if target.startswith(("postgres://", "postgresql://", "postgresql+")):
            return "PostgreSQL"
        return "SQLite"


class ForwardingConfig(BaseModel):
    enabled: bool = True
    smtp_host: str = ""
    smtp_port: int = Field(default=587, ge=1, le=65535)
    smtp_starttls: bool = True
    smtp_ssl: bool = False
    from_address: str = ""
    destination: str = ""
    attach_rfc822: bool = False


class RetentionConfig(BaseModel):
    preserve_original_messages: bool = True
    delete_source_messages: bool = False


class EmailConfig(BaseModel):
    provider: str = "imap"
    imap_host: str = ""
    imap_port: int = Field(default=993, ge=1, le=65535)
    imap_tls: bool = True
    mailbox: str = "INBOX"
    polling_interval_seconds: int = Field(default=300, ge=30, le=86400)
    max_message_bytes: int = Field(default=10 * 1024 * 1024, ge=1024, le=100 * 1024 * 1024)
    forwarding: ForwardingConfig = Field(default_factory=ForwardingConfig)
    retention: RetentionConfig = Field(default_factory=RetentionConfig)


class ListingsConfig(BaseModel):
    resurface_rejected_on_price_reduction: bool = False
    stale_after_days: int = Field(default=30, ge=1, le=3650)
    automatic_page_retrieval: bool = False


class SecretsConfig(BaseModel):
    imap_username: str = ""
    imap_password: SecretStr = SecretStr("")
    smtp_username: str = ""
    smtp_password: SecretStr = SecretStr("")
    csrf_secret: SecretStr = Field(default_factory=lambda: SecretStr(secrets.token_hex(32)))
    web_auth_username: str = ""
    web_auth_password: SecretStr = SecretStr("")


class Settings(BaseModel):
    application: ApplicationConfig = Field(default_factory=ApplicationConfig)
    web: WebConfig = Field(default_factory=WebConfig)
    database: DatabaseConfig = Field(default_factory=DatabaseConfig)
    email: EmailConfig = Field(default_factory=EmailConfig)
    listings: ListingsConfig = Field(default_factory=ListingsConfig)
    secrets: SecretsConfig = Field(default_factory=SecretsConfig)

    def is_imap_configured(self) -> bool:
        return bool(
            self.email.imap_host.strip()
            and self.secrets.imap_username.strip()
            and self.secrets.imap_password.get_secret_value()
        )

    def is_forwarding_ready(self) -> bool:
        fwd = self.email.forwarding
        return bool(
            fwd.enabled
            and fwd.smtp_host.strip()
            and fwd.destination.strip()
            and self.effective_smtp_username
            and self.effective_smtp_password
        )

    @property
    def effective_smtp_username(self) -> str:
        return self.secrets.smtp_username.strip() or self.secrets.imap_username.strip()

    @property
    def effective_smtp_password(self) -> str:
        return (
            self.secrets.smtp_password.get_secret_value()
            or self.secrets.imap_password.get_secret_value()
        )

    @property
    def effective_from_address(self) -> str:
        return (
            self.email.forwarding.from_address.strip()
            or self.effective_smtp_username
        )


@lru_cache(maxsize=4)
def _load_settings_cached(resolved_env_file: str) -> Settings:
    env_path = Path(resolved_env_file)
    dotenv_map: dict[str, str | None] = (
        dict(dotenv_values(env_path)) if env_path.is_file() else {}
    )

    # Support NEEDLEBOX_DB_PATH as a convenient CLI override for DATABASE_PATH.
    db_path = (
        os.environ.get("NEEDLEBOX_DB_PATH")
        or _read_str("DATABASE_PATH", dotenv_map, "./data/classifieds.db")
    )
    db_url = _read_str("DATABASE_URL", dotenv_map, "")

    csrf_raw = _read_str("CSRF_SECRET", dotenv_map, "")
    settings = Settings(
        application=ApplicationConfig(
            timezone=_read_str("APP_TIMEZONE", dotenv_map, "America/Los_Angeles"),
            log_level=_read_str("APP_LOG_LEVEL", dotenv_map, "INFO"),
        ),
        web=WebConfig(
            host=_read_str("WEB_HOST", dotenv_map, "0.0.0.0"),
            port=_read_int("WEB_PORT", dotenv_map, 8080),
            require_auth=_read_bool("WEB_REQUIRE_AUTH", dotenv_map, False),
        ),
        database=DatabaseConfig(path=db_path, url=SecretStr(db_url)),
        email=EmailConfig(
            provider=_read_str("EMAIL_PROVIDER", dotenv_map, "imap"),
            imap_host=_read_str("IMAP_HOST", dotenv_map, ""),
            imap_port=_read_int("IMAP_PORT", dotenv_map, 993),
            imap_tls=_read_bool("IMAP_TLS", dotenv_map, True),
            mailbox=_read_str("IMAP_MAILBOX", dotenv_map, "INBOX"),
            polling_interval_seconds=_read_int("POLLING_INTERVAL_SECONDS", dotenv_map, 300),
            max_message_bytes=_read_int("MAX_MESSAGE_BYTES", dotenv_map, 10 * 1024 * 1024),
            forwarding=ForwardingConfig(
                enabled=_read_bool("FORWARDING_ENABLED", dotenv_map, True),
                smtp_host=_read_str("SMTP_HOST", dotenv_map, ""),
                smtp_port=_read_int("SMTP_PORT", dotenv_map, 587),
                smtp_starttls=_read_bool("SMTP_STARTTLS", dotenv_map, True),
                smtp_ssl=_read_bool("SMTP_SSL", dotenv_map, False),
                from_address=_read_str("FORWARDING_FROM_ADDRESS", dotenv_map, ""),
                destination=_read_str("FORWARDING_DESTINATION", dotenv_map, ""),
                attach_rfc822=_read_bool("FORWARDING_ATTACH_RFC822", dotenv_map, False),
            ),
            retention=RetentionConfig(
                preserve_original_messages=_read_bool("PRESERVE_ORIGINAL_MESSAGES", dotenv_map, True),
                delete_source_messages=_read_bool("DELETE_SOURCE_MESSAGES", dotenv_map, False),
            ),
        ),
        listings=ListingsConfig(
            resurface_rejected_on_price_reduction=_read_bool(
                "RESURFACE_REJECTED_ON_PRICE_REDUCTION", dotenv_map, False
            ),
            stale_after_days=_read_int("STALE_AFTER_DAYS", dotenv_map, 30),
            automatic_page_retrieval=_read_bool("AUTOMATIC_PAGE_RETRIEVAL", dotenv_map, False),
        ),
        secrets=SecretsConfig(
            imap_username=_read_str("IMAP_USERNAME", dotenv_map, ""),
            imap_password=SecretStr(_read_str("IMAP_PASSWORD", dotenv_map, "")),
            smtp_username=_read_str("SMTP_USERNAME", dotenv_map, ""),
            smtp_password=SecretStr(_read_str("SMTP_PASSWORD", dotenv_map, "")),
            csrf_secret=SecretStr(csrf_raw) if csrf_raw else SecretStr(secrets.token_hex(32)),
            web_auth_username=_read_str("WEB_AUTH_USERNAME", dotenv_map, ""),
            web_auth_password=SecretStr(_read_str("WEB_AUTH_PASSWORD", dotenv_map, "")),
        ),
    )

    if settings.web.require_auth and (
        not settings.secrets.web_auth_username
        or not settings.secrets.web_auth_password.get_secret_value()
    ):
        raise ValueError(
            "WEB_REQUIRE_AUTH is true, but WEB_AUTH_USERNAME and WEB_AUTH_PASSWORD are not set."
        )

    return settings


def clear_settings_cache() -> None:
    """Clear the in-memory settings cache (primarily for tests)."""
    _load_settings_cached.cache_clear()


def load_settings(
    env_file: str | Path | None = None,
    *,
    force_reload: bool = False,
) -> Settings:
    """Load settings from .env + OS environment + Docker secrets, cached in memory."""
    if force_reload:
        clear_settings_cache()
    target = str(env_file or os.environ.get("NEEDLEBOX_ENV_FILE", ".env"))
    return _load_settings_cached(target)

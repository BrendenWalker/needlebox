"""SQLAlchemy database engine configuration for SQLite and remote PostgreSQL."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from sqlalchemy import Engine, create_engine, event, text
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

# Stable 64-bit PostgreSQL advisory lock keys for cluster/Swarm coordination.
MIGRATION_LOCK_ID = 49123001
POLLER_LOCK_ID = 49123002
PAGE_FETCH_LOCK_ID = 49123003


def build_sqlite_url(db_path: str) -> str:
    if db_path == ":memory:":
        return "sqlite+pysqlite:///:memory:"
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    return f"sqlite+pysqlite:///{path.resolve()}"


def is_postgres_url(url_or_target: str) -> bool:
    lower = url_or_target.strip().lower()
    return lower.startswith(("postgres://", "postgresql://", "postgresql+"))


def normalize_database_url(target: str) -> str:
    """Normalize a SQLite path or SQLAlchemy/libpq database URL into a SQLAlchemy URL."""
    cleaned = target.strip()
    if not cleaned:
        raise ValueError("Database target cannot be empty.")

    lower = cleaned.lower()
    if lower.startswith("postgres://"):
        return "postgresql+psycopg://" + cleaned[len("postgres://") :]
    if lower.startswith("postgresql://"):
        return "postgresql+psycopg://" + cleaned[len("postgresql://") :]
    if lower.startswith("postgresql+"):
        return cleaned
    if lower.startswith("sqlite://") or lower.startswith("sqlite+"):
        return cleaned
    if "://" in cleaned:
        scheme = cleaned.split("://", 1)[0]
        raise ValueError(
            f"Unsupported database URL scheme '{scheme}'. Use postgresql:// or a SQLite file path."
        )
    return build_sqlite_url(cleaned)


def _configure_sqlite_pragmas(dbapi_connection: Any, _connection_record: Any) -> None:
    cursor = dbapi_connection.cursor()
    try:
        # WAL allows concurrent web reads while the single ingestion worker writes.
        cursor.execute("PRAGMA journal_mode=WAL;")
        cursor.execute("PRAGMA foreign_keys=ON;")
        cursor.execute("PRAGMA busy_timeout=5000;")
        # FULL ensures raw RFC822 commits are durable on disk before any IMAP delete+expunge.
        cursor.execute("PRAGMA synchronous=FULL;")
    finally:
        cursor.close()


def create_db_engine(target: str) -> Engine:
    """Create a SQLAlchemy Engine for either a local SQLite file or remote PostgreSQL server."""
    url = normalize_database_url(target)

    if is_postgres_url(url):
        return create_engine(
            url,
            future=True,
            pool_pre_ping=True,
            pool_size=5,
            max_overflow=10,
            pool_recycle=1800,
            connect_args={"connect_timeout": 10},
        )

    kwargs: dict[str, Any] = {
        "future": True,
        "connect_args": {"check_same_thread": False},
    }
    if target.strip() == ":memory:" or url.endswith("/:memory:"):
        kwargs["poolclass"] = StaticPool
    engine = create_engine(url, **kwargs)
    event.listen(engine, "connect", _configure_sqlite_pragmas)
    return engine


def create_session_factory(engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


@contextmanager
def advisory_lock(engine: Engine, lock_id: int, *, blocking: bool = False) -> Iterator[bool]:
    """Coordinate migrations and background workers across PostgreSQL replicas.

    - On SQLite, immediately yields True (single-node local DB).
    - On PostgreSQL, acquires a session-level advisory lock on a dedicated AUTOCOMMIT
      connection so the lock connection never sits idle-in-transaction.
    """
    if engine.dialect.name != "postgresql":
        yield True
        return

    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
        if blocking:
            conn.execute(text("SELECT pg_advisory_lock(:lock_id)"), {"lock_id": lock_id})
            acquired = True
        else:
            acquired = bool(
                conn.execute(
                    text("SELECT pg_try_advisory_lock(:lock_id)"), {"lock_id": lock_id}
                ).scalar()
            )
        try:
            yield acquired
        finally:
            if acquired:
                conn.execute(text("SELECT pg_advisory_unlock(:lock_id)"), {"lock_id": lock_id})

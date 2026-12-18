"""CLI helpers for testing/analysis against a live inbox, fixture export, and offline reprocessing."""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

from sqlalchemy import func, select

from app.config import load_settings
from app.db import create_db_engine, create_session_factory
from app.models import (
    Base,
    DuplicateLinkStatus,
    EmailMessage,
    EmailProcessingState,
    ListingDuplicateLink,
)
from app.services.ingest import poll_mailbox, reprocess_email
from app.services.intelligence import scan_all_possible_duplicates
from app.services.page_fetcher import fetch_pending_listing_pages

_EMAIL_ADDR_RE = re.compile(rb"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")


def _redact_email_bytes(raw: bytes) -> bytes:
    """Replace non-Craigslist email addresses in exported fixtures to minimize PII exposure."""

    def _replace(match: re.Match[bytes]) -> bytes:
        addr = match.group(0)
        if addr.lower().endswith(b"craigslist.org"):
            return addr
        return b"redacted@example.com"

    return _EMAIL_ADDR_RE.sub(_replace, raw)


def _cmd_poll_once(env_file: str | None) -> int:
    settings = load_settings(env_file)
    if not settings.is_imap_configured():
        print(
            "ERROR: IMAP is not configured. Set IMAP_HOST, IMAP_USERNAME, and "
            "IMAP_PASSWORD in .env.",
            file=sys.stderr,
        )
        return 1

    mode_label = (
        "PRODUCTION (delete-after-persist ENABLED)"
        if settings.email.retention.delete_source_messages
        else "TESTING/ANALYSIS (read-only; leaving all messages on server)"
    )
    print(f"Polling {settings.email.imap_host}:{settings.email.imap_port} [{settings.email.mailbox}]")
    print(f"Retention mode: {mode_label}")

    engine = create_db_engine(settings.database.effective_target)
    Base.metadata.create_all(engine)
    session_factory = create_session_factory(engine)
    run = poll_mailbox(session_factory, settings=settings)

    print(
        f"Poll status={run.status} fetched={run.messages_fetched} "
        f"new_listings={run.listings_discovered} duplicates={run.duplicates_observed} "
        f"non_search={run.non_search_received}"
    )
    if run.error_message:
        print(f"Error: {run.error_message}", file=sys.stderr)
        return 1
    return 0


def _cmd_dump_fixtures(config_path: str | None, out_dir: str, limit: int, redact: bool) -> int:
    settings = load_settings(config_path)
    engine = create_db_engine(settings.database.effective_target)
    session_factory = create_session_factory(engine)

    target = Path(out_dir)
    target.mkdir(parents=True, exist_ok=True)

    written = 0
    with session_factory() as session:
        rows = (
            session.execute(
                select(EmailMessage)
                .where(EmailMessage.raw_rfc822.is_not(None))
                .order_by(EmailMessage.received_at_utc.desc())
                .limit(limit)
            )
            .scalars()
            .all()
        )
        for row in rows:
            assert row.raw_rfc822 is not None
            payload = _redact_email_bytes(row.raw_rfc822) if redact else row.raw_rfc822
            out_file = target / f"email_{row.id:04d}_{row.classification}.eml"
            out_file.write_bytes(payload)
            written += 1

    print(f"Exported {written} email fixture(s) to {target} (redacted={redact})")
    return 0


def _cmd_reprocess(config_path: str | None, email_id: int | None, failed_only: bool) -> int:
    settings = load_settings(config_path)
    engine = create_db_engine(settings.database.effective_target)
    session_factory = create_session_factory(engine)

    with session_factory() as session:
        if email_id is not None:
            ids = [email_id]
        else:
            stmt = select(EmailMessage.id).order_by(EmailMessage.id.asc())
            if failed_only:
                stmt = stmt.where(
                    EmailMessage.processing_state.in_(
                        [
                            EmailProcessingState.PARSE_FAILED.value,
                            EmailProcessingState.REQUIRES_REVIEW.value,
                        ]
                    )
                )
            ids = list(session.execute(stmt).scalars().all())

        total_new = 0
        total_dup = 0
        for eid in ids:
            stats = reprocess_email(session, email_id=eid, settings=settings)
            total_new += stats.listings_discovered
            total_dup += stats.duplicates_observed

    print(f"Reprocessed {len(ids)} email(s): new_listings={total_new} duplicates={total_dup}")
    return 0


def _cmd_scan_duplicates(config_path: str | None) -> int:
    settings = load_settings(config_path)
    engine = create_db_engine(settings.database.effective_target)
    session_factory = create_session_factory(engine)
    with session_factory() as session:
        created = scan_all_possible_duplicates(session)
        session.commit()
        active_total = (
            session.execute(
                select(func.count(ListingDuplicateLink.id)).where(
                    ListingDuplicateLink.status != DuplicateLinkStatus.DISMISSED.value
                )
            ).scalar()
            or 0
        )
    print(
        f"Repost scan complete: {created} new candidate link(s) created "
        f"({active_total} active candidate/confirmed link(s) total)."
    )
    return 0


def _cmd_fetch_pages(config_path: str | None, limit: int) -> int:
    settings = load_settings(config_path)
    engine = create_db_engine(settings.database.effective_target)
    session_factory = create_session_factory(engine)
    stats = fetch_pending_listing_pages(session_factory, max_pages=max(1, limit))
    print(
        f"Page fetch complete: attempted={stats.attempted} fetched={stats.fetched} "
        f"expired={stats.expired} blocked={stats.blocked} failed={stats.failed} "
        f"circuit_broken={stats.circuit_broken}"
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.cli", description="Needlebox CLI")
    parser.add_argument("--env-file", default=None, help="Path to .env file (defaults to .env)")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("poll-once", help="Poll the configured IMAP mailbox once and exit")

    dump = sub.add_parser(
        "dump-fixtures",
        help="Export stored emails as .eml fixtures for parser inspection/testing",
    )
    dump.add_argument("--out", default="tests/fixtures/captured", help="Output directory")
    dump.add_argument("--limit", type=int, default=25, help="Maximum emails to export")
    dump.add_argument(
        "--no-redact",
        action="store_true",
        help="Disable email address redaction (keep output out of git!)",
    )

    reproc = sub.add_parser("reprocess", help="Reprocess stored raw emails offline")
    reproc.add_argument("--email-id", type=int, default=None, help="Single EmailMessage ID")
    reproc.add_argument(
        "--failed-only",
        action="store_true",
        help="Only reprocess parse_failed / requires_review emails",
    )

    sub.add_parser(
        "scan-duplicates",
        help="Scan existing listings for possible reposts across different Craigslist posting IDs",
    )

    fetch = sub.add_parser(
        "fetch-pages",
        help="Retrieve pending Craigslist listing page descriptions politely (bounded batch)",
    )
    fetch.add_argument("--limit", type=int, default=10, help="Maximum listing pages to fetch")

    args = parser.parse_args(argv)
    if args.command == "poll-once":
        return _cmd_poll_once(args.env_file)
    if args.command == "dump-fixtures":
        return _cmd_dump_fixtures(args.env_file, args.out, args.limit, redact=not args.no_redact)
    if args.command == "reprocess":
        return _cmd_reprocess(args.env_file, args.email_id, args.failed_only)
    if args.command == "scan-duplicates":
        return _cmd_scan_duplicates(args.env_file)
    if args.command == "fetch-pages":
        return _cmd_fetch_pages(args.env_file, args.limit)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())

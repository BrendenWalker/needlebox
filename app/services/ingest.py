"""Email ingestion, classification, deduplication, forwarding, and reprocessing orchestration."""

from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from email import policy
from email.message import EmailMessage as StdEmailMessage
from email.parser import BytesParser
from email.utils import parsedate_to_datetime

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings
from app.email_ingest.classifier import classify_email
from app.email_ingest.forwarder import SmtpForwarder, is_forwarding_loop
from app.email_ingest.imap_client import ImapMailboxClient
from app.email_ingest.interfaces import (
    EmailIngestError,
    ForwardingError,
    MailboxClient,
    MailForwarder,
    MessageTooLargeError,
)
from app.models import (
    EmailClassification,
    EmailMessage,
    EmailProcessingState,
    ForwardingEvent,
    Listing,
    ListingAvailabilityStatus,
    ListingObservation,
    ListingReviewStatus,
    PollRun,
    ProcessingError,
    SearchSource,
    utc_now,
)
from app.parsing.base import NotificationParser, ParsedListing
from app.parsing.craigslist import CraigslistNotificationParser
from app.services.intelligence import detect_duplicates_for_listing, reconcile_listing_prices
from app.services.sanitize import sanitize_attachment_name, sanitize_email_html

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class DecodedEmailParts:
    msg: StdEmailMessage
    from_address: str
    to_address: str
    subject: str
    message_id_header: str | None
    received_at_utc: datetime
    plain_text: str | None
    raw_html: str | None
    sanitized_html: str | None
    attachments: list[dict[str, object]]


def decode_rfc822(raw_rfc822: bytes) -> DecodedEmailParts:
    """Parse raw RFC822 bytes into decoded headers, text, sanitized HTML, and attachment metadata."""
    msg = BytesParser(policy=policy.default).parsebytes(raw_rfc822)

    from_address = str(msg.get("From") or "").strip()[:512]
    to_address = str(msg.get("To") or "").strip()[:512]
    subject = str(msg.get("Subject") or "").strip()[:1024]
    message_id_header = str(msg.get("Message-ID") or "").strip()[:512] or None

    received_at = utc_now()
    date_header = msg.get("Date")
    if date_header:
        try:
            parsed_dt = parsedate_to_datetime(str(date_header))
            if parsed_dt is not None:
                if parsed_dt.tzinfo is None:
                    received_at = parsed_dt.replace(tzinfo=UTC)
                else:
                    received_at = parsed_dt.astimezone(UTC)
        except (TypeError, ValueError, IndexError):
            pass

    plain_parts: list[str] = []
    html_parts: list[str] = []
    attachments: list[dict[str, object]] = []

    if msg.is_multipart():
        for part in msg.walk():
            if part.is_multipart():
                continue
            disposition = (part.get_content_disposition() or "").lower()
            content_type = (part.get_content_type() or "application/octet-stream").lower()
            filename = part.get_filename()

            if disposition == "attachment" or filename:
                payload = part.get_payload(decode=True) or b""
                attachments.append(
                    {
                        "filename": sanitize_attachment_name(filename),
                        "content_type": content_type,
                        "size_bytes": len(payload),
                    }
                )
                continue

            text_content = _safe_part_text(part)
            if content_type == "text/plain" and text_content:
                plain_parts.append(text_content)
            elif content_type == "text/html" and text_content:
                html_parts.append(text_content)
    else:
        content_type = (msg.get_content_type() or "text/plain").lower()
        text_content = _safe_part_text(msg)
        if content_type == "text/html" and text_content:
            html_parts.append(text_content)
        elif text_content:
            plain_parts.append(text_content)

    plain_text = "\n\n".join(plain_parts).strip() or None
    raw_html = "\n".join(html_parts).strip() or None
    sanitized_html = sanitize_email_html(raw_html) if raw_html else None

    return DecodedEmailParts(
        msg=msg,
        from_address=from_address,
        to_address=to_address,
        subject=subject,
        message_id_header=message_id_header,
        received_at_utc=received_at,
        plain_text=plain_text,
        raw_html=raw_html,
        sanitized_html=sanitized_html,
        attachments=attachments,
    )


def _safe_part_text(part: StdEmailMessage) -> str:
    try:
        content = part.get_content()
        if isinstance(content, str):
            return content
        if isinstance(content, bytes):
            charset = part.get_content_charset() or "utf-8"
            return content.decode(charset, errors="replace")
    except Exception:
        payload = part.get_payload(decode=True)
        if isinstance(payload, bytes):
            charset = part.get_content_charset() or "utf-8"
            return payload.decode(charset, errors="replace")
    return ""


def _record_error(
    session: Session,
    *,
    email_message_id: int | None,
    stage: str,
    exc: Exception | str,
) -> None:
    if isinstance(exc, Exception):
        error_type = type(exc).__name__
        error_message = str(exc)
    else:
        error_type = "ProcessingError"
        error_message = exc
    session.add(
        ProcessingError(
            email_message_id=email_message_id,
            stage=stage,
            error_type=error_type[:128],
            error_message=error_message[:2000],
            created_at_utc=utc_now(),
        )
    )


def _get_or_create_search_source(
    session: Session,
    *,
    name: str | None,
    region: str | None,
    seen_at: datetime,
) -> SearchSource | None:
    if not name:
        return None
    norm_region = (region or "unknown").lower()
    existing = session.execute(
        select(SearchSource).where(
            SearchSource.name == name,
            SearchSource.region == norm_region,
        )
    ).scalar_one_or_none()
    if existing is not None:
        if seen_at > existing.last_seen_at_utc:
            existing.last_seen_at_utc = seen_at
        return existing

    source = SearchSource(
        name=name[:255],
        region=norm_region[:128],
        last_seen_at_utc=seen_at,
        created_at_utc=utc_now(),
    )
    session.add(source)
    session.flush()
    return source


def _upsert_listing_and_observation(
    session: Session,
    *,
    parsed: ParsedListing,
    email_row: EmailMessage,
    search_source: SearchSource | None,
) -> tuple[bool, bool]:
    """Upsert a listing idempotently without ever resetting user review_status.

    Returns (is_new_listing, is_duplicate_observation).
    """
    existing: Listing | None = None
    if parsed.external_id:
        existing = session.execute(
            select(Listing).where(Listing.external_id == parsed.external_id)
        ).scalar_one_or_none()
    if existing is None:
        existing = session.execute(
            select(Listing).where(Listing.canonical_url == parsed.canonical_url)
        ).scalar_one_or_none()

    observed_at = email_row.received_at_utc
    is_new_listing = False

    if existing is None:
        is_new_listing = True
        listing = Listing(
            external_id=parsed.external_id,
            canonical_url=parsed.canonical_url,
            title=parsed.title,
            asking_price=parsed.asking_price,
            original_asking_price=parsed.asking_price,
            location=parsed.location,
            region=parsed.region,
            seller_type=parsed.seller_type,
            excerpt=parsed.excerpt,
            posting_date_utc=parsed.posting_date_utc,
            review_status=ListingReviewStatus.NEW.value,
            availability_status=ListingAvailabilityStatus.UNKNOWN.value,
            first_seen_at_utc=observed_at,
            last_seen_at_utc=observed_at,
            created_at_utc=utc_now(),
            updated_at_utc=utc_now(),
        )
        session.add(listing)
        session.flush()
    else:
        listing = existing
        if observed_at > listing.last_seen_at_utc:
            listing.last_seen_at_utc = observed_at
        if observed_at < listing.first_seen_at_utc:
            listing.first_seen_at_utc = observed_at
        if parsed.external_id and not listing.external_id:
            listing.external_id = parsed.external_id
        if parsed.asking_price is not None:
            listing.asking_price = parsed.asking_price
            if listing.original_asking_price is None:
                listing.original_asking_price = parsed.asking_price
        if parsed.location and not listing.location:
            listing.location = parsed.location
        if parsed.region and not listing.region:
            listing.region = parsed.region
        if parsed.seller_type and not listing.seller_type:
            listing.seller_type = parsed.seller_type
        if parsed.excerpt and not listing.excerpt:
            listing.excerpt = parsed.excerpt
        # Deliberately NEVER touch listing.review_status on subsequent observations.
        listing.updated_at_utc = utc_now()

    existing_obs = session.execute(
        select(ListingObservation).where(
            ListingObservation.listing_id == listing.id,
            ListingObservation.email_message_id == email_row.id,
        )
    ).scalar_one_or_none()

    if existing_obs is None:
        session.add(
            ListingObservation(
                listing_id=listing.id,
                email_message_id=email_row.id,
                search_source_id=search_source.id if search_source else None,
                observed_title=parsed.title,
                observed_price=parsed.asking_price,
                observed_url=parsed.observed_url[:1024],
                observed_at_utc=observed_at,
            )
        )
    else:
        # Keep observation synced on reprocess if parser output improved.
        existing_obs.observed_title = parsed.title
        existing_obs.observed_price = parsed.asking_price
        existing_obs.observed_url = parsed.observed_url[:1024]
        if search_source is not None:
            existing_obs.search_source_id = search_source.id

    session.flush()
    reconcile_listing_prices(session, listing)
    detect_duplicates_for_listing(session, listing)
    return is_new_listing, (not is_new_listing)


@dataclass
class EmailProcessStats:
    listings_discovered: int = 0
    duplicates_observed: int = 0
    non_search_received: int = 0


def _attempt_forward(
    session: Session,
    *,
    email_row: EmailMessage,
    decoded: DecodedEmailParts,
    settings: Settings,
    forwarder: MailForwarder | None,
) -> None:
    fwd_cfg = settings.email.forwarding
    if not fwd_cfg.enabled or not fwd_cfg.destination.strip():
        email_row.processing_state = EmailProcessingState.PROCESSED.value
        return

    destination = fwd_cfg.destination.strip()
    if is_forwarding_loop(decoded.msg, destination):
        prior_attempts = len(email_row.forwarding_events)
        session.add(
            ForwardingEvent(
                email_message_id=email_row.id,
                destination=destination,
                attempt_number=prior_attempts + 1,
                status="skipped_loop",
                error_message="Skipped forwarding to prevent mail loop",
                attempted_at_utc=utc_now(),
            )
        )
        email_row.processing_state = EmailProcessingState.REQUIRES_REVIEW.value
        return

    if forwarder is None:
        if not settings.is_forwarding_ready():
            email_row.processing_state = EmailProcessingState.FORWARD_PENDING.value
            return
        forwarder = SmtpForwarder.from_settings(settings)

    attempt_num = (
        session.execute(
            select(ForwardingEvent).where(ForwardingEvent.email_message_id == email_row.id)
        )
        .scalars()
        .all()
    )
    next_attempt = len(attempt_num) + 1

    try:
        raw_bytes = email_row.raw_rfc822 or b""
        forwarder.forward_message(
            raw_rfc822=raw_bytes,
            from_address=settings.effective_from_address,
            destination=destination,
            original_from=decoded.from_address,
            original_subject=decoded.subject,
        )
        session.add(
            ForwardingEvent(
                email_message_id=email_row.id,
                destination=destination,
                attempt_number=next_attempt,
                status="sent",
                attempted_at_utc=utc_now(),
            )
        )
        email_row.processing_state = EmailProcessingState.FORWARDED.value
    except (ForwardingError, Exception) as exc:
        logger.warning("Forwarding failed for email_id=%s: %s", email_row.id, exc)
        session.add(
            ForwardingEvent(
                email_message_id=email_row.id,
                destination=destination,
                attempt_number=next_attempt,
                status="failed",
                error_message=str(exc)[:2000],
                attempted_at_utc=utc_now(),
            )
        )
        _record_error(session, email_message_id=email_row.id, stage="forward", exc=exc)
        email_row.processing_state = EmailProcessingState.FORWARD_FAILED.value


def process_stored_email(
    session: Session,
    *,
    email_row: EmailMessage,
    settings: Settings,
    forwarder: MailForwarder | None = None,
    parser: NotificationParser | None = None,
    allow_forwarding: bool = True,
) -> EmailProcessStats:
    """Classify and parse (or forward) an already-persisted EmailMessage."""
    stats = EmailProcessStats()
    active_parser = parser or CraigslistNotificationParser()

    if not email_row.raw_rfc822:
        email_row.processing_state = EmailProcessingState.PARSE_FAILED.value
        _record_error(
            session,
            email_message_id=email_row.id,
            stage="parse",
            exc="Cannot process email without raw_rfc822 payload",
        )
        session.commit()
        return stats

    decoded = decode_rfc822(email_row.raw_rfc822)
    email_row.from_address = decoded.from_address
    email_row.to_address = decoded.to_address
    email_row.subject = decoded.subject
    email_row.message_id_header = decoded.message_id_header
    email_row.received_at_utc = decoded.received_at_utc
    email_row.plain_text = decoded.plain_text
    email_row.sanitized_html = decoded.sanitized_html
    email_row.attachments_json = json.dumps(decoded.attachments)

    classification = classify_email(
        msg=decoded.msg,
        plain_text=decoded.plain_text,
        raw_html=decoded.raw_html,
    )
    email_row.classification = classification.value
    email_row.processing_state = EmailProcessingState.PROCESSING.value
    session.flush()

    if classification == EmailClassification.SEARCH_NOTIFICATION:
        try:
            parse_result = active_parser.parse(
                msg=decoded.msg,
                plain_text=decoded.plain_text,
                raw_html=decoded.raw_html,
            )
        except Exception as exc:
            logger.exception("Parser raised exception for email_id=%s", email_row.id)
            email_row.classification = EmailClassification.MALFORMED_NOTIFICATION.value
            email_row.processing_state = EmailProcessingState.PARSE_FAILED.value
            _record_error(session, email_message_id=email_row.id, stage="parse", exc=exc)
            session.commit()
            return stats

        if not parse_result.listings and parse_result.expected_count != 0:
            email_row.classification = EmailClassification.MALFORMED_NOTIFICATION.value
            email_row.processing_state = EmailProcessingState.PARSE_FAILED.value
            _record_error(
                session,
                email_message_id=email_row.id,
                stage="parse",
                exc="; ".join(parse_result.warnings) or "Search notification yielded zero listings",
            )
            session.commit()
            return stats

        source = _get_or_create_search_source(
            session,
            name=parse_result.search_name,
            region=parse_result.region,
            seen_at=email_row.received_at_utc,
        )
        for parsed_listing in parse_result.listings:
            is_new, is_dup = _upsert_listing_and_observation(
                session,
                parsed=parsed_listing,
                email_row=email_row,
                search_source=source,
            )
            if is_new:
                stats.listings_discovered += 1
            elif is_dup:
                stats.duplicates_observed += 1

        # Mark any prior unresolved parse errors for this email as resolved.
        now = utc_now()
        unresolved = (
            session.execute(
                select(ProcessingError).where(
                    ProcessingError.email_message_id == email_row.id,
                    ProcessingError.stage == "parse",
                    ProcessingError.resolved_at_utc.is_(None),
                )
            )
            .scalars()
            .all()
        )
        for err in unresolved:
            err.resolved_at_utc = now

        email_row.processing_state = EmailProcessingState.PROCESSED.value
        session.commit()
        return stats

    # Non-search email: retain in inbox and optionally forward.
    stats.non_search_received += 1
    if allow_forwarding and email_row.processing_state != EmailProcessingState.FORWARDED.value:
        _attempt_forward(
            session,
            email_row=email_row,
            decoded=decoded,
            settings=settings,
            forwarder=forwarder,
        )
    else:
        email_row.processing_state = EmailProcessingState.PROCESSED.value

    session.commit()
    return stats


def reprocess_email(
    session: Session,
    *,
    email_id: int,
    settings: Settings,
    forwarder: MailForwarder | None = None,
    parser: NotificationParser | None = None,
) -> EmailProcessStats:
    """Re-run classification and parsing on a stored email without touching IMAP or review states."""
    email_row = session.get(EmailMessage, email_id)
    if email_row is None:
        raise ValueError(f"EmailMessage {email_id} not found")
    already_forwarded = email_row.processing_state == EmailProcessingState.FORWARDED.value
    return process_stored_email(
        session,
        email_row=email_row,
        settings=settings,
        forwarder=forwarder,
        parser=parser,
        allow_forwarding=not already_forwarded,
    )


def retry_forward_email(
    session: Session,
    *,
    email_id: int,
    settings: Settings,
    forwarder: MailForwarder | None = None,
) -> EmailMessage:
    """Manually retry forwarding a stored non-search email."""
    email_row = session.get(EmailMessage, email_id)
    if email_row is None:
        raise ValueError(f"EmailMessage {email_id} not found")
    if not email_row.raw_rfc822:
        raise ValueError(f"EmailMessage {email_id} has no retained raw RFC822 payload")

    decoded = decode_rfc822(email_row.raw_rfc822)
    _attempt_forward(
        session,
        email_row=email_row,
        decoded=decoded,
        settings=settings,
        forwarder=forwarder,
    )
    session.commit()
    return email_row


def ingest_raw_email_bytes(
    session: Session,
    *,
    raw_rfc822: bytes,
    mailbox: str,
    uidvalidity: int | None,
    imap_uid: int | None,
    settings: Settings,
    forwarder: MailForwarder | None = None,
    parser: NotificationParser | None = None,
) -> tuple[EmailMessage, bool, EmailProcessStats]:
    """Durably persist raw RFC822 bytes (deduping by sha256) and process the message.

    Returns (email_row, was_newly_inserted, stats).
    """
    digest = hashlib.sha256(raw_rfc822).hexdigest()
    existing = session.execute(
        select(EmailMessage).where(EmailMessage.sha256_hash == digest)
    ).scalar_one_or_none()
    if existing is not None:
        return existing, False, EmailProcessStats()

    decoded = decode_rfc822(raw_rfc822)
    email_row = EmailMessage(
        mailbox=mailbox,
        uidvalidity=uidvalidity,
        imap_uid=imap_uid,
        message_id_header=decoded.message_id_header,
        sha256_hash=digest,
        from_address=decoded.from_address,
        to_address=decoded.to_address,
        subject=decoded.subject,
        received_at_utc=decoded.received_at_utc,
        raw_rfc822=raw_rfc822 if settings.email.retention.preserve_original_messages else None,
        plain_text=decoded.plain_text,
        sanitized_html=decoded.sanitized_html,
        attachments_json=json.dumps(decoded.attachments),
        classification=EmailClassification.UNRECOGNIZED.value,
        processing_state=EmailProcessingState.RECEIVED.value,
        created_at_utc=utc_now(),
        updated_at_utc=utc_now(),
    )
    session.add(email_row)
    session.commit()

    stats = process_stored_email(
        session,
        email_row=email_row,
        settings=settings,
        forwarder=forwarder,
        parser=parser,
    )
    return email_row, True, stats


def poll_mailbox(
    session_factory: sessionmaker[Session],
    *,
    settings: Settings,
    mailbox_client: MailboxClient | None = None,
    forwarder: MailForwarder | None = None,
    parser: NotificationParser | None = None,
) -> PollRun:
    """Poll the configured mailbox once with strict two-phase durable-commit-then-delete."""
    delete_on_server = settings.email.retention.delete_source_messages
    mailbox_name = settings.email.mailbox

    with session_factory() as session:
        run = PollRun(started_at_utc=utc_now(), status="running")
        session.add(run)
        session.commit()
        run_id = run.id

    client = mailbox_client or ImapMailboxClient.from_settings(settings)
    fetched_count = 0
    listings_discovered = 0
    duplicates_observed = 0
    non_search_received = 0
    run_error: str | None = None

    try:
        with client as conn:
            uidvalidity = conn.get_uidvalidity()
            remote_uids = conn.list_uids()

            for uid in remote_uids:
                with session_factory() as session:
                    # 1. Check if this exact (mailbox, uidvalidity, imap_uid) was already persisted.
                    existing_by_loc = None
                    if uidvalidity is not None:
                        existing_by_loc = session.execute(
                            select(EmailMessage).where(
                                EmailMessage.mailbox == mailbox_name,
                                EmailMessage.uidvalidity == uidvalidity,
                                EmailMessage.imap_uid == uid,
                            )
                        ).scalar_one_or_none()

                    if existing_by_loc is not None:
                        # Recovery path: if production delete mode is on and an earlier crash happened
                        # after SQLite commit but before IMAP expunge, finish server deletion safely.
                        if delete_on_server and existing_by_loc.deleted_from_server_at_utc is None:
                            try:
                                conn.mark_deleted_and_expunge(uid)
                                existing_by_loc.deleted_from_server_at_utc = utc_now()
                                session.commit()
                            except Exception as exc:
                                _record_error(
                                    session,
                                    email_message_id=existing_by_loc.id,
                                    stage="imap_delete",
                                    exc=exc,
                                )
                                session.commit()
                        continue

                    # 2. Fetch full message (size-capped, BODY.PEEK[]).
                    try:
                        fetched = conn.fetch_message(
                            uid, max_bytes=settings.email.max_message_bytes
                        )
                    except MessageTooLargeError as exc:
                        logger.warning("%s", exc)
                        _record_error(session, email_message_id=None, stage="imap_fetch", exc=exc)
                        session.commit()
                        continue

                    digest = hashlib.sha256(fetched.raw_rfc822).hexdigest()
                    existing_by_hash = session.execute(
                        select(EmailMessage).where(EmailMessage.sha256_hash == digest)
                    ).scalar_one_or_none()

                    if existing_by_hash is not None:
                        # Same email already persisted (e.g., UIDVALIDITY reset); do not reprocess.
                        existing_by_hash.uidvalidity = fetched.uidvalidity
                        existing_by_hash.imap_uid = fetched.imap_uid
                        session.commit()
                        if delete_on_server and existing_by_hash.deleted_from_server_at_utc is None:
                            try:
                                conn.mark_deleted_and_expunge(uid)
                                existing_by_hash.deleted_from_server_at_utc = utc_now()
                                session.commit()
                            except Exception as exc:
                                _record_error(
                                    session,
                                    email_message_id=existing_by_hash.id,
                                    stage="imap_delete",
                                    exc=exc,
                                )
                                session.commit()
                        continue

                    # 3. PHASE 1 — Durably persist raw RFC822 to SQLite BEFORE any IMAP deletion.
                    decoded = decode_rfc822(fetched.raw_rfc822)
                    email_row = EmailMessage(
                        mailbox=fetched.mailbox,
                        uidvalidity=fetched.uidvalidity,
                        imap_uid=fetched.imap_uid,
                        message_id_header=decoded.message_id_header,
                        sha256_hash=digest,
                        from_address=decoded.from_address,
                        to_address=decoded.to_address,
                        subject=decoded.subject,
                        received_at_utc=decoded.received_at_utc,
                        raw_rfc822=fetched.raw_rfc822,
                        plain_text=decoded.plain_text,
                        sanitized_html=decoded.sanitized_html,
                        attachments_json=json.dumps(decoded.attachments),
                        classification=EmailClassification.UNRECOGNIZED.value,
                        processing_state=EmailProcessingState.RECEIVED.value,
                        created_at_utc=utc_now(),
                        updated_at_utc=utc_now(),
                    )
                    session.add(email_row)
                    # Durable commit (PRAGMA synchronous=FULL). If this fails, Phase 2 NEVER runs.
                    session.commit()
                    fetched_count += 1

                    # 4. PHASE 2 — Optional production deletion, strictly AFTER durable SQLite commit.
                    if delete_on_server:
                        try:
                            conn.mark_deleted_and_expunge(uid)
                            email_row.deleted_from_server_at_utc = utc_now()
                            session.commit()
                        except Exception as exc:
                            logger.warning(
                                "IMAP delete failed after durable commit for UID %s: %s", uid, exc
                            )
                            _record_error(
                                session,
                                email_message_id=email_row.id,
                                stage="imap_delete",
                                exc=exc,
                            )
                            session.commit()

                    # 5. PHASE 3 — Classify and parse/dedupe or forward.
                    stats = process_stored_email(
                        session,
                        email_row=email_row,
                        settings=settings,
                        forwarder=forwarder,
                        parser=parser,
                    )
                    listings_discovered += stats.listings_discovered
                    duplicates_observed += stats.duplicates_observed
                    non_search_received += stats.non_search_received

                    # Drop raw_rfc822 only if user explicitly disabled retention AND message succeeded.
                    if (
                        not settings.email.retention.preserve_original_messages
                        and email_row.processing_state
                        in {
                            EmailProcessingState.PROCESSED.value,
                            EmailProcessingState.FORWARDED.value,
                        }
                    ):
                        email_row.raw_rfc822 = None
                        session.commit()

    except (EmailIngestError, Exception) as exc:
        logger.warning("Mailbox poll failed: %s", exc)
        run_error = str(exc)[:2000]
        with session_factory() as session:
            _record_error(session, email_message_id=None, stage="imap", exc=exc)
            session.commit()

    with session_factory() as session:
        run_row = session.get(PollRun, run_id)
        assert run_row is not None
        run_row.finished_at_utc = utc_now()
        run_row.status = "failed" if run_error else "success"
        run_row.messages_fetched = fetched_count
        run_row.listings_discovered = listings_discovered
        run_row.duplicates_observed = duplicates_observed
        run_row.non_search_received = non_search_received
        run_row.error_message = run_error
        session.commit()
        return run_row

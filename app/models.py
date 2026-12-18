"""Phase 1 SQLAlchemy ORM models for Needlebox."""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    Text,
    TypeDecorator,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


def utc_now() -> datetime:
    return datetime.now(UTC)


class UTCDateTime(TypeDecorator[datetime]):
    """Store timestamps consistently as UTC ISO/datetime in SQLite and return aware UTC."""

    impl = DateTime
    cache_ok = True

    def process_bind_param(self, value: datetime | None, dialect: object) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            return value
        # Store naive UTC for TIMESTAMP WITHOUT TIME ZONE parity across SQLite and PostgreSQL.
        return value.astimezone(UTC).replace(tzinfo=None)

    def process_result_value(self, value: datetime | None, dialect: object) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            return value.replace(tzinfo=UTC)
        return value.astimezone(UTC)


class EmailClassification(StrEnum):
    SEARCH_NOTIFICATION = "search_notification"
    CL_ADMIN = "cl_admin"
    SELLER_CORRESPONDENCE = "seller_correspondence"
    UNRECOGNIZED = "unrecognized"
    SPAM = "spam"
    MALFORMED_NOTIFICATION = "malformed_notification"


class EmailProcessingState(StrEnum):
    RECEIVED = "received"
    CLASSIFIED = "classified"
    PROCESSING = "processing"
    PROCESSED = "processed"
    FORWARD_PENDING = "forward_pending"
    FORWARDED = "forwarded"
    FORWARD_FAILED = "forward_failed"
    PARSE_FAILED = "parse_failed"
    REQUIRES_REVIEW = "requires_review"
    ARCHIVED = "archived"


class ListingReviewStatus(StrEnum):
    NEW = "new"
    FLAGGED = "flagged"
    REJECTED = "rejected"
    CONTACTED = "contacted"
    NEEDS_INFO = "needs_info"
    ARCHIVED = "archived"
    PURCHASED = "purchased"
    SOLD = "sold"
    UNAVAILABLE = "unavailable"


class ListingAvailabilityStatus(StrEnum):
    ACTIVE = "active"
    UNKNOWN = "unknown"
    SOLD = "sold"
    EXPIRED = "expired"


class DuplicateLinkStatus(StrEnum):
    CANDIDATE = "candidate"
    CONFIRMED = "confirmed"
    DISMISSED = "dismissed"


class PageFetchStatus(StrEnum):
    FETCHED = "fetched"
    EXPIRED = "expired"
    BLOCKED = "blocked"
    FAILED = "failed"
    MANUAL = "manual"


class SellerType(StrEnum):
    OWNER = "owner"
    DEALER = "dealer"


class Base(DeclarativeBase):
    pass


class EmailMessage(Base):
    __tablename__ = "email_messages"
    __table_args__ = (
        Index("ix_email_messages_imap_loc", "mailbox", "uidvalidity", "imap_uid"),
        Index("ix_email_messages_classification", "classification"),
        Index("ix_email_messages_state", "processing_state"),
        Index("ix_email_messages_received", "received_at_utc"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    mailbox: Mapped[str] = mapped_column(String(255), nullable=False, default="INBOX")
    uidvalidity: Mapped[int | None] = mapped_column(Integer, nullable=True)
    imap_uid: Mapped[int | None] = mapped_column(Integer, nullable=True)
    message_id_header: Mapped[str | None] = mapped_column(String(512), nullable=True)
    sha256_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    from_address: Mapped[str] = mapped_column(String(512), nullable=False, default="")
    to_address: Mapped[str] = mapped_column(String(512), nullable=False, default="")
    subject: Mapped[str] = mapped_column(String(1024), nullable=False, default="")
    received_at_utc: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, default=utc_now)
    raw_rfc822: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    plain_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    sanitized_html: Mapped[str | None] = mapped_column(Text, nullable=True)
    attachments_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    classification: Mapped[str] = mapped_column(
        String(64), nullable=False, default=EmailClassification.UNRECOGNIZED.value
    )
    processing_state: Mapped[str] = mapped_column(
        String(64), nullable=False, default=EmailProcessingState.RECEIVED.value
    )
    is_read: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    deleted_from_server_at_utc: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    created_at_utc: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, default=utc_now)
    updated_at_utc: Mapped[datetime] = mapped_column(
        UTCDateTime, nullable=False, default=utc_now, onupdate=utc_now
    )

    observations: Mapped[list[ListingObservation]] = relationship(
        back_populates="email_message", cascade="all, delete-orphan"
    )
    forwarding_events: Mapped[list[ForwardingEvent]] = relationship(
        back_populates="email_message",
        cascade="all, delete-orphan",
        order_by="ForwardingEvent.attempted_at_utc.desc()",
    )
    processing_errors: Mapped[list[ProcessingError]] = relationship(
        back_populates="email_message",
        cascade="all, delete-orphan",
        order_by="ProcessingError.created_at_utc.desc()",
    )


class SearchSource(Base):
    __tablename__ = "search_sources"
    __table_args__ = (UniqueConstraint("name", "region", name="uq_search_sources_name_region"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    region: Mapped[str] = mapped_column(String(128), nullable=False, default="unknown")
    query_hint: Mapped[str | None] = mapped_column(String(512), nullable=True)
    last_seen_at_utc: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, default=utc_now)
    created_at_utc: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, default=utc_now)

    observations: Mapped[list[ListingObservation]] = relationship(back_populates="search_source")


class Listing(Base):
    __tablename__ = "listings"
    __table_args__ = (
        Index("ix_listings_review_status", "review_status"),
        Index("ix_listings_first_seen", "first_seen_at_utc"),
        Index("ix_listings_last_seen", "last_seen_at_utc"),
        Index("ix_listings_asking_price", "asking_price"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    external_id: Mapped[str | None] = mapped_column(String(64), nullable=True, unique=True)
    canonical_url: Mapped[str] = mapped_column(String(1024), nullable=False, unique=True)
    title: Mapped[str] = mapped_column(String(512), nullable=False)
    asking_price: Mapped[int | None] = mapped_column(Integer, nullable=True)
    original_asking_price: Mapped[int | None] = mapped_column(Integer, nullable=True)
    location: Mapped[str | None] = mapped_column(String(255), nullable=True)
    region: Mapped[str | None] = mapped_column(String(128), nullable=True)
    seller_type: Mapped[str | None] = mapped_column(String(16), nullable=True)
    excerpt: Mapped[str | None] = mapped_column(Text, nullable=True)
    page_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    page_fetched_at_utc: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    page_fetch_status: Mapped[str | None] = mapped_column(String(32), nullable=True)
    page_fetch_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    page_fetch_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    posting_date_utc: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    review_status: Mapped[str] = mapped_column(
        String(32), nullable=False, default=ListingReviewStatus.NEW.value
    )
    availability_status: Mapped[str] = mapped_column(
        String(32), nullable=False, default=ListingAvailabilityStatus.UNKNOWN.value
    )
    first_seen_at_utc: Mapped[datetime] = mapped_column(
        UTCDateTime, nullable=False, default=utc_now
    )
    last_seen_at_utc: Mapped[datetime] = mapped_column(
        UTCDateTime, nullable=False, default=utc_now
    )
    created_at_utc: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, default=utc_now)
    updated_at_utc: Mapped[datetime] = mapped_column(
        UTCDateTime, nullable=False, default=utc_now, onupdate=utc_now
    )

    observations: Mapped[list[ListingObservation]] = relationship(
        back_populates="listing",
        cascade="all, delete-orphan",
        order_by="ListingObservation.observed_at_utc.desc()",
    )
    notes: Mapped[list[ListingNote]] = relationship(
        back_populates="listing",
        cascade="all, delete-orphan",
        order_by="ListingNote.created_at_utc.desc()",
    )
    review_events: Mapped[list[ReviewEvent]] = relationship(
        back_populates="listing",
        cascade="all, delete-orphan",
        order_by="ReviewEvent.created_at_utc.desc()",
    )


class ListingObservation(Base):
    __tablename__ = "listing_observations"
    __table_args__ = (
        UniqueConstraint("listing_id", "email_message_id", name="uq_listing_obs_listing_email"),
        Index("ix_listing_obs_listing", "listing_id"),
        Index("ix_listing_obs_email", "email_message_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    listing_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("listings.id", ondelete="CASCADE"), nullable=False
    )
    email_message_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("email_messages.id", ondelete="CASCADE"), nullable=False
    )
    search_source_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("search_sources.id", ondelete="SET NULL"), nullable=True
    )
    observed_title: Mapped[str] = mapped_column(String(512), nullable=False)
    observed_price: Mapped[int | None] = mapped_column(Integer, nullable=True)
    observed_url: Mapped[str] = mapped_column(String(1024), nullable=False)
    observed_at_utc: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, default=utc_now)

    listing: Mapped[Listing] = relationship(back_populates="observations")
    email_message: Mapped[EmailMessage] = relationship(back_populates="observations")
    search_source: Mapped[SearchSource | None] = relationship(back_populates="observations")


class ListingNote(Base):
    __tablename__ = "listing_notes"
    __table_args__ = (Index("ix_listing_notes_listing", "listing_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    listing_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("listings.id", ondelete="CASCADE"), nullable=False
    )
    body: Mapped[str] = mapped_column(Text, nullable=False)
    created_at_utc: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, default=utc_now)

    listing: Mapped[Listing] = relationship(back_populates="notes")


class ReviewEvent(Base):
    __tablename__ = "review_events"
    __table_args__ = (Index("ix_review_events_listing", "listing_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    listing_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("listings.id", ondelete="CASCADE"), nullable=False
    )
    from_status: Mapped[str] = mapped_column(String(32), nullable=False)
    to_status: Mapped[str] = mapped_column(String(32), nullable=False)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at_utc: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, default=utc_now)

    listing: Mapped[Listing] = relationship(back_populates="review_events")


class ForwardingEvent(Base):
    __tablename__ = "forwarding_events"
    __table_args__ = (Index("ix_forwarding_events_email", "email_message_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    email_message_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("email_messages.id", ondelete="CASCADE"), nullable=False
    )
    destination: Mapped[str] = mapped_column(String(512), nullable=False)
    attempt_number: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    attempted_at_utc: Mapped[datetime] = mapped_column(
        UTCDateTime, nullable=False, default=utc_now
    )

    email_message: Mapped[EmailMessage] = relationship(back_populates="forwarding_events")


class ProcessingError(Base):
    __tablename__ = "processing_errors"
    __table_args__ = (Index("ix_processing_errors_email", "email_message_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    email_message_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("email_messages.id", ondelete="CASCADE"), nullable=True
    )
    stage: Mapped[str] = mapped_column(String(64), nullable=False)
    error_type: Mapped[str] = mapped_column(String(128), nullable=False)
    error_message: Mapped[str] = mapped_column(Text, nullable=False)
    created_at_utc: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, default=utc_now)
    resolved_at_utc: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)

    email_message: Mapped[EmailMessage | None] = relationship(back_populates="processing_errors")


class PollRun(Base):
    __tablename__ = "poll_runs"
    __table_args__ = (Index("ix_poll_runs_started", "started_at_utc"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    started_at_utc: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, default=utc_now)
    finished_at_utc: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="running")
    messages_fetched: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    listings_discovered: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    duplicates_observed: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    non_search_received: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)


class SearchProfile(Base):
    """Generic, user-editable criteria profile for filtering and evaluating listings."""

    __tablename__ = "search_profiles"
    __table_args__ = (Index("ix_search_profiles_active", "is_active"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(120), nullable=False, unique=True)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    source_name_filter: Mapped[str | None] = mapped_column(String(255), nullable=True)
    region_filter: Mapped[str | None] = mapped_column(String(128), nullable=True)
    min_price: Mapped[int | None] = mapped_column(Integer, nullable=True)
    max_price: Mapped[int | None] = mapped_column(Integer, nullable=True)
    ideal_max_price: Mapped[int | None] = mapped_column(Integer, nullable=True)
    required_keywords_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    preferred_keywords_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    excluded_keywords_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    preferred_locations_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    created_at_utc: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, default=utc_now)
    updated_at_utc: Mapped[datetime] = mapped_column(
        UTCDateTime, nullable=False, default=utc_now, onupdate=utc_now
    )


class ListingDuplicateLink(Base):
    """Advisory link between two distinct listings that may be reposts of the same item."""

    __tablename__ = "listing_duplicate_links"
    __table_args__ = (
        CheckConstraint("listing_a_id < listing_b_id", name="ck_dup_links_canonical_order"),
        UniqueConstraint("listing_a_id", "listing_b_id", name="uq_dup_links_pair"),
        Index("ix_dup_links_a", "listing_a_id"),
        Index("ix_dup_links_b", "listing_b_id"),
        Index("ix_dup_links_status", "status"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    listing_a_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("listings.id", ondelete="CASCADE"), nullable=False
    )
    listing_b_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("listings.id", ondelete="CASCADE"), nullable=False
    )
    similarity_score: Mapped[float] = mapped_column(Float, nullable=False)
    reasons_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    status: Mapped[str] = mapped_column(
        String(32), nullable=False, default=DuplicateLinkStatus.CANDIDATE.value
    )
    created_at_utc: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, default=utc_now)
    updated_at_utc: Mapped[datetime] = mapped_column(
        UTCDateTime, nullable=False, default=utc_now, onupdate=utc_now
    )

    listing_a: Mapped[Listing] = relationship(foreign_keys=[listing_a_id])
    listing_b: Mapped[Listing] = relationship(foreign_keys=[listing_b_id])

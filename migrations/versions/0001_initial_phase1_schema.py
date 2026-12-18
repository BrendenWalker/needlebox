"""Initial Phase 1 schema for Needlebox.

Revision ID: 0001_initial_phase1
Revises:
Create Date: 2026-12-18 00:00:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0001_initial_phase1"
down_revision: str | Sequence[str] | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "email_messages",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("mailbox", sa.String(length=255), nullable=False),
        sa.Column("uidvalidity", sa.Integer(), nullable=True),
        sa.Column("imap_uid", sa.Integer(), nullable=True),
        sa.Column("message_id_header", sa.String(length=512), nullable=True),
        sa.Column("sha256_hash", sa.String(length=64), nullable=False),
        sa.Column("from_address", sa.String(length=512), nullable=False),
        sa.Column("to_address", sa.String(length=512), nullable=False),
        sa.Column("subject", sa.String(length=1024), nullable=False),
        sa.Column("received_at_utc", sa.DateTime(), nullable=False),
        sa.Column("raw_rfc822", sa.LargeBinary(), nullable=True),
        sa.Column("plain_text", sa.Text(), nullable=True),
        sa.Column("sanitized_html", sa.Text(), nullable=True),
        sa.Column("attachments_json", sa.Text(), nullable=False),
        sa.Column("classification", sa.String(length=64), nullable=False),
        sa.Column("processing_state", sa.String(length=64), nullable=False),
        sa.Column("is_read", sa.Boolean(), nullable=False),
        sa.Column("deleted_from_server_at_utc", sa.DateTime(), nullable=True),
        sa.Column("created_at_utc", sa.DateTime(), nullable=False),
        sa.Column("updated_at_utc", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("sha256_hash"),
    )
    op.create_index("ix_email_messages_classification", "email_messages", ["classification"])
    op.create_index(
        "ix_email_messages_imap_loc",
        "email_messages",
        ["mailbox", "uidvalidity", "imap_uid"],
    )
    op.create_index("ix_email_messages_received", "email_messages", ["received_at_utc"])
    op.create_index("ix_email_messages_state", "email_messages", ["processing_state"])

    op.create_table(
        "search_sources",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column("region", sa.String(length=128), nullable=False),
        sa.Column("query_hint", sa.String(length=512), nullable=True),
        sa.Column("last_seen_at_utc", sa.DateTime(), nullable=False),
        sa.Column("created_at_utc", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("name", "region", name="uq_search_sources_name_region"),
    )

    op.create_table(
        "listings",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("external_id", sa.String(length=64), nullable=True),
        sa.Column("canonical_url", sa.String(length=1024), nullable=False),
        sa.Column("title", sa.String(length=512), nullable=False),
        sa.Column("asking_price", sa.Integer(), nullable=True),
        sa.Column("original_asking_price", sa.Integer(), nullable=True),
        sa.Column("location", sa.String(length=255), nullable=True),
        sa.Column("region", sa.String(length=128), nullable=True),
        sa.Column("excerpt", sa.Text(), nullable=True),
        sa.Column("posting_date_utc", sa.DateTime(), nullable=True),
        sa.Column("review_status", sa.String(length=32), nullable=False),
        sa.Column("availability_status", sa.String(length=32), nullable=False),
        sa.Column("first_seen_at_utc", sa.DateTime(), nullable=False),
        sa.Column("last_seen_at_utc", sa.DateTime(), nullable=False),
        sa.Column("created_at_utc", sa.DateTime(), nullable=False),
        sa.Column("updated_at_utc", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("canonical_url"),
        sa.UniqueConstraint("external_id"),
    )
    op.create_index("ix_listings_asking_price", "listings", ["asking_price"])
    op.create_index("ix_listings_first_seen", "listings", ["first_seen_at_utc"])
    op.create_index("ix_listings_last_seen", "listings", ["last_seen_at_utc"])
    op.create_index("ix_listings_review_status", "listings", ["review_status"])

    op.create_table(
        "listing_observations",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("listing_id", sa.Integer(), nullable=False),
        sa.Column("email_message_id", sa.Integer(), nullable=False),
        sa.Column("search_source_id", sa.Integer(), nullable=True),
        sa.Column("observed_title", sa.String(length=512), nullable=False),
        sa.Column("observed_price", sa.Integer(), nullable=True),
        sa.Column("observed_url", sa.String(length=1024), nullable=False),
        sa.Column("observed_at_utc", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["email_message_id"], ["email_messages.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["listing_id"], ["listings.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["search_source_id"], ["search_sources.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("listing_id", "email_message_id", name="uq_listing_obs_listing_email"),
    )
    op.create_index("ix_listing_obs_email", "listing_observations", ["email_message_id"])
    op.create_index("ix_listing_obs_listing", "listing_observations", ["listing_id"])

    op.create_table(
        "listing_notes",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("listing_id", sa.Integer(), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("created_at_utc", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["listing_id"], ["listings.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_listing_notes_listing", "listing_notes", ["listing_id"])

    op.create_table(
        "review_events",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("listing_id", sa.Integer(), nullable=False),
        sa.Column("from_status", sa.String(length=32), nullable=False),
        sa.Column("to_status", sa.String(length=32), nullable=False),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column("created_at_utc", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["listing_id"], ["listings.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_review_events_listing", "review_events", ["listing_id"])

    op.create_table(
        "forwarding_events",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("email_message_id", sa.Integer(), nullable=False),
        sa.Column("destination", sa.String(length=512), nullable=False),
        sa.Column("attempt_number", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("attempted_at_utc", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["email_message_id"], ["email_messages.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_forwarding_events_email", "forwarding_events", ["email_message_id"])

    op.create_table(
        "processing_errors",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("email_message_id", sa.Integer(), nullable=True),
        sa.Column("stage", sa.String(length=64), nullable=False),
        sa.Column("error_type", sa.String(length=128), nullable=False),
        sa.Column("error_message", sa.Text(), nullable=False),
        sa.Column("created_at_utc", sa.DateTime(), nullable=False),
        sa.Column("resolved_at_utc", sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(["email_message_id"], ["email_messages.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_processing_errors_email", "processing_errors", ["email_message_id"])

    op.create_table(
        "poll_runs",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("started_at_utc", sa.DateTime(), nullable=False),
        sa.Column("finished_at_utc", sa.DateTime(), nullable=True),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("messages_fetched", sa.Integer(), nullable=False),
        sa.Column("listings_discovered", sa.Integer(), nullable=False),
        sa.Column("duplicates_observed", sa.Integer(), nullable=False),
        sa.Column("non_search_received", sa.Integer(), nullable=False),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_poll_runs_started", "poll_runs", ["started_at_utc"])


def downgrade() -> None:
    op.drop_table("poll_runs")
    op.drop_table("processing_errors")
    op.drop_table("forwarding_events")
    op.drop_table("review_events")
    op.drop_table("listing_notes")
    op.drop_table("listing_observations")
    op.drop_table("listings")
    op.drop_table("search_sources")
    op.drop_table("email_messages")

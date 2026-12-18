"""Phase 2 intelligence tables: generic search profiles and possible-duplicate links.

Revision ID: 0002_phase2_intelligence
Revises: 0001_initial_phase1
Create Date: 2026-12-18 09:45:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0002_phase2_intelligence"
down_revision: str | Sequence[str] | None = "0001_initial_phase1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "search_profiles",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("name", sa.String(length=120), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.Column("source_name_filter", sa.String(length=255), nullable=True),
        sa.Column("region_filter", sa.String(length=128), nullable=True),
        sa.Column("min_price", sa.Integer(), nullable=True),
        sa.Column("max_price", sa.Integer(), nullable=True),
        sa.Column("ideal_max_price", sa.Integer(), nullable=True),
        sa.Column("required_keywords_json", sa.Text(), nullable=False),
        sa.Column("preferred_keywords_json", sa.Text(), nullable=False),
        sa.Column("excluded_keywords_json", sa.Text(), nullable=False),
        sa.Column("preferred_locations_json", sa.Text(), nullable=False),
        sa.Column("created_at_utc", sa.DateTime(), nullable=False),
        sa.Column("updated_at_utc", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("name"),
    )
    op.create_index("ix_search_profiles_active", "search_profiles", ["is_active"])

    op.create_table(
        "listing_duplicate_links",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("listing_a_id", sa.Integer(), nullable=False),
        sa.Column("listing_b_id", sa.Integer(), nullable=False),
        sa.Column("similarity_score", sa.Float(), nullable=False),
        sa.Column("reasons_json", sa.Text(), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("created_at_utc", sa.DateTime(), nullable=False),
        sa.Column("updated_at_utc", sa.DateTime(), nullable=False),
        sa.CheckConstraint("listing_a_id < listing_b_id", name="ck_dup_links_canonical_order"),
        sa.ForeignKeyConstraint(["listing_a_id"], ["listings.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["listing_b_id"], ["listings.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("listing_a_id", "listing_b_id", name="uq_dup_links_pair"),
    )
    op.create_index("ix_dup_links_a", "listing_duplicate_links", ["listing_a_id"])
    op.create_index("ix_dup_links_b", "listing_duplicate_links", ["listing_b_id"])
    op.create_index("ix_dup_links_status", "listing_duplicate_links", ["status"])


def downgrade() -> None:
    op.drop_index("ix_dup_links_status", table_name="listing_duplicate_links")
    op.drop_index("ix_dup_links_b", table_name="listing_duplicate_links")
    op.drop_index("ix_dup_links_a", table_name="listing_duplicate_links")
    op.drop_table("listing_duplicate_links")
    op.drop_index("ix_search_profiles_active", table_name="search_profiles")
    op.drop_table("search_profiles")

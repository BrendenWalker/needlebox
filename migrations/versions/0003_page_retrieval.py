"""Opt-in Craigslist page retrieval columns on listings.

Revision ID: 0003_page_retrieval
Revises: 0002_phase2_intelligence
Create Date: 2026-12-18 10:20:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0003_page_retrieval"
down_revision: str | Sequence[str] | None = "0002_phase2_intelligence"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("listings", sa.Column("page_text", sa.Text(), nullable=True))
    op.add_column("listings", sa.Column("page_fetched_at_utc", sa.DateTime(), nullable=True))
    op.add_column("listings", sa.Column("page_fetch_status", sa.String(length=32), nullable=True))
    op.add_column("listings", sa.Column("page_fetch_error", sa.Text(), nullable=True))
    op.add_column(
        "listings",
        sa.Column("page_fetch_attempts", sa.Integer(), nullable=False, server_default="0"),
    )
    op.create_index("ix_listings_page_fetch_status", "listings", ["page_fetch_status"])


def downgrade() -> None:
    op.drop_index("ix_listings_page_fetch_status", table_name="listings")
    op.drop_column("listings", "page_fetch_attempts")
    op.drop_column("listings", "page_fetch_error")
    op.drop_column("listings", "page_fetch_status")
    op.drop_column("listings", "page_fetched_at_utc")
    op.drop_column("listings", "page_text")

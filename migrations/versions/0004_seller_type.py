"""Add seller_type column to listings for owner vs. dealer badges.

Revision ID: 0004_seller_type
Revises: 0003_page_retrieval
Create Date: 2026-12-18 12:35:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0004_seller_type"
down_revision: str | Sequence[str] | None = "0003_page_retrieval"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("listings", sa.Column("seller_type", sa.String(length=16), nullable=True))


def downgrade() -> None:
    op.drop_column("listings", "seller_type")

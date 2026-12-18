"""Decoupled notification parser protocol and data transfer structures."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from email.message import EmailMessage as StdEmailMessage
from typing import Protocol


@dataclass(frozen=True)
class ParsedListing:
    external_id: str | None
    canonical_url: str
    observed_url: str
    title: str
    asking_price: int | None = None
    location: str | None = None
    region: str | None = None
    seller_type: str | None = None
    excerpt: str | None = None
    posting_date_utc: datetime | None = None
    search_name: str | None = None


@dataclass(frozen=True)
class ParseResult:
    listings: list[ParsedListing] = field(default_factory=list)
    search_name: str | None = None
    region: str | None = None
    expected_count: int | None = None
    warnings: list[str] = field(default_factory=list)


class NotificationParser(Protocol):
    """Protocol decoupling notification email format parsing from ingestion and storage."""

    def parse(
        self,
        *,
        msg: StdEmailMessage,
        plain_text: str | None,
        raw_html: str | None,
    ) -> ParseResult: ...

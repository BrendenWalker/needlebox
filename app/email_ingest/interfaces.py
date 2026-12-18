"""Protocol interfaces for mailbox ingestion and email forwarding."""

from __future__ import annotations

from dataclasses import dataclass
from types import TracebackType
from typing import Protocol, Self


class EmailIngestError(Exception):
    """Base error for mailbox ingestion failures."""


class MessageTooLargeError(EmailIngestError):
    """Raised when a remote message exceeds configured max_message_bytes."""

    def __init__(self, uid: int, size_bytes: int, max_bytes: int) -> None:
        self.uid = uid
        self.size_bytes = size_bytes
        self.max_bytes = max_bytes
        super().__init__(
            f"Message UID {uid} size {size_bytes} bytes exceeds limit of {max_bytes} bytes"
        )


class ForwardingError(Exception):
    """Raised when SMTP forwarding fails."""


@dataclass(frozen=True)
class FetchedMessage:
    mailbox: str
    uidvalidity: int | None
    imap_uid: int
    raw_rfc822: bytes
    size_bytes: int


class MailboxClient(Protocol):
    """Abstract mailbox client (IMAP today; OAuth/API providers plug in here later)."""

    def __enter__(self) -> Self: ...

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None: ...

    def get_uidvalidity(self) -> int | None: ...

    def list_uids(self) -> list[int]: ...

    def fetch_message(self, uid: int, max_bytes: int) -> FetchedMessage: ...

    def mark_deleted_and_expunge(self, uid: int) -> None: ...


class MailForwarder(Protocol):
    """Abstract non-search email forwarder."""

    def forward_message(
        self,
        *,
        raw_rfc822: bytes,
        from_address: str,
        destination: str,
        original_from: str,
        original_subject: str,
    ) -> None: ...

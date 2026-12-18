"""IMAP over TLS mailbox client using Python standard library imaplib."""

from __future__ import annotations

import imaplib
import logging
import re
import ssl
from types import TracebackType
from typing import Self

from app.config import Settings
from app.email_ingest.interfaces import (
    EmailIngestError,
    FetchedMessage,
    MessageTooLargeError,
)

logger = logging.getLogger(__name__)

_SIZE_RE = re.compile(rb"RFC822\.SIZE\s+(\d+)", re.IGNORECASE)
_UIDVALIDITY_RE = re.compile(r"UIDVALIDITY\s+(\d+)", re.IGNORECASE)


def _as_ascii_str(value: bytes | str) -> str:
    if isinstance(value, bytes):
        return value.decode("ascii", errors="ignore")
    return str(value)


class ImapMailboxClient:
    """TLS IMAP client supporting read-only testing mode and two-phase delete+expunge."""

    def __init__(
        self,
        *,
        host: str,
        port: int,
        username: str,
        password: str,
        mailbox: str = "INBOX",
        use_tls: bool = True,
        readonly: bool = True,
        timeout: int = 30,
    ) -> None:
        self.host = host
        self.port = port
        self.username = username
        self.password = password
        self.mailbox = mailbox
        self.use_tls = use_tls
        self.readonly = readonly
        self.timeout = timeout
        self._conn: imaplib.IMAP4 | None = None
        self._uidvalidity: int | None = None
        self._supports_uidplus: bool = False

    @classmethod
    def from_settings(cls, settings: Settings) -> ImapMailboxClient:
        # Open read-only whenever delete_source_messages is False so testing/analysis mode
        # cannot alter flags or delete mail on the server even by accident.
        readonly = not settings.email.retention.delete_source_messages
        return cls(
            host=settings.email.imap_host,
            port=settings.email.imap_port,
            username=settings.secrets.imap_username,
            password=settings.secrets.imap_password.get_secret_value(),
            mailbox=settings.email.mailbox,
            use_tls=settings.email.imap_tls,
            readonly=readonly,
        )

    def __enter__(self) -> Self:
        ssl_ctx = ssl.create_default_context()
        try:
            if self.use_tls:
                if self.port == 143:
                    conn: imaplib.IMAP4 = imaplib.IMAP4(self.host, self.port, timeout=self.timeout)
                    conn.starttls(ssl_context=ssl_ctx)
                else:
                    conn = imaplib.IMAP4_SSL(
                        self.host, self.port, ssl_context=ssl_ctx, timeout=self.timeout
                    )
            else:
                conn = imaplib.IMAP4(self.host, self.port, timeout=self.timeout)

            self._conn = conn
            conn.login(self.username, self.password)
            caps = {_as_ascii_str(c).upper() for c in getattr(conn, "capabilities", ())}
            self._supports_uidplus = "UIDPLUS" in caps

            status, data = conn.select(self.mailbox, readonly=self.readonly)
            if status != "OK":
                raise EmailIngestError(f"Failed to select mailbox {self.mailbox!r}: {data}")

            self._uidvalidity = self._parse_uidvalidity(conn)
            return self
        except EmailIngestError:
            self._close_quietly()
            raise
        except Exception as exc:
            self._close_quietly()
            raise EmailIngestError(f"IMAP connection/login failed for {self.host}: {exc}") from exc

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self._close_quietly()

    def _close_quietly(self) -> None:
        conn = self._conn
        self._conn = None
        if conn is not None:
            try:
                conn.logout()
            except Exception:
                pass

    def _require_conn(self) -> imaplib.IMAP4:
        if self._conn is None:
            raise EmailIngestError("IMAP connection is not open")
        return self._conn

    @staticmethod
    def _parse_uidvalidity(conn: imaplib.IMAP4) -> int | None:
        code, values = conn.response("UIDVALIDITY")
        if values:
            for item in values:
                if isinstance(item, (bytes, str)):
                    text = _as_ascii_str(item).strip()
                    if text.isdigit():
                        return int(text)
                    match = _UIDVALIDITY_RE.search(text)
                    if match:
                        return int(match.group(1))
        return None

    def get_uidvalidity(self) -> int | None:
        return self._uidvalidity

    def list_uids(self) -> list[int]:
        conn = self._require_conn()
        status, data = conn.uid("SEARCH", None, "ALL")
        if status != "OK":
            raise EmailIngestError(f"IMAP UID SEARCH failed: {data}")
        if not data or not data[0]:
            return []
        raw_uids = _as_ascii_str(data[0]).split()
        return sorted(int(u) for u in raw_uids if u.isdigit())

    def fetch_message(self, uid: int, max_bytes: int) -> FetchedMessage:
        conn = self._require_conn()

        # Check RFC822.SIZE first to prevent downloading oversized messages into memory.
        size_status, size_data = conn.uid("FETCH", str(uid), "(RFC822.SIZE)")
        if size_status != "OK":
            raise EmailIngestError(f"IMAP size fetch failed for UID {uid}: {size_data}")
        reported_size = self._extract_size(size_data)
        if reported_size is not None and reported_size > max_bytes:
            raise MessageTooLargeError(uid=uid, size_bytes=reported_size, max_bytes=max_bytes)

        # BODY.PEEK[] retrieves the full RFC822 message without setting the \Seen flag.
        status, data = conn.uid("FETCH", str(uid), "(BODY.PEEK[])")
        if status != "OK":
            raise EmailIngestError(f"IMAP BODY.PEEK fetch failed for UID {uid}: {data}")

        raw_bytes = self._extract_body_bytes(data)
        if raw_bytes is None:
            raise EmailIngestError(f"IMAP fetch returned no RFC822 body for UID {uid}")
        if len(raw_bytes) > max_bytes:
            raise MessageTooLargeError(uid=uid, size_bytes=len(raw_bytes), max_bytes=max_bytes)

        return FetchedMessage(
            mailbox=self.mailbox,
            uidvalidity=self._uidvalidity,
            imap_uid=uid,
            raw_rfc822=raw_bytes,
            size_bytes=len(raw_bytes),
        )

    def mark_deleted_and_expunge(self, uid: int) -> None:
        if self.readonly:
            raise EmailIngestError(
                "Refusing to delete message while IMAP client is in read-only testing mode"
            )
        conn = self._require_conn()
        status, data = conn.uid("STORE", str(uid), "+FLAGS.SILENT", r"(\Deleted)")
        if status != "OK":
            raise EmailIngestError(f"IMAP STORE \\Deleted failed for UID {uid}: {data}")

        if self._supports_uidplus:
            exp_status, exp_data = conn.uid("EXPUNGE", str(uid))
        else:
            exp_status, exp_data = conn.expunge()
        if exp_status != "OK":
            raise EmailIngestError(f"IMAP EXPUNGE failed for UID {uid}: {exp_data}")

    @staticmethod
    def _extract_size(data: list[object]) -> int | None:
        for item in data:
            if isinstance(item, bytes):
                match = _SIZE_RE.search(item)
                if match:
                    return int(match.group(1))
            elif isinstance(item, tuple) and item and isinstance(item[0], bytes):
                match = _SIZE_RE.search(item[0])
                if match:
                    return int(match.group(1))
        return None

    @staticmethod
    def _extract_body_bytes(data: list[object]) -> bytes | None:
        for item in data:
            if isinstance(item, tuple) and len(item) >= 2 and isinstance(item[1], bytes):
                return item[1]
        return None

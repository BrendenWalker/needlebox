"""Shared pytest fixtures, synthetic .eml builders, and fake IMAP/SMTP clients."""

from __future__ import annotations

from email.message import EmailMessage as StdEmailMessage
from pathlib import Path
from types import TracebackType
from typing import Self

import pytest
from pydantic import SecretStr

from app.config import (
    ApplicationConfig,
    DatabaseConfig,
    EmailConfig,
    ForwardingConfig,
    RetentionConfig,
    SecretsConfig,
    Settings,
    WebConfig,
)
from app.db import create_db_engine, create_session_factory
from app.email_ingest.interfaces import FetchedMessage, ForwardingError, MessageTooLargeError
from app.models import Base


def build_raw_email(
    *,
    sender: str,
    subject: str,
    to: str = "monitor@example.com",
    plain_body: str | None = None,
    html_body: str | None = None,
    extra_headers: dict[str, str] | None = None,
    attachments: list[tuple[str, bytes, str]] | None = None,
    date_header: str = "Fri, 18 Dec 2026 16:00:00 +0000",
) -> bytes:
    msg = StdEmailMessage()
    msg["From"] = sender
    msg["To"] = to
    msg["Subject"] = subject
    msg["Date"] = date_header
    if extra_headers:
        for k, v in extra_headers.items():
            msg[k] = v

    if plain_body is not None and html_body is not None:
        msg.set_content(plain_body)
        msg.add_alternative(html_body, subtype="html")
    elif html_body is not None:
        msg.set_content(html_body, subtype="html")
    else:
        msg.set_content(plain_body or "")

    for filename, payload, mime in attachments or []:
        maintype, _, subtype = mime.partition("/")
        msg.add_attachment(
            payload,
            maintype=maintype or "application",
            subtype=subtype or "octet-stream",
            filename=filename,
        )

    return msg.as_bytes()


class FakeMailboxClient:
    """In-memory MailboxClient double tracking fetches and server-side deletions."""

    def __init__(
        self,
        messages: dict[int, bytes],
        *,
        uidvalidity: int = 1001,
        mailbox: str = "INBOX",
        oversized_uids: set[int] | None = None,
    ) -> None:
        self.messages = dict(messages)
        self.uidvalidity = uidvalidity
        self.mailbox = mailbox
        self.oversized_uids = set(oversized_uids or ())
        self.fetched_uids: list[int] = []
        self.deleted_uids: list[int] = []

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        return None

    def get_uidvalidity(self) -> int | None:
        return self.uidvalidity

    def list_uids(self) -> list[int]:
        return sorted(self.messages.keys())

    def fetch_message(self, uid: int, max_bytes: int) -> FetchedMessage:
        self.fetched_uids.append(uid)
        raw = self.messages[uid]
        if uid in self.oversized_uids or len(raw) > max_bytes:
            raise MessageTooLargeError(uid=uid, size_bytes=max(len(raw), max_bytes + 1), max_bytes=max_bytes)
        return FetchedMessage(
            mailbox=self.mailbox,
            uidvalidity=self.uidvalidity,
            imap_uid=uid,
            raw_rfc822=raw,
            size_bytes=len(raw),
        )

    def mark_deleted_and_expunge(self, uid: int) -> None:
        self.deleted_uids.append(uid)
        self.messages.pop(uid, None)


class FakeForwarder:
    """In-memory MailForwarder double with configurable transient failure count."""

    def __init__(self, *, fail_times: int = 0) -> None:
        self.fail_times = fail_times
        self.sent: list[dict[str, object]] = []
        self.attempts = 0

    def forward_message(
        self,
        *,
        raw_rfc822: bytes,
        from_address: str,
        destination: str,
        original_from: str,
        original_subject: str,
    ) -> None:
        self.attempts += 1
        if self.attempts <= self.fail_times:
            raise ForwardingError(f"Simulated SMTP failure #{self.attempts}")
        self.sent.append(
            {
                "raw_rfc822": raw_rfc822,
                "from_address": from_address,
                "destination": destination,
                "original_from": original_from,
                "original_subject": original_subject,
            }
        )


def make_test_settings(
    db_path: str,
    *,
    delete_source_messages: bool = False,
    forwarding_enabled: bool = True,
    forwarding_destination: str = "owner@example.com",
    require_auth: bool = False,
) -> Settings:
    return Settings(
        application=ApplicationConfig(timezone="America/Los_Angeles", log_level="WARNING"),
        web=WebConfig(host="127.0.0.1", port=8080, require_auth=require_auth),
        database=DatabaseConfig(path=db_path),
        email=EmailConfig(
            imap_host="imap.example.test",
            imap_port=993,
            imap_tls=True,
            mailbox="INBOX",
            polling_interval_seconds=300,
            forwarding=ForwardingConfig(
                enabled=forwarding_enabled,
                smtp_host="smtp.example.test",
                smtp_port=587,
                smtp_starttls=True,
                from_address="monitor@example.com",
                destination=forwarding_destination,
            ),
            retention=RetentionConfig(
                preserve_original_messages=True,
                delete_source_messages=delete_source_messages,
            ),
        ),
        secrets=SecretsConfig(
            imap_username="monitor@example.com",
            imap_password=SecretStr("secret-app-password"),
            smtp_username="monitor@example.com",
            smtp_password=SecretStr("secret-app-password"),
            csrf_secret=SecretStr("test-csrf-secret-key-0123456789abcdef"),
            web_auth_username="admin" if require_auth else "",
            web_auth_password=SecretStr("hunter2" if require_auth else ""),
        ),
    )


@pytest.fixture()
def tmp_db_path(tmp_path: Path) -> str:
    return str(tmp_path / "test_needlebox.db")


@pytest.fixture()
def db_session_factory(tmp_db_path: str):
    engine = create_db_engine(tmp_db_path)
    Base.metadata.create_all(engine)
    factory = create_session_factory(engine)
    yield factory
    engine.dispose()

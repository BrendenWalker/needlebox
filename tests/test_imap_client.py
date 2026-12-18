"""Unit tests for ImapMailboxClient against stdlib imaplib str/bytes return types."""

from __future__ import annotations

import imaplib

import pytest

from app.email_ingest.imap_client import ImapMailboxClient
from app.email_ingest.interfaces import EmailIngestError


class _StubIMAP4SSL:
    """Mimics Python stdlib imaplib.IMAP4_SSL where capabilities are str tuples."""

    def __init__(self, host: str, port: int, *, ssl_context=None, timeout: int = 30) -> None:
        self.host = host
        self.port = port
        self.capabilities = ("IMAP4REV1", "UIDPLUS", "IDLE")
        self.selected_readonly: bool | None = None
        self.logged_out = False
        self.commands: list[tuple[object, ...]] = []

    def login(self, user: str, password: str):
        return "OK", [b"Logged in"]

    def select(self, mailbox: str, readonly: bool = False):
        self.selected_readonly = readonly
        return "OK", [b"1"]

    def response(self, code: str):
        if code == "UIDVALIDITY":
            return "UIDVALIDITY", [b"424242"]
        return code, [None]

    def uid(self, command: str, *args):
        self.commands.append((command, *args))
        if command == "SEARCH":
            return "OK", [b"10 12"]
        if command == "FETCH" and args[1] == "(RFC822.SIZE)":
            return "OK", [b"1 (UID 10 RFC822.SIZE 42)"]
        if command == "FETCH" and args[1] == "(BODY.PEEK[])":
            return "OK", [(b"1 (UID 10 BODY[] {14})", b"Subject: test\n")]
        if command in {"STORE", "EXPUNGE"}:
            return "OK", [b"done"]
        raise AssertionError(f"Unexpected UID command: {command} {args}")

    def logout(self):
        self.logged_out = True
        return "BYE", [b"bye"]


def test_imap_client_handles_str_capabilities_and_readonly_safety(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    holder: dict[str, _StubIMAP4SSL] = {}

    def _factory(host, port, *, ssl_context=None, timeout=30):
        stub = _StubIMAP4SSL(host, port, ssl_context=ssl_context, timeout=timeout)
        holder["stub"] = stub
        return stub

    monkeypatch.setattr(imaplib, "IMAP4_SSL", _factory)

    client = ImapMailboxClient(
        host="imap.example.test",
        port=993,
        username="u",
        password="p",
        readonly=True,
    )
    with client as conn:
        assert holder["stub"].selected_readonly is True
        assert conn.get_uidvalidity() == 424242
        assert conn.list_uids() == [10, 12]
        fetched = conn.fetch_message(10, max_bytes=1024)
        assert fetched.raw_rfc822 == b"Subject: test\n"
        with pytest.raises(EmailIngestError, match="read-only"):
            conn.mark_deleted_and_expunge(10)

    assert holder["stub"].logged_out is True

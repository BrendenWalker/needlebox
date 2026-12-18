"""SMTP over TLS non-search email forwarder with loop prevention and safe inline forwarding."""

from __future__ import annotations

import smtplib
import ssl
from email import policy
from email.message import EmailMessage as StdEmailMessage
from email.parser import BytesParser
from email.utils import parseaddr

from app.config import Settings
from app.email_ingest.interfaces import ForwardingError

FORWARDED_HEADER = "X-Needlebox-Forwarded"


def _normalize_addr(value: str) -> str:
    _, addr = parseaddr(value or "")
    return addr.strip().lower()


def is_forwarding_loop(msg: StdEmailMessage, destination: str) -> bool:
    """Return True if forwarding this message would create a mail loop."""
    if msg.get(FORWARDED_HEADER):
        return True
    auto_submitted = (msg.get("Auto-Submitted") or "").strip().lower()
    if auto_submitted == "auto-generated" and "needlebox" in (msg.get("X-Mailer") or "").lower():
        return True
    dest_addr = _normalize_addr(destination)
    sender_addr = _normalize_addr(str(msg.get("From") or ""))
    if dest_addr and sender_addr and dest_addr == sender_addr:
        return True
    return False


def _extract_plain_body(raw_rfc822: bytes) -> tuple[str, str, str]:
    """Extract (date_header, message_id, plain_text_body) from raw RFC822 bytes."""
    try:
        orig = BytesParser(policy=policy.default).parsebytes(raw_rfc822)
    except Exception:
        return "", "", ""

    date_hdr = str(orig.get("Date") or "").strip()
    msg_id = str(orig.get("Message-ID") or "").strip()
    parts: list[str] = []
    if orig.is_multipart():
        for part in orig.walk():
            if part.is_multipart():
                continue
            if (part.get_content_disposition() or "").lower() == "attachment":
                continue
            if (part.get_content_type() or "").lower() == "text/plain":
                try:
                    content = part.get_content()
                    if isinstance(content, str) and content.strip():
                        parts.append(content.strip())
                except Exception:
                    pass
    else:
        try:
            content = orig.get_content()
            if isinstance(content, str) and content.strip():
                parts.append(content.strip())
        except Exception:
            pass

    return date_hdr, msg_id, "\n\n".join(parts)


def build_forwarded_email(
    *,
    raw_rfc822: bytes,
    from_address: str,
    destination: str,
    original_from: str,
    original_subject: str,
    attach_rfc822: bool = False,
) -> StdEmailMessage:
    """Build a loop-safe forwarded email preserving original headers and content.

    Defaults to inline forwarding (no `.eml` attachment filename) because many strict SMTP
    gateways (e.g., Exim/HostGator) reject `.eml` attachments with 550. The complete raw
    RFC822 original is always retained in SQLite.
    """
    fwd = StdEmailMessage()
    fwd["From"] = from_address
    fwd["To"] = destination
    clean_subject = (original_subject or "(no subject)").replace("\r", " ").replace("\n", " ")
    fwd["Subject"] = f"[Needlebox] Fwd: {clean_subject}"
    fwd[FORWARDED_HEADER] = "true"
    fwd["Auto-Submitted"] = "auto-generated"
    fwd["X-Mailer"] = "Needlebox"

    date_hdr, msg_id, plain_body = _extract_plain_body(raw_rfc822)
    header_lines = [
        "Needlebox forwarded a non-search email received by the dedicated mailbox.",
        "",
        "---------- Original Message ----------",
        f"From: {original_from}",
        f"Subject: {clean_subject}",
    ]
    if date_hdr:
        header_lines.append(f"Date: {date_hdr}")
    if msg_id:
        header_lines.append(f"Message-ID: {msg_id}")
    header_lines.append("--------------------------------------")
    header_lines.append("")
    if plain_body:
        header_lines.append(plain_body)
    else:
        header_lines.append("(No plain-text body; inspect the sanitized HTML in the Needlebox Inbox.)")
    header_lines.append("")

    fwd.set_content("\n".join(header_lines))

    if attach_rfc822 and raw_rfc822:
        fwd.add_attachment(
            raw_rfc822,
            maintype="message",
            subtype="rfc822",
            filename="original-message.eml",
        )
    return fwd


class SmtpForwarder:
    """TLS SMTP forwarder using Python standard library smtplib."""

    def __init__(
        self,
        *,
        host: str,
        port: int,
        username: str,
        password: str,
        use_starttls: bool = True,
        use_ssl: bool = False,
        attach_rfc822: bool = False,
        timeout: int = 30,
    ) -> None:
        self.host = host
        self.port = port
        self.username = username
        self.password = password
        self.use_starttls = use_starttls
        self.use_ssl = use_ssl
        self.attach_rfc822 = attach_rfc822
        self.timeout = timeout

    @classmethod
    def from_settings(cls, settings: Settings) -> SmtpForwarder:
        fwd = settings.email.forwarding
        return cls(
            host=fwd.smtp_host,
            port=fwd.smtp_port,
            username=settings.effective_smtp_username,
            password=settings.effective_smtp_password,
            use_starttls=fwd.smtp_starttls,
            use_ssl=fwd.smtp_ssl,
            attach_rfc822=fwd.attach_rfc822,
        )

    def forward_message(
        self,
        *,
        raw_rfc822: bytes,
        from_address: str,
        destination: str,
        original_from: str,
        original_subject: str,
    ) -> None:
        message = build_forwarded_email(
            raw_rfc822=raw_rfc822,
            from_address=from_address,
            destination=destination,
            original_from=original_from,
            original_subject=original_subject,
            attach_rfc822=self.attach_rfc822,
        )
        ssl_ctx = ssl.create_default_context()
        try:
            if self.use_ssl or self.port == 465:
                with smtplib.SMTP_SSL(
                    self.host, self.port, context=ssl_ctx, timeout=self.timeout
                ) as server:
                    server.login(self.username, self.password)
                    server.send_message(message, from_addr=from_address, to_addrs=[destination])
            else:
                with smtplib.SMTP(self.host, self.port, timeout=self.timeout) as server:
                    server.ehlo()
                    if self.use_starttls:
                        server.starttls(context=ssl_ctx)
                        server.ehlo()
                    server.login(self.username, self.password)
                    server.send_message(message, from_addr=from_address, to_addrs=[destination])
        except Exception as exc:
            raise ForwardingError(f"SMTP forwarding to {destination} failed: {exc}") from exc

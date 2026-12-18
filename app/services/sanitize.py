"""Untrusted HTML sanitization, URL validation, and safe attachment metadata helpers."""

from __future__ import annotations

import re
from urllib.parse import urlparse

import nh3

# Strict HTML allowlist for rendering untrusted email bodies:
# - Strips <script>, <style>, <iframe>, <object>, <form>, <svg>, and <img> (no remote tracking pixels).
_ALLOWED_TAGS: set[str] = {
    "a",
    "abbr",
    "b",
    "blockquote",
    "br",
    "code",
    "dd",
    "div",
    "dl",
    "dt",
    "em",
    "h1",
    "h2",
    "h3",
    "h4",
    "h5",
    "h6",
    "hr",
    "i",
    "li",
    "ol",
    "p",
    "pre",
    "small",
    "span",
    "strong",
    "table",
    "tbody",
    "td",
    "tfoot",
    "th",
    "thead",
    "tr",
    "u",
    "ul",
}

_ALLOWED_ATTRIBUTES: dict[str, set[str]] = {
    "a": {"href", "title"},
    "td": {"colspan", "rowspan"},
    "th": {"colspan", "rowspan"},
}

_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]+")


def sanitize_email_html(raw_html: str) -> str:
    """Sanitize untrusted email HTML using nh3 (Ammonia), blocking scripts and remote images."""
    if not raw_html:
        return ""
    return nh3.clean(
        raw_html,
        tags=_ALLOWED_TAGS,
        attributes=_ALLOWED_ATTRIBUTES,
        url_schemes={"http", "https", "mailto"},
        link_rel="noopener noreferrer",
        strip_comments=True,
    )


def is_safe_external_url(url: str | None) -> bool:
    """Allow only http/https external URLs with a non-empty host."""
    if not url:
        return False
    try:
        parsed = urlparse(url.strip())
    except ValueError:
        return False
    return parsed.scheme in {"http", "https"} and bool(parsed.netloc)


def sanitize_attachment_name(filename: str | None) -> str:
    """Normalize attachment display names so path traversal characters are never surfaced."""
    if not filename:
        return "unnamed-attachment"
    # Strip any directory components (both POSIX and Windows separators).
    leaf = filename.replace("\\", "/").split("/")[-1]
    leaf = _CONTROL_CHARS_RE.sub("", leaf).strip()
    leaf = leaf.replace("..", "_")
    return leaf[:200] or "unnamed-attachment"

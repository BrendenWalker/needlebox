"""Fail-safe email classification separating Craigslist search alerts from correspondence."""

from __future__ import annotations

import re
from email.message import EmailMessage as StdEmailMessage
from email.utils import parseaddr

from app.models import EmailClassification
from app.parsing.url_utils import extract_craigslist_url_info

_URL_RE = re.compile(r"https?://[^\s<>\"'\)\]]+", re.IGNORECASE)

# Explicit Craigslist account / administrative email signals (must NEVER be treated as search alerts).
# Note: Do NOT match `accounts.craigslist.org/savesearch/...`, which appears in every search alert footer.
_CL_ADMIN_PATTERNS = (
    re.compile(r"\bcraigslist account sign[- ]?up\b", re.IGNORECASE),
    re.compile(r"\bcomplete (?:your )?(?:craigslist )?account\b", re.IGNORECASE),
    re.compile(r"\bverify your (?:email|account)\b", re.IGNORECASE),
    re.compile(r"\bconfirm your (?:email|account)\b", re.IGNORECASE),
    re.compile(r"\bemail verification\b", re.IGNORECASE),
    re.compile(r"\baccount verification\b", re.IGNORECASE),
    re.compile(r"\breset your password\b", re.IGNORECASE),
    re.compile(r"\bpassword reset\b", re.IGNORECASE),
    re.compile(r"\btwo[- ]factor\b", re.IGNORECASE),
    re.compile(r"\bsecurity code\b", re.IGNORECASE),
    re.compile(r"\blogin alert\b", re.IGNORECASE),
    re.compile(r"\bpublish/edit/delete\b", re.IGNORECASE),
    re.compile(r"\bpost/edit/delete\b", re.IGNORECASE),
    re.compile(r"\bposting confirmation\b", re.IGNORECASE),
    re.compile(r"\bflagged for removal\b", re.IGNORECASE),
    re.compile(r"\bterms of use\b", re.IGNORECASE),
    re.compile(r"www\.craigslist\.org/account/", re.IGNORECASE),
    re.compile(r"accounts\.craigslist\.org/(?:login|pass|signup)", re.IGNORECASE),
)

# Explicit saved-search alert subject patterns (including real 2026 "(32 new results) enclosed").
_SEARCH_ALERT_SUBJECT_PATTERNS = (
    re.compile(r"^\(\d+\s+new results?\)\s+", re.IGNORECASE),
    re.compile(r"\bnew results? for\b", re.IGNORECASE),
    re.compile(r"\bsaved search\b", re.IGNORECASE),
    re.compile(r"\bsearch alert\b", re.IGNORECASE),
    re.compile(r"\bnew postings?\s+(?:matching|for)\b", re.IGNORECASE),
    re.compile(r"\bcraigslist alert\b", re.IGNORECASE),
)

_SEARCH_ALERT_SENDERS = {
    "alerts@alerts.craigslist.org",
    "alerts@craigslist.org",
    "search@craigslist.org",
    "savedsearch@craigslist.org",
    "automated@craigslist.org",
    "noreply@craigslist.org",
}

_SELLER_RELAY_DOMAINS = (
    "reply.craigslist.org",
    "sale.craigslist.org",
    "hous.craigslist.org",
    "serv.craigslist.org",
    "job.craigslist.org",
)


def _sender_address(msg: StdEmailMessage) -> str:
    _, addr = parseaddr(str(msg.get("From") or ""))
    return addr.strip().lower()


def _is_craigslist_domain(addr: str) -> bool:
    if "@" not in addr:
        return False
    domain = addr.split("@", 1)[1].lower()
    return domain == "craigslist.org" or domain.endswith(".craigslist.org")


def _is_alerts_subdomain(addr: str) -> bool:
    if "@" not in addr:
        return False
    domain = addr.split("@", 1)[1].lower()
    return domain == "alerts.craigslist.org"


def _is_seller_relay_domain(addr: str) -> bool:
    if "@" not in addr:
        return False
    domain = addr.split("@", 1)[1].lower()
    return domain in _SELLER_RELAY_DOMAINS or any(
        domain.endswith(f".{relay}") for relay in _SELLER_RELAY_DOMAINS
    )


def _has_craigslist_listing_url(text: str) -> bool:
    for match in _URL_RE.finditer(text):
        if extract_craigslist_url_info(match.group(0)) is not None:
            return True
    return False


def classify_email(
    *,
    msg: StdEmailMessage,
    plain_text: str | None,
    raw_html: str | None,
) -> EmailClassification:
    """Classify an incoming message conservatively; ambiguous messages stay visible in the inbox."""
    sender = _sender_address(msg)
    subject = str(msg.get("Subject") or "")
    body_blob = "\n".join(part for part in (subject, plain_text or "", raw_html or "") if part)

    # 1. Seller relay correspondence (e.g., <hash>@sale.craigslist.org) -> always forward & display.
    if _is_seller_relay_domain(sender):
        return EmailClassification.SELLER_CORRESPONDENCE

    # 2. Craigslist account / admin notices -> ALWAYS forward & display, never treat as search alert.
    is_cl_sender = _is_craigslist_domain(sender)
    if is_cl_sender and any(p.search(body_blob) for p in _CL_ADMIN_PATTERNS):
        return EmailClassification.CL_ADMIN

    # 3. Search notification requires explicit alert signals (never sender-domain alone!).
    subject_matches_alert = any(p.search(subject) for p in _SEARCH_ALERT_SUBJECT_PATTERNS)
    list_unsub = str(msg.get("List-Unsubscribe") or "").lower()
    has_savesearch_unsub = "craigslist.org/savesearch/unsubscribe" in list_unsub
    has_cl_unsub = "craigslist.org" in list_unsub
    has_listing_urls = _has_craigslist_listing_url(body_blob)
    is_alert_sender = sender in _SEARCH_ALERT_SENDERS or _is_alerts_subdomain(sender)

    if is_cl_sender and (
        has_savesearch_unsub
        or (subject_matches_alert and (has_listing_urls or is_alert_sender or has_cl_unsub))
        or (is_alert_sender and has_listing_urls)
        or (has_cl_unsub and has_listing_urls)
    ):
        return EmailClassification.SEARCH_NOTIFICATION

    # 4. Any other Craigslist email fails safely to CL_ADMIN so the user never misses it.
    if is_cl_sender:
        return EmailClassification.CL_ADMIN

    # 5. Replies referencing a Craigslist listing or Re:/Fwd: from non-CL senders -> seller correspondence.
    if re.match(r"^\s*(re|fwd?):", subject, re.IGNORECASE) and (
        "craigslist" in body_blob.lower() or has_listing_urls
    ):
        return EmailClassification.SELLER_CORRESPONDENCE

    return EmailClassification.UNRECOGNIZED

"""Opt-in, SSRF-hardened Craigslist listing page fetcher and plain-text extractor."""

from __future__ import annotations

import ipaddress
import json
import logging
import re
import socket
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal

from bs4 import BeautifulSoup
from sqlalchemy import or_, select
from sqlalchemy.orm import Session, sessionmaker

from app.models import (
    Listing,
    ListingAvailabilityStatus,
    ListingReviewStatus,
    PageFetchStatus,
    utc_now,
)
from app.parsing.url_utils import extract_craigslist_url_info, extract_seller_type_from_url

logger = logging.getLogger(__name__)

# ponytail: hardcoded politeness defaults (10 pages/poll, 2.5s delay, max 3 auto retries) avoid
# extra .env tuning knobs; promote to ListingsConfig env fields if users need per-inbox tuning.
DEFAULT_MAX_PAGES_PER_BATCH = 10
DEFAULT_DELAY_SECONDS = 2.5
DEFAULT_MAX_AUTO_ATTEMPTS = 3
DEFAULT_TIMEOUT_SECONDS = 10.0
MAX_REDIRECTS = 5
MAX_RESPONSE_BYTES = 1 * 1024 * 1024  # 1 MiB hard cap
MAX_PAGE_TEXT_CHARS = 16_000

_USER_AGENT = "Mozilla/5.0 (compatible; Needlebox/0.2; +https://github.com/BrendenWalker/needlebox)"
_ALLOWED_CONTENT_TYPES = ("text/html", "application/xhtml+xml", "text/plain")
_EXPIRED_MARKERS = (
    "this posting has been deleted",
    "this posting has expired",
    "this posting has been flagged for removal",
    "page not found",
)
_BLOCKED_MARKERS = (
    "your request has been blocked",
    "blocked automatically",
    "access denied",
    "please verify you are a human",
    "captcha",
)
_SKIP_REVIEW_STATUSES = {
    ListingReviewStatus.REJECTED.value,
    ListingReviewStatus.ARCHIVED.value,
    ListingReviewStatus.SOLD.value,
    ListingReviewStatus.PURCHASED.value,
    ListingReviewStatus.UNAVAILABLE.value,
}
_QR_PREFIX_RE = re.compile(r"^\s*QR Code Link to This Post\s*", re.IGNORECASE)
_MULTI_BLANK_RE = re.compile(r"\n{3,}")


class UnsafeFetchUrlError(ValueError):
    """Raised when a target URL or redirect hop violates Craigslist/SSRF allowlist rules."""


@dataclass(frozen=True)
class PageFetchOutcome:
    status: Literal["fetched", "expired", "blocked", "failed"]
    page_text: str | None = None
    seller_type: str | None = None
    error: str | None = None
    http_status: int | None = None


@dataclass
class PageBatchStats:
    attempted: int = 0
    fetched: int = 0
    expired: int = 0
    blocked: int = 0
    failed: int = 0
    circuit_broken: bool = False


PageFetcherFn = Callable[[str], PageFetchOutcome]


def validate_craigslist_fetch_url(
    url: str,
    *,
    resolve_host: Callable[[str, int], list[str]] | None = None,
) -> str:
    """Validate that a URL is an HTTPS Craigslist listing link resolving solely to global IPs."""
    raw_parsed = urllib.parse.urlparse((url or "").strip())
    if raw_parsed.scheme.lower() != "https" or not raw_parsed.hostname:
        raise UnsafeFetchUrlError("Only HTTPS Craigslist URLs may be retrieved.")
    if raw_parsed.port not in (None, 443):
        raise UnsafeFetchUrlError("Only standard HTTPS port 443 is permitted.")

    url_info = extract_craigslist_url_info(url)
    if url_info is None:
        raise UnsafeFetchUrlError("URL is not an allowed Craigslist listing link.")

    parsed = urllib.parse.urlparse(url_info.canonical_url)
    if parsed.scheme.lower() != "https" or not parsed.hostname:
        raise UnsafeFetchUrlError("Only HTTPS Craigslist URLs may be retrieved.")

    port = parsed.port or 443
    if port != 443:
        raise UnsafeFetchUrlError("Only standard HTTPS port 443 is permitted.")

    hostname = parsed.hostname
    if resolve_host is not None:
        ips = resolve_host(hostname, port)
    else:
        try:
            infos = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
        except OSError as exc:
            raise UnsafeFetchUrlError(f"DNS lookup failed for {hostname}: {exc}") from exc
        ips = [str(info[4][0]) for info in infos if info[4]]

    if not ips:
        raise UnsafeFetchUrlError(f"No IP addresses resolved for {hostname}.")

    for ip_str in ips:
        try:
            ip_obj = ipaddress.ip_address(ip_str)
        except ValueError as exc:
            raise UnsafeFetchUrlError(f"Invalid resolved IP address: {ip_str}") from exc
        if not ip_obj.is_global:
            raise UnsafeFetchUrlError(f"Blocked non-public destination IP ({ip_str}).")

    return url_info.canonical_url


class _SafeCraigslistRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Enforce Craigslist allowlist, global IP check, and max hop cap on every redirect."""

    def __init__(
        self,
        *,
        max_redirects: int = MAX_REDIRECTS,
        resolve_host: Callable[[str, int], list[str]] | None = None,
    ) -> None:
        super().__init__()
        self._max_redirects = max_redirects
        self._resolve_host = resolve_host
        self._count = 0

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> urllib.request.Request | None:
        self._count += 1
        if self._count > self._max_redirects:
            raise UnsafeFetchUrlError(f"Exceeded maximum redirect limit ({self._max_redirects}).")
        absolute_next = urllib.parse.urljoin(req.full_url, newurl)
        validated_next = validate_craigslist_fetch_url(
            absolute_next, resolve_host=self._resolve_host
        )
        return super().redirect_request(req, fp, code, msg, headers, validated_next)


def _extract_seller_type_from_soup(
    soup: BeautifulSoup, *, final_url: str | None = None
) -> str | None:
    """Determine 'owner' or 'dealer' from redirect URL, canonical link, or Craigslist breadcrumbs."""
    if final_url:
        from_final = extract_seller_type_from_url(final_url)
        if from_final:
            return from_final

    for link in soup.find_all("link", rel=True):
        rels = link.get("rel") or []
        if isinstance(rels, str):
            rels = [rels]
        if any(str(r).lower() == "canonical" for r in rels):
            href = str(link.get("href") or "").strip()
            from_canonical = extract_seller_type_from_url(href)
            if from_canonical:
                return from_canonical

    for crumb in soup.select("li.crumb.category, .breadcrumbs li.category, .breadcrumbs a"):
        anchor = crumb if crumb.name == "a" else crumb.find("a", href=True)
        if anchor and anchor.get("href"):
            abs_href = urllib.parse.urljoin("https://www.craigslist.org", str(anchor["href"]).strip())
            from_crumb_url = extract_seller_type_from_url(abs_href)
            if from_crumb_url:
                return from_crumb_url

        text_lower = " ".join(crumb.get_text(" ", strip=True).lower().split())
        has_dealer = "by dealer" in text_lower
        has_owner = "by owner" in text_lower
        if has_dealer and not has_owner:
            return "dealer"
        if has_owner and not has_dealer:
            return "owner"

    return None


def extract_craigslist_page_details(
    html_text: str, *, final_url: str | None = None
) -> tuple[str | None, bool, bool, str | None]:
    """Extract clean plain description + attributes and seller_type from Craigslist HTML.

    Returns (plain_text, is_expired, is_blocked, seller_type). Raw HTML is never returned or persisted.
    """
    soup = BeautifulSoup(html_text, "html.parser")
    seller_type = _extract_seller_type_from_soup(soup, final_url=final_url)

    # Grab JSON-LD description before removing <script> tags (useful fallback if DOM changes).
    json_ld_desc: str | None = None
    for script in soup.find_all("script", attrs={"type": "application/ld+json"}):
        raw_json = script.string or script.get_text() or ""
        try:
            data = json.loads(raw_json)
        except (TypeError, ValueError):
            continue
        candidates = data if isinstance(data, list) else [data]
        for entry in candidates:
            if isinstance(entry, dict) and isinstance(entry.get("description"), str):
                desc = entry["description"].strip()
                if desc:
                    json_ld_desc = desc
                    break
        if json_ld_desc:
            break

    meta_desc: str | None = None
    meta_tag = soup.find("meta", attrs={"name": "description"})
    if meta_tag and meta_tag.get("content"):
        meta_desc = str(meta_tag["content"]).strip() or None

    # Check expired/removed banner before stripping.
    if soup.select_one(".removed, #has_been_removed"):
        return None, True, False, None

    for tag in soup(["script", "style", "noscript", "iframe", "svg"]):
        tag.decompose()
    for tag in soup.select(".print-information"):
        tag.decompose()

    full_lower = soup.get_text(" ", strip=True).lower()
    if any(marker in full_lower for marker in _EXPIRED_MARKERS) and not soup.select_one("#postingbody"):
        return None, True, False, None
    if any(marker in full_lower for marker in _BLOCKED_MARKERS) and not soup.select_one("#postingbody"):
        return None, False, True, None

    sections: list[str] = []

    body_el = soup.select_one("#postingbody")
    body_text = ""
    if body_el is not None:
        raw_body = body_el.get_text("\n", strip=True)
        body_text = _QR_PREFIX_RE.sub("", raw_body).strip()
    elif json_ld_desc:
        body_text = json_ld_desc
    elif meta_desc:
        body_text = meta_desc

    if body_text:
        sections.append(body_text)

    # Extract structured attribute pills (e.g., "condition: excellent", "size / dimensions: 6x12").
    attrs: list[str] = []
    seen_attrs: set[str] = set()
    for group in soup.select(".attrgroup"):
        for item in group.select("span, div.attr"):
            # Skip wrapper divs if child spans carry the actual values.
            if item.name == "div" and item.find("span"):
                text = " ".join(item.get_text(" ", strip=True).split())
            elif item.name == "span" and item.parent and "attr" in (item.parent.get("class") or []):
                continue
            else:
                text = " ".join(item.get_text(" ", strip=True).split())
            if not text or len(text) > 160:
                continue
            key = text.lower()
            if key in seen_attrs:
                continue
            seen_attrs.add(key)
            attrs.append(text)

    if attrs:
        sections.append("Attributes:\n" + "\n".join(f"- {line}" for line in attrs))

    combined = "\n\n".join(sections).strip()
    combined = _MULTI_BLANK_RE.sub("\n\n", combined)
    if not combined:
        return None, False, False, seller_type

    return combined[:MAX_PAGE_TEXT_CHARS], False, False, seller_type


def extract_craigslist_page_text(html_text: str) -> tuple[str | None, bool, bool]:
    """Extract clean plain description + attributes from Craigslist HTML.

    Returns (plain_text, is_expired, is_blocked). Raw HTML is never returned or persisted.
    """
    text, is_expired, is_blocked, _ = extract_craigslist_page_details(html_text)
    return text, is_expired, is_blocked


def fetch_craigslist_page_http(
    url: str,
    *,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    max_bytes: int = MAX_RESPONSE_BYTES,
    resolve_host: Callable[[str, int], list[str]] | None = None,
) -> PageFetchOutcome:
    """Retrieve a single Craigslist listing page over HTTPS with strict SSRF & size guards."""
    try:
        safe_url = validate_craigslist_fetch_url(url, resolve_host=resolve_host)
    except UnsafeFetchUrlError as exc:
        return PageFetchOutcome(status="failed", error=str(exc))

    ssl_ctx = ssl.create_default_context()
    redirect_handler = _SafeCraigslistRedirectHandler(resolve_host=resolve_host)
    opener = urllib.request.build_opener(
        urllib.request.HTTPSHandler(context=ssl_ctx),
        redirect_handler,
    )
    req = urllib.request.Request(
        safe_url,
        method="GET",
        headers={
            "User-Agent": _USER_AGENT,
            "Accept": "text/html,application/xhtml+xml;q=0.9,text/plain;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
            "Cache-Control": "no-cache",
        },
    )

    try:
        with opener.open(req, timeout=timeout) as resp:
            http_status = int(getattr(resp, "status", 200) or 200)
            final_url = resp.geturl() if hasattr(resp, "geturl") else safe_url
            content_type = (resp.headers.get_content_type() or "").lower()
            if content_type and not any(content_type.startswith(ct) for ct in _ALLOWED_CONTENT_TYPES):
                return PageFetchOutcome(
                    status="failed",
                    http_status=http_status,
                    error=f"Unsupported Content-Type: {content_type}",
                )

            raw_bytes = resp.read(max_bytes + 1)
            if len(raw_bytes) > max_bytes:
                return PageFetchOutcome(
                    status="failed",
                    http_status=http_status,
                    error=f"Response exceeded {max_bytes // 1024} KiB limit.",
                )

            charset = resp.headers.get_content_charset() or "utf-8"
            html_text = raw_bytes.decode(charset, errors="replace")
    except UnsafeFetchUrlError as exc:
        return PageFetchOutcome(status="failed", error=str(exc))
    except urllib.error.HTTPError as exc:
        code = int(exc.code)
        if code in (404, 410):
            return PageFetchOutcome(
                status="expired",
                http_status=code,
                error=f"Listing returned HTTP {code} (expired or removed).",
            )
        if code in (403, 429):
            return PageFetchOutcome(
                status="blocked",
                http_status=code,
                error=f"Craigslist returned HTTP {code} (rate-limited or blocked).",
            )
        return PageFetchOutcome(
            status="failed",
            http_status=code,
            error=f"HTTP error {code}: {exc.reason}",
        )
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return PageFetchOutcome(status="failed", error=f"Network error: {exc}")

    page_text, is_expired, is_blocked, seller_type = extract_craigslist_page_details(
        html_text, final_url=final_url
    )
    if is_expired:
        return PageFetchOutcome(
            status="expired",
            http_status=http_status,
            error="Listing page indicates the posting was deleted or expired.",
        )
    if is_blocked:
        return PageFetchOutcome(
            status="blocked",
            http_status=http_status,
            error="Craigslist returned a bot-block / challenge page.",
        )
    if not page_text:
        return PageFetchOutcome(
            status="failed",
            seller_type=seller_type,
            http_status=http_status,
            error="Page loaded but no listing description could be extracted.",
        )

    return PageFetchOutcome(
        status="fetched",
        page_text=page_text,
        seller_type=seller_type,
        http_status=http_status,
    )


def fetch_listing_page(
    session: Session,
    listing_id: int,
    *,
    fetcher: PageFetcherFn | None = None,
    force: bool = False,
) -> PageFetchOutcome:
    """Fetch and persist one listing's page text without holding SQLite write locks during HTTP."""
    listing = session.get(Listing, listing_id)
    if listing is None:
        raise ValueError(f"Listing #{listing_id} not found")

    if not force and listing.page_fetch_status == PageFetchStatus.MANUAL.value:
        return PageFetchOutcome(status="fetched", page_text=listing.page_text)

    url = listing.canonical_url
    active_fetcher = fetcher or fetch_craigslist_page_http
    outcome = active_fetcher(url)

    now = utc_now()
    listing.page_fetch_attempts = int(listing.page_fetch_attempts or 0) + 1
    listing.page_fetched_at_utc = now
    listing.page_fetch_status = outcome.status
    listing.page_fetch_error = outcome.error[:1000] if outcome.error else None

    if outcome.status == PageFetchStatus.FETCHED.value and outcome.page_text:
        listing.page_text = outcome.page_text[:MAX_PAGE_TEXT_CHARS]
        if listing.availability_status == ListingAvailabilityStatus.UNKNOWN.value:
            listing.availability_status = ListingAvailabilityStatus.ACTIVE.value
    elif outcome.status == PageFetchStatus.EXPIRED.value:
        listing.availability_status = ListingAvailabilityStatus.EXPIRED.value

    if outcome.seller_type:
        listing.seller_type = outcome.seller_type

    listing.updated_at_utc = now
    session.commit()
    return outcome


def _interruptible_sleep(seconds: float, stop_check: Callable[[], bool] | None) -> bool:
    """Sleep up to `seconds`, waking early if stop_check() becomes True. Returns True if stopped."""
    if seconds <= 0:
        return bool(stop_check and stop_check())
    deadline = time.monotonic() + seconds
    while True:
        if stop_check and stop_check():
            return True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        time.sleep(min(0.25, remaining))


def fetch_pending_listing_pages(
    session_factory: sessionmaker[Session],
    *,
    max_pages: int = DEFAULT_MAX_PAGES_PER_BATCH,
    delay_seconds: float = DEFAULT_DELAY_SECONDS,
    max_attempts: int = DEFAULT_MAX_AUTO_ATTEMPTS,
    fetcher: PageFetcherFn | None = None,
    stop_check: Callable[[], bool] | None = None,
) -> PageBatchStats:
    """Fetch pending active listing pages politely, stopping immediately on HTTP 403/429."""
    stats = PageBatchStats()
    # ponytail: already-fetched /view/d/ listings with seller_type=None are not auto-re-fetched in
    # background to stay polite to Craigslist; click "Fetch Page Now" on detail view to backfill.
    with session_factory() as session:
        candidate_ids = list(
            session.execute(
                select(Listing.id)
                .where(
                    Listing.review_status.not_in(_SKIP_REVIEW_STATUSES),
                    or_(
                        Listing.page_fetch_status.is_(None),
                        Listing.page_fetch_status.in_(
                            [PageFetchStatus.FAILED.value, PageFetchStatus.BLOCKED.value]
                        ),
                    ),
                    Listing.page_fetch_attempts < max_attempts,
                )
                .order_by(Listing.first_seen_at_utc.desc(), Listing.id.desc())
                .limit(max_pages)
            )
            .scalars()
            .all()
        )

    for idx, lid in enumerate(candidate_ids):
        if stop_check and stop_check():
            break
        if idx > 0 and _interruptible_sleep(delay_seconds, stop_check):
            break

        with session_factory() as session:
            outcome = fetch_listing_page(session, lid, fetcher=fetcher, force=False)

        stats.attempted += 1
        if outcome.status == PageFetchStatus.FETCHED.value:
            stats.fetched += 1
        elif outcome.status == PageFetchStatus.EXPIRED.value:
            stats.expired += 1
        elif outcome.status == PageFetchStatus.BLOCKED.value:
            stats.blocked += 1
            stats.circuit_broken = True
            logger.warning(
                "Page retrieval circuit breaker tripped on listing_id=%s (%s); pausing batch.",
                lid,
                outcome.error,
            )
            break
        else:
            stats.failed += 1

    return stats

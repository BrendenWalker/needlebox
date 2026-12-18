"""Decoupled parser for Craigslist saved-search notification emails (HTML, plain-text, multipart)."""

from __future__ import annotations

import html
import re
from email.message import EmailMessage as StdEmailMessage

from bs4 import BeautifulSoup, Tag

from app.parsing.base import ParsedListing, ParseResult
from app.parsing.url_utils import (
    NormalizedCraigslistUrl,
    extract_craigslist_url_info,
    extract_search_area_region,
    extract_seller_type_from_url,
)

_URL_RE = re.compile(r"https?://[^\s<>\"'\)\]]+", re.IGNORECASE)
_PRICE_RE = re.compile(r"\$\s?(\d{1,3}(?:,\d{3})+|\d+)(?:\.\d{2})?")
_LOCATION_RE = re.compile(r"\(([^()]{2,80})\)\s*$")
_INLINE_LOCATION_RE = re.compile(r"\(([^()]{2,80})\)")
_WHITESPACE_RE = re.compile(r"\s+")
_DIVIDER_RE = re.compile(r"^[=\-_*\s]{5,}$")

# Real 2026 Craigslist subject: "(32 new results) enclosed" or "(0 new results) enclosed"
_COUNT_SUBJECT_RE = re.compile(r"^\((\d+)\s+new results?\)\s+(.+?)\s*$", re.IGNORECASE)

_SUBJECT_SEARCH_PATTERNS = (
    re.compile(r'new results? for\s*[:\-]?\s*["\']?(.+?)["\']?\s*$', re.IGNORECASE),
    re.compile(r'saved search\s*[:\-]?\s*["\']?(.+?)["\']?\s*$', re.IGNORECASE),
    re.compile(r'craigslist(?:\s+search)?\s+alert\s*[:\-]?\s*["\']?(.+?)["\']?\s*$', re.IGNORECASE),
    re.compile(r'new postings?\s+(?:matching|for)\s*[:\-]?\s*["\']?(.+?)["\']?\s*$', re.IGNORECASE),
)

_NOISE_ANCHOR_TEXTS = {
    "view",
    "view listing",
    "open",
    "click here",
    "see listing",
    "more",
    "image",
    "photo",
}


def _clean_text(value: str | None) -> str:
    if not value:
        return ""
    return _WHITESPACE_RE.sub(" ", html.unescape(value)).strip()


def _parse_price(text: str) -> int | None:
    match = _PRICE_RE.search(text)
    if not match:
        return None
    raw_digits = match.group(1).replace(",", "")
    try:
        return int(raw_digits)
    except ValueError:
        return None


def _extract_location(text: str) -> str | None:
    match = _LOCATION_RE.search(text)
    if match:
        candidate = _clean_text(match.group(1))
        if candidate and not candidate.startswith("$") and len(candidate) <= 80:
            return candidate
    for match in reversed(list(_INLINE_LOCATION_RE.finditer(text))):
        candidate = _clean_text(match.group(1))
        if (
            candidate
            and not candidate.startswith("$")
            and not candidate.isdigit()
            and len(candidate) <= 80
        ):
            return candidate
    return None


def _strip_price_and_location(title: str, location: str | None) -> str:
    cleaned = _PRICE_RE.sub("", title)
    if location:
        cleaned = re.sub(rf"\(\s*{re.escape(location)}\s*\)", "", cleaned)
    cleaned = re.sub(r"[\s\-–—|:]+$", "", cleaned)
    cleaned = re.sub(r"^[\s\-–—|:•*]+", "", cleaned)
    return _clean_text(cleaned)


def _extract_subject_metadata(subject: str) -> tuple[str | None, int | None]:
    clean_subject = _clean_text(subject)
    if not clean_subject:
        return None, None
    count_match = _COUNT_SUBJECT_RE.match(clean_subject)
    if count_match:
        return _clean_text(count_match.group(2))[:250], int(count_match.group(1))
    for pattern in _SUBJECT_SEARCH_PATTERNS:
        match = pattern.search(clean_subject)
        if match:
            name = _clean_text(match.group(1))
            if name:
                return name[:250], None
    return None, None


def _extract_area_region_from_body(plain_text: str | None, raw_html: str | None) -> str | None:
    blob = "\n".join(part for part in (raw_html or "", plain_text or "") if part)
    for match in _URL_RE.finditer(blob):
        region = extract_search_area_region(match.group(0))
        if region:
            return region
    return None


def _extract_search_seller_type_from_body(plain_text: str | None, raw_html: str | None) -> str | None:
    """Return 'owner' or 'dealer' only if saved-search footer links unambiguously specify one."""
    blob = "\n".join(part for part in (raw_html or "", plain_text or "") if part)
    found: set[str] = set()
    for match in _URL_RE.finditer(blob):
        raw_url = html.unescape(match.group(0))
        if "/search/" not in raw_url.lower():
            continue
        seller = extract_seller_type_from_url(raw_url)
        if seller:
            found.add(seller)
    if len(found) == 1:
        return next(iter(found))
    return None


class CraigslistNotificationParser:
    """Parses plain-text, HTML, and multipart Craigslist saved-search notifications."""

    def parse(
        self,
        *,
        msg: StdEmailMessage,
        plain_text: str | None,
        raw_html: str | None,
    ) -> ParseResult:
        subject = _clean_text(str(msg.get("Subject") or ""))
        search_name, expected_count = _extract_subject_metadata(subject)
        search_area_region = _extract_area_region_from_body(plain_text, raw_html)
        search_seller_type = _extract_search_seller_type_from_body(plain_text, raw_html)
        warnings: list[str] = []

        # Merge listings keyed by external_id (or canonical_url fallback) so duplicate links
        # inside a single email (e.g., thumbnail + title anchor or HTML + plain text) combine cleanly.
        merged: dict[str, ParsedListing] = {}
        order: list[str] = []

        if raw_html:
            for item in self._parse_html(
                raw_html,
                search_name=search_name,
                fallback_region=search_area_region,
                fallback_seller_type=search_seller_type,
            ):
                self._merge_item(merged, order, item)

        if plain_text:
            for item in self._parse_plain_text(
                plain_text,
                search_name=search_name,
                fallback_region=search_area_region,
                fallback_seller_type=search_seller_type,
            ):
                self._merge_item(merged, order, item)

        listings = [merged[k] for k in order]
        primary_region = search_area_region or next(
            (item.region for item in listings if item.region), None
        )
        if not listings and expected_count != 0:
            warnings.append("No valid Craigslist listing URLs found in notification")

        return ParseResult(
            listings=listings,
            search_name=search_name,
            region=primary_region,
            expected_count=expected_count,
            warnings=warnings,
        )

    @staticmethod
    def _merge_item(
        merged: dict[str, ParsedListing],
        order: list[str],
        candidate: ParsedListing,
    ) -> None:
        key = candidate.external_id or candidate.canonical_url
        existing = merged.get(key)
        if existing is None:
            merged[key] = candidate
            order.append(key)
            return

        # Keep whichever representation has richer real data without fabricating values.
        title = existing.title
        if (
            (not title or title.startswith("http") or title.lower() in _NOISE_ANCHOR_TEXTS)
            and candidate.title
            and not candidate.title.startswith("http")
        ):
            title = candidate.title

        merged[key] = ParsedListing(
            external_id=existing.external_id or candidate.external_id,
            canonical_url=existing.canonical_url,
            observed_url=existing.observed_url,
            title=title,
            asking_price=(
                existing.asking_price
                if existing.asking_price is not None
                else candidate.asking_price
            ),
            location=existing.location or candidate.location,
            region=existing.region or candidate.region,
            seller_type=existing.seller_type or candidate.seller_type,
            excerpt=existing.excerpt or candidate.excerpt,
            posting_date_utc=existing.posting_date_utc or candidate.posting_date_utc,
            search_name=existing.search_name or candidate.search_name,
        )

    def _parse_html(
        self,
        raw_html: str,
        *,
        search_name: str | None,
        fallback_region: str | None,
        fallback_seller_type: str | None = None,
    ) -> list[ParsedListing]:
        soup = BeautifulSoup(raw_html, "html.parser")
        results: list[ParsedListing] = []

        for anchor in soup.find_all("a", href=True):
            href = str(anchor.get("href") or "")
            url_info = extract_craigslist_url_info(href)
            if url_info is None:
                continue

            anchor_text = _clean_text(anchor.get_text(" ", strip=True))
            # For pure thumbnail links (<a ...><img title="..."></a>), use img title only as fallback.
            if not anchor_text:
                img = anchor.find("img")
                if isinstance(img, Tag):
                    anchor_text = _clean_text(str(img.get("title") or img.get("alt") or ""))

            context_text = self._extract_anchor_context(anchor)

            price = _parse_price(anchor_text)
            if price is None:
                price = _parse_price(context_text)

            location = _extract_location(anchor_text) or _extract_location(context_text)

            raw_title = anchor_text
            if not raw_title or raw_title.lower() in _NOISE_ANCHOR_TEXTS or raw_title.startswith("http"):
                raw_title = context_text

            title = _strip_price_and_location(raw_title, location) or raw_title or url_info.canonical_url

            excerpt: str | None = None
            if context_text and len(context_text) > len(title) + 30:
                cleaned_ctx = _clean_text(context_text)
                if cleaned_ctx != title:
                    excerpt = cleaned_ctx[:500]

            results.append(
                ParsedListing(
                    external_id=url_info.external_id,
                    canonical_url=url_info.canonical_url,
                    observed_url=url_info.observed_url,
                    title=title[:500],
                    asking_price=price,
                    location=location,
                    region=url_info.region or fallback_region,
                    seller_type=url_info.seller_type or fallback_seller_type,
                    excerpt=excerpt,
                    search_name=search_name,
                )
            )
        return results

    @staticmethod
    def _extract_anchor_context(anchor: Tag) -> str:
        """Walk up to the nearest list/table/block container to find adjacent price & location."""
        for parent in anchor.parents:
            if not isinstance(parent, Tag):
                break
            if parent.name in {"li", "tr", "p", "div", "article", "section"}:
                text = _clean_text(parent.get_text(" ", strip=True))
                # Avoid grabbing the entire email body if the notification wraps everything in one div.
                if 0 < len(text) <= 450:
                    return text
                break
        return _clean_text(anchor.get_text(" ", strip=True))

    def _parse_plain_text(
        self,
        plain_text: str,
        *,
        search_name: str | None,
        fallback_region: str | None,
        fallback_seller_type: str | None = None,
    ) -> list[ParsedListing]:
        lines = [line.rstrip() for line in plain_text.splitlines()]
        results: list[ParsedListing] = []

        for idx, line in enumerate(lines):
            for match in _URL_RE.finditer(line):
                url_info: NormalizedCraigslistUrl | None = extract_craigslist_url_info(match.group(0))
                if url_info is None:
                    continue

                same_line_text = _clean_text(line.replace(match.group(0), ""))

                prev_line_text = ""
                if idx > 0:
                    prev_candidate = _clean_text(lines[idx - 1])
                    if (
                        prev_candidate
                        and not _DIVIDER_RE.match(prev_candidate)
                        and not _URL_RE.search(prev_candidate)
                    ):
                        prev_line_text = prev_candidate

                next_line_text = ""
                if idx + 1 < len(lines):
                    next_candidate = _clean_text(lines[idx + 1])
                    if (
                        next_candidate
                        and not _DIVIDER_RE.match(next_candidate)
                        and not _URL_RE.search(next_candidate)
                    ):
                        next_line_text = next_candidate

                combined = _clean_text(
                    " ".join(part for part in (prev_line_text, same_line_text) if part)
                )
                price = _parse_price(combined)
                if price is None and next_line_text:
                    price = _parse_price(next_line_text)

                location = _extract_location(combined)
                if location is None and next_line_text:
                    location = _extract_location(next_line_text)

                raw_title = same_line_text or prev_line_text or url_info.canonical_url
                title = _strip_price_and_location(raw_title, location) or raw_title

                results.append(
                    ParsedListing(
                        external_id=url_info.external_id,
                        canonical_url=url_info.canonical_url,
                        observed_url=url_info.observed_url,
                        title=title[:500],
                        asking_price=price,
                        location=location,
                        region=url_info.region or fallback_region,
                        seller_type=url_info.seller_type or fallback_seller_type,
                        excerpt=None,
                        search_name=search_name,
                    )
                )
        return results

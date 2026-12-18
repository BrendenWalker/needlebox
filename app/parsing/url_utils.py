"""Craigslist URL validation, normalization, and posting ID extraction."""

from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

# Classic regional listing URL: https://reno.craigslist.org/tro/d/slug/7812345678.html
_CLASSIC_POSTING_ID_RE = re.compile(r"/(\d{7,14})\.html$", re.IGNORECASE)

# 2026 Craigslist alert URL: https://www.craigslist.org/view/d/<slug>/<token>
_VIEW_LISTING_RE = re.compile(r"^/view/d/([^/]+)/([A-Za-z0-9_-]{8,64})/?$")

# Saved-search footer link: https://www.craigslist.org/search/area/<region>?...
_SEARCH_AREA_RE = re.compile(r"^/search/area/([a-z0-9_-]+)/?$", re.IGNORECASE)

# Tracking parameters stripped during URL canonicalization.
_TRACKING_PARAM_PREFIXES = ("utm_",)
_TRACKING_PARAM_NAMES = {
    "fbclid",
    "gclid",
    "mc_cid",
    "mc_eid",
    "ref",
    "src",
    "s",
    "source",
    "campaign",
}

# Non-listing Craigslist hosts and path prefixes.
_EXCLUDED_SUBDOMAINS = {"accounts", "forums", "help", "blog", "post", "images"}
_EXCLUDED_PATH_PREFIXES = (
    "/about/",
    "/account/",
    "/search/",
    "/unsubscribe",
    "/login",
    "/pass",
    "/signup",
    "/reply/",
    "/fb/",
)


@dataclass(frozen=True)
class NormalizedCraigslistUrl:
    canonical_url: str
    observed_url: str
    external_id: str | None
    region: str | None


def _is_craigslist_host(hostname: str) -> bool:
    host = hostname.lower().rstrip(".")
    return host == "craigslist.org" or host.endswith(".craigslist.org")


def extract_search_area_region(raw_url: str) -> str | None:
    """Extract the Craigslist region name from a saved-search footer URL like /search/area/reno."""
    if not raw_url:
        return None
    cleaned = raw_url.strip().strip("<>\"'(),;")
    try:
        parsed = urlparse(cleaned)
    except ValueError:
        return None
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
        return None
    if not _is_craigslist_host(parsed.hostname):
        return None
    match = _SEARCH_AREA_RE.match(parsed.path or "")
    if match:
        return match.group(1).lower()
    return None


def extract_craigslist_url_info(raw_url: str) -> NormalizedCraigslistUrl | None:
    """Validate and normalize a Craigslist listing URL, returning None for non-listing links.

    Supports both:
    - Modern alert URLs: https://www.craigslist.org/view/d/<slug>/<token>
    - Classic regional URLs: https://<region>.craigslist.org/.../<posting_id>.html
    """
    if not raw_url:
        return None
    cleaned = raw_url.strip().strip("<>\"'(),;")
    try:
        parsed = urlparse(cleaned)
    except ValueError:
        return None

    if parsed.scheme.lower() not in {"http", "https"}:
        return None
    if not parsed.hostname or not _is_craigslist_host(parsed.hostname):
        return None

    host = parsed.hostname.lower().rstrip(".")
    parts = host.split(".")
    subdomain = parts[0] if len(parts) >= 3 else None
    if subdomain in _EXCLUDED_SUBDOMAINS:
        return None

    path = parsed.path or "/"
    lower_path = path.lower()
    if any(lower_path.startswith(prefix) for prefix in _EXCLUDED_PATH_PREFIXES):
        return None

    external_id: str | None = None
    region: str | None = None

    view_match = _VIEW_LISTING_RE.match(path)
    if view_match:
        external_id = view_match.group(2)
        if subdomain and subdomain != "www":
            region = subdomain
    else:
        if subdomain == "www" or subdomain is None:
            return None
        region = subdomain
        classic_match = _CLASSIC_POSTING_ID_RE.search(path)
        external_id = classic_match.group(1) if classic_match else None
        if external_id is None and not lower_path.endswith(".html"):
            return None

    filtered_query_items = [
        (k, v)
        for k, v in parse_qsl(parsed.query, keep_blank_values=False)
        if not any(k.lower().startswith(p) for p in _TRACKING_PARAM_PREFIXES)
        and k.lower() not in _TRACKING_PARAM_NAMES
    ]
    normalized_query = urlencode(sorted(filtered_query_items))

    canonical = urlunparse(
        (
            "https",
            host,
            path.rstrip("/") if view_match else path,
            "",
            normalized_query,
            "",
        )
    )
    return NormalizedCraigslistUrl(
        canonical_url=canonical,
        observed_url=cleaned,
        external_id=external_id,
        region=region,
    )

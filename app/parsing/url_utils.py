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

# Classic regional listing category before /d/: /tro/d/... or /tac/tro/d/...
_CLASSIC_CATEGORY_RE = re.compile(r"^/(?:[a-z]{2,4}/)?([a-z]{3})/d/", re.IGNORECASE)

# Classic search URL category: /search/tro or /search/tac/trb (excluding /search/area/<region>)
_SEARCH_CATEGORY_RE = re.compile(r"^/search/(?!area/)(?:[a-z]{2,4}/)?([a-z]{3})/?$", re.IGNORECASE)

# Verified Craigslist for-sale 3-letter category codes split by owner vs. dealer.
# Combined parent codes (e.g., tra, cta, sss) and non-split codes (e.g., trd=skilled trades)
# intentionally map to None.
OWNER_CATEGORY_CODES: frozenset[str] = frozenset(
    {
        "app",  # appliances - by owner
        "art",  # arts & crafts - by owner
        "atq",  # antiques - by owner
        "avo",  # aviation - by owner
        "bab",  # baby & kid stuff - by owner
        "bfs",  # business/commercial - by owner
        "bik",  # bicycles - by owner
        "bks",  # books & magazines - by owner
        "boa",  # boats - by owner
        "bop",  # bicycle parts - by owner
        "bpo",  # boat parts - by owner
        "clo",  # clothing & accessories - by owner
        "clt",  # collectibles - by owner
        "cto",  # cars & trucks - by owner
        "ele",  # electronics - by owner
        "emd",  # cds / dvds / vhs - by owner
        "for",  # general for sale - by owner
        "fuo",  # furniture - by owner
        "grd",  # farm & garden - by owner
        "hab",  # health and beauty - by owner
        "hsh",  # household items - by owner
        "hvo",  # heavy equipment - by owner
        "jwl",  # jewelry - by owner
        "mat",  # materials - by owner
        "mcy",  # motorcycles/scooters - by owner
        "mob",  # cell phones - by owner
        "mpo",  # motorcycle parts - by owner
        "msg",  # musical instruments - by owner
        "pho",  # photo/video - by owner
        "pts",  # auto parts - by owner
        "rvs",  # rvs - by owner
        "snw",  # atvs, utvs, snowmobiles - by owner
        "sop",  # computer parts - by owner
        "spo",  # sporting goods - by owner
        "sso",  # for sale - by owner
        "sys",  # computers - by owner
        "tag",  # toys & games - by owner
        "tix",  # tickets - by owner
        "tls",  # tools - by owner
        "tro",  # trailers - by owner
        "vgm",  # video gaming - by owner
        "wan",  # wanted - by owner
        "wto",  # auto wheels & tires - by owner
    }
)

DEALER_CATEGORY_CODES: frozenset[str] = frozenset(
    {
        "ard",  # arts & crafts - by dealer
        "atd",  # antiques - by dealer
        "avd",  # aviation - by dealer
        "bad",  # baby & kid stuff - by dealer
        "bdp",  # bicycle parts - by dealer
        "bfd",  # business/commercial - by dealer
        "bid",  # bicycles - by dealer
        "bkd",  # books & magazines - by dealer
        "bod",  # boats - by dealer
        "bpd",  # boat parts - by dealer
        "cbd",  # collectibles - by dealer
        "cld",  # clothing & accessories - by dealer
        "ctd",  # cars & trucks - by dealer
        "eld",  # electronics - by dealer
        "emq",  # cds / dvds / vhs - by dealer
        "fod",  # general for sale - by dealer
        "fud",  # furniture - by dealer
        "grq",  # farm & garden - by dealer
        "had",  # health and beauty - by dealer
        "hsd",  # household items - by dealer
        "hvd",  # heavy equipment - by dealer
        "jwd",  # jewelry - by dealer
        "mad",  # materials - by dealer
        "mcd",  # motorcycles/scooters - by dealer
        "mod",  # cell phones - by dealer
        "mpd",  # motorcycle parts - by dealer
        "msd",  # musical instruments - by dealer
        "phd",  # photo/video - by dealer
        "ppd",  # appliances - by dealer
        "ptd",  # auto parts - by dealer
        "rvd",  # rvs - by dealer
        "sdp",  # computer parts - by dealer
        "sgd",  # sporting goods - by dealer
        "snd",  # atvs, utvs, snowmobiles - by dealer
        "ssq",  # for sale - by dealer
        "syd",  # computers - by dealer
        "tad",  # toys & games - by dealer
        "tid",  # tickets - by dealer
        "tld",  # tools - by dealer
        "trb",  # trailers - by dealer
        "vgd",  # video gaming - by dealer
        "wad",  # wanted - by dealer
        "wtd",  # auto wheels & tires - by dealer
    }
)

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
    seller_type: str | None = None


def classify_craigslist_category(code: str | None) -> str | None:
    """Map a Craigslist 3-letter for-sale category code to 'owner', 'dealer', or None."""
    if not code:
        return None
    normalized = code.strip().lower()
    if normalized in OWNER_CATEGORY_CODES:
        return "owner"
    if normalized in DEALER_CATEGORY_CODES:
        return "dealer"
    return None


def _is_craigslist_host(hostname: str) -> bool:
    host = hostname.lower().rstrip(".")
    return host == "craigslist.org" or host.endswith(".craigslist.org")


def extract_seller_type_from_url(raw_url: str | None) -> str | None:
    """Extract deterministic 'owner' or 'dealer' seller type from a Craigslist listing or search URL."""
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

    path = parsed.path or ""
    classic_cat = _CLASSIC_CATEGORY_RE.match(path)
    if classic_cat:
        return classify_craigslist_category(classic_cat.group(1))

    if path.lower().startswith("/search/"):
        for key, value in parse_qsl(parsed.query, keep_blank_values=False):
            key_lower = key.lower()
            if key_lower == "cat":
                seller = classify_craigslist_category(value)
                if seller:
                    return seller
            elif key_lower == "purveyor":
                purveyor = value.strip().lower()
                if purveyor in {"owner", "dealer"}:
                    return purveyor
        search_cat = _SEARCH_CATEGORY_RE.match(path)
        if search_cat:
            return classify_craigslist_category(search_cat.group(1))

    return None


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
    seller_type: str | None = None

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
        classic_cat = _CLASSIC_CATEGORY_RE.match(path)
        if classic_cat:
            seller_type = classify_craigslist_category(classic_cat.group(1))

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
        seller_type=seller_type,
    )

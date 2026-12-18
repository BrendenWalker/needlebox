"""Deterministic listing intelligence: price history, generic search profiles, and repost detection."""

from __future__ import annotations

import difflib
import json
import re
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal

from sqlalchemy import or_, select
from sqlalchemy.orm import Session, selectinload

from app.models import (
    DuplicateLinkStatus,
    Listing,
    ListingDuplicateLink,
    ListingObservation,
    SearchProfile,
    utc_now,
)

MAX_PROFILE_PRICE = 10_000_000
MAX_PROFILE_KEYWORDS = 50
MIN_KEYWORD_LENGTH = 2
MAX_KEYWORD_LENGTH = 80

_PRICE_TOKEN_RE = re.compile(r"\$\s?\d[\d,]*(?:\.\d{2})?")
_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")
_NUMERIC_TOKEN_RE = re.compile(r"\b\d+(?:x\d+)?\b")


# ---------------------------------------------------------------------------
# Price History & Chronological Reconciliation
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PricePoint:
    observed_at_utc: datetime
    price: int
    delta: int | None


def reconcile_listing_prices(session: Session, listing: Listing) -> None:
    """Set original_asking_price and asking_price strictly from chronological non-null observations.

    Fixes out-of-order email ingestion and self-heals price fields on reprocess.
    """
    rows = session.execute(
        select(ListingObservation.observed_price)
        .where(
            ListingObservation.listing_id == listing.id,
            ListingObservation.observed_price.is_not(None),
        )
        .order_by(ListingObservation.observed_at_utc.asc(), ListingObservation.id.asc())
    ).scalars().all()

    if not rows:
        return

    listing.original_asking_price = int(rows[0])
    listing.asking_price = int(rows[-1])


def build_price_history(observations: Iterable[ListingObservation]) -> list[PricePoint]:
    """Build a chronological list of distinct observed price points with deltas."""
    ordered = sorted(
        (obs for obs in observations if obs.observed_price is not None),
        key=lambda obs: (obs.observed_at_utc, obs.id or 0),
    )
    points: list[PricePoint] = []
    prev_price: int | None = None
    for obs in ordered:
        assert obs.observed_price is not None
        price = int(obs.observed_price)
        if prev_price is not None and price == prev_price:
            continue
        delta = (price - prev_price) if (prev_price is not None and prev_price > 0 and price > 0) else None
        points.append(PricePoint(observed_at_utc=obs.observed_at_utc, price=price, delta=delta))
        prev_price = price
    return points


def listing_price_delta(listing: Listing) -> int | None:
    """Return asking_price - original_asking_price when both are positive and differ."""
    orig = listing.original_asking_price
    curr = listing.asking_price
    if orig is None or curr is None or orig <= 0 or curr <= 0 or orig == curr:
        return None
    return curr - orig


# ---------------------------------------------------------------------------
# Generic, UI-Editable Search Profiles
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ProfileEvaluation:
    status: Literal["match", "partial", "excluded"]
    score: int | None
    matched_reasons: list[str]
    failed_reasons: list[str]


def parse_keyword_list(
    raw_text: str | None,
    *,
    max_terms: int = MAX_PROFILE_KEYWORDS,
    min_len: int = MIN_KEYWORD_LENGTH,
    max_len: int = MAX_KEYWORD_LENGTH,
) -> list[str]:
    """Split comma/newline-delimited plain terms, dedupe case-insensitively, drop noise."""
    if not raw_text:
        return []
    seen: set[str] = set()
    terms: list[str] = []
    for chunk in re.split(r"[,;\n\r]+", raw_text):
        cleaned = " ".join(chunk.strip().split())
        if len(cleaned) < min_len:
            continue
        cleaned = cleaned[:max_len]
        key = cleaned.lower()
        if key in seen:
            continue
        seen.add(key)
        terms.append(cleaned)
        if len(terms) >= max_terms:
            break
    return terms


def load_keyword_list(json_str: str | None) -> list[str]:
    if not json_str:
        return []
    try:
        data = json.loads(json_str)
    except (TypeError, ValueError):
        return []
    if not isinstance(data, list):
        return []
    return [str(item) for item in data if isinstance(item, str) and item.strip()]


def parse_optional_price(raw_value: str | None, field_label: str) -> int | None:
    if raw_value is None:
        return None
    cleaned = raw_value.strip().replace("$", "").replace(",", "")
    if not cleaned:
        return None
    try:
        val = int(cleaned)
    except ValueError as exc:
        raise ValueError(f"{field_label} must be a whole dollar amount.") from exc
    if val < 0 or val > MAX_PROFILE_PRICE:
        raise ValueError(f"{field_label} must be between 0 and {MAX_PROFILE_PRICE:,}.")
    return val


def validate_profile_bounds(
    min_price: int | None,
    max_price: int | None,
    ideal_max_price: int | None,
) -> None:
    for label, val in (
        ("Minimum price", min_price),
        ("Maximum price", max_price),
        ("Ideal max price", ideal_max_price),
    ):
        if val is not None and (val < 0 or val > MAX_PROFILE_PRICE):
            raise ValueError(f"{label} must be between 0 and {MAX_PROFILE_PRICE:,}.")
    if min_price is not None and max_price is not None and min_price > max_price:
        raise ValueError("Minimum price cannot exceed maximum price.")
    if min_price is not None and ideal_max_price is not None and ideal_max_price < min_price:
        raise ValueError("Ideal max price cannot be below minimum price.")
    if max_price is not None and ideal_max_price is not None and ideal_max_price > max_price:
        raise ValueError("Ideal max price cannot exceed maximum price.")


def evaluate_profile(listing: Listing, profile: SearchProfile) -> ProfileEvaluation:
    """Evaluate a listing against a generic SearchProfile using plain substring checks.

    Never executes user regexes; every configured criterion carries equal weight so scores
    remain completely transparent and explainable.
    """
    searchable_text = " ".join(
        part
        for part in (
            listing.title or "",
            listing.excerpt or "",
            listing.page_text or "",
            listing.location or "",
            listing.region or "",
        )
        if part
    ).lower()
    location_text = " ".join(
        part for part in (listing.location or "", listing.region or "") if part
    ).lower()

    source_names: list[str] = []
    for obs in listing.observations or []:
        if obs.search_source and obs.search_source.name:
            source_names.append(obs.search_source.name.lower())

    matched: list[str] = []
    failed: list[str] = []
    excluded = False
    has_required_miss = False
    checks_total = 0
    checks_passed = 0

    # 1. Optional search-source filter (hard scope)
    source_filter = (profile.source_name_filter or "").strip()
    if source_filter:
        checks_total += 1
        needle = source_filter.lower()
        if any(needle in sname for sname in source_names):
            checks_passed += 1
            matched.append(f"Source matches '{source_filter}'")
        else:
            excluded = True
            failed.append(f"Source does not match '{source_filter}'")

    # 2. Optional region filter (hard scope)
    region_filter = (profile.region_filter or "").strip()
    if region_filter:
        checks_total += 1
        needle = region_filter.lower()
        if needle in location_text:
            checks_passed += 1
            matched.append(f"Region matches '{region_filter}'")
        else:
            excluded = True
            failed.append(f"Region does not match '{region_filter}'")

    # 3. Excluded keywords (hard exclude)
    for term in load_keyword_list(profile.excluded_keywords_json):
        if term.lower() in searchable_text:
            excluded = True
            failed.append(f"Excluded keyword '{term}'")

    # 4. Price bounds
    price = listing.asking_price
    if profile.min_price is not None:
        checks_total += 1
        if price is None:
            has_required_miss = True
            failed.append(f"Price unknown (min ${profile.min_price:,})")
        elif price < profile.min_price:
            excluded = True
            failed.append(f"Below min price (${price:,} < ${profile.min_price:,})")
        else:
            checks_passed += 1
            matched.append(f"Price >= ${profile.min_price:,}")

    if profile.max_price is not None:
        checks_total += 1
        if price is None:
            has_required_miss = True
            failed.append(f"Price unknown (max ${profile.max_price:,})")
        elif price > profile.max_price:
            excluded = True
            failed.append(f"Over max price (${price:,} > ${profile.max_price:,})")
        else:
            checks_passed += 1
            matched.append(f"Within max price (${profile.max_price:,})")

    if profile.ideal_max_price is not None:
        checks_total += 1
        if price is None:
            failed.append(f"Price unknown (ideal <= ${profile.ideal_max_price:,})")
        elif price <= profile.ideal_max_price:
            checks_passed += 1
            matched.append(f"Within ideal price (${profile.ideal_max_price:,})")
        else:
            failed.append(f"Above ideal price (${profile.ideal_max_price:,})")

    # 5. Required keywords (missing -> partial, never silently dropped unless excluded)
    for term in load_keyword_list(profile.required_keywords_json):
        checks_total += 1
        if term.lower() in searchable_text:
            checks_passed += 1
            matched.append(f"Has '{term}'")
        else:
            has_required_miss = True
            failed.append(f"Missing '{term}'")

    # 6. Preferred keywords (soft boost)
    for term in load_keyword_list(profile.preferred_keywords_json):
        checks_total += 1
        if term.lower() in searchable_text:
            checks_passed += 1
            matched.append(f"Preferred '{term}'")
        else:
            failed.append(f"No '{term}'")

    # 7. Preferred locations (soft boost: any match passes)
    pref_locs = load_keyword_list(profile.preferred_locations_json)
    if pref_locs:
        checks_total += 1
        hit_loc = next((loc for loc in pref_locs if loc.lower() in location_text), None)
        if hit_loc is not None:
            checks_passed += 1
            matched.append(f"Preferred location '{hit_loc}'")
        else:
            failed.append("Outside preferred locations")

    score: int | None = None
    if checks_total > 0:
        score = round((checks_passed / checks_total) * 100)

    if excluded:
        status: Literal["match", "partial", "excluded"] = "excluded"
    elif has_required_miss or (score is not None and score < 60):
        status = "partial"
    else:
        status = "match"

    return ProfileEvaluation(
        status=status,
        score=score,
        matched_reasons=matched,
        failed_reasons=failed,
    )


# ---------------------------------------------------------------------------
# Possible-Duplicate / Repost Detection (Advisory, Never Auto-Merges)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class DuplicatePeerView:
    link_id: int
    status: str
    similarity_score: float
    reasons: list[str]
    peer: Listing


def normalize_title_for_similarity(title: str | None) -> str:
    """Normalize a listing title for repost comparison (Unicode NFKC, strip prices & noise)."""
    if not title:
        return ""
    text = unicodedata.normalize("NFKC", title).lower()
    text = _PRICE_TOKEN_RE.sub(" ", text)
    text = _NON_ALNUM_RE.sub(" ", text)
    return " ".join(text.split())


def compute_repost_similarity(a: Listing, b: Listing) -> tuple[float, list[str]] | None:
    """Compare two distinct listings and return (score, reasons) if they look like a repost."""
    norm_a = normalize_title_for_similarity(a.title)
    norm_b = normalize_title_for_similarity(b.title)

    tokens_a = norm_a.split()
    tokens_b = norm_b.split()
    if len(norm_a) < 10 or len(norm_b) < 10 or len(tokens_a) < 3 or len(tokens_b) < 3:
        return None

    # Generic guard against templated listings for different sizes/years/models
    # (e.g., "2026 Cargo 6x12" vs "2026 Cargo 7x14").
    nums_a = set(_NUMERIC_TOKEN_RE.findall(norm_a))
    nums_b = set(_NUMERIC_TOKEN_RE.findall(norm_b))
    if (nums_a - nums_b) and (nums_b - nums_a):
        return None

    seq_ratio = difflib.SequenceMatcher(None, norm_a, norm_b).ratio()
    set_a, set_b = set(tokens_a), set(tokens_b)
    jaccard = len(set_a & set_b) / len(set_a | set_b)
    title_sim = max(seq_ratio, (seq_ratio + jaccard) / 2.0)

    if title_sim < 0.82:
        return None

    score = title_sim
    reasons: list[str] = []
    if norm_a == norm_b:
        reasons.append("Exact normalized title")
    else:
        reasons.append(f"Title similarity {round(title_sim * 100)}%")

    # Price proximity signal (ignore $0 / $1 placeholder prices)
    pa = a.asking_price
    pb = b.asking_price
    if pa is not None and pb is not None and pa > 1 and pb > 1:
        diff = abs(pa - pb)
        rel_diff = diff / max(pa, pb)
        if diff == 0:
            score += 0.08
            reasons.append(f"Same price (${pa:,})")
        elif rel_diff <= 0.15:
            score += 0.05
            reasons.append(f"Price within {round(rel_diff * 100)}%")
        elif rel_diff > 0.25 and title_sim < 0.94:
            return None
        elif rel_diff > 0.40:
            score -= 0.15

    # Region & location signal
    if a.region and b.region and a.region.strip().lower() == b.region.strip().lower():
        score += 0.03
        reasons.append(f"Same region ({a.region})")
    if a.location and b.location and a.location.strip().lower() == b.location.strip().lower():
        score += 0.05
        reasons.append(f"Same location ({a.location})")

    score = max(0.0, min(1.0, round(score, 3)))
    if score < 0.84:
        return None
    return score, reasons


def detect_duplicates_for_listing(
    session: Session,
    listing: Listing,
    *,
    window_days: int = 60,
    max_candidates: int = 500,
) -> int:
    """Detect advisory repost links for one listing against a bounded recent window.

    Returns the count of newly created candidate links. Never modifies confirmed/dismissed links.
    """
    norm = normalize_title_for_similarity(listing.title)
    if len(norm) < 10 or len(norm.split()) < 3:
        return 0

    anchor = listing.first_seen_at_utc or utc_now()
    window_start = anchor - timedelta(days=window_days)
    window_end = anchor + timedelta(days=window_days)

    # ponytail: bounded O(max_candidates) Python difflib scan over +-60 days; upgrade to SQLite
    # FTS5/trigram pre-filtering if a single inbox ever exceeds ~5,000 active listings.
    peers = (
        session.execute(
            select(Listing)
            .where(
                Listing.id != listing.id,
                Listing.first_seen_at_utc >= window_start,
                Listing.first_seen_at_utc <= window_end,
            )
            .order_by(Listing.last_seen_at_utc.desc(), Listing.id.desc())
            .limit(max_candidates)
        )
        .scalars()
        .all()
    )

    if not peers:
        return 0

    existing_links = (
        session.execute(
            select(ListingDuplicateLink).where(
                or_(
                    ListingDuplicateLink.listing_a_id == listing.id,
                    ListingDuplicateLink.listing_b_id == listing.id,
                )
            )
        )
        .scalars()
        .all()
    )
    existing_by_pair = {(link.listing_a_id, link.listing_b_id): link for link in existing_links}

    created = 0
    now = utc_now()
    for peer in peers:
        result = compute_repost_similarity(listing, peer)
        if result is None:
            continue
        score, reasons = result
        pair = (min(listing.id, peer.id), max(listing.id, peer.id))
        existing = existing_by_pair.get(pair)
        if existing is not None:
            if existing.status == DuplicateLinkStatus.CANDIDATE.value:
                existing.similarity_score = score
                existing.reasons_json = json.dumps(reasons)
                existing.updated_at_utc = now
            continue

        link = ListingDuplicateLink(
            listing_a_id=pair[0],
            listing_b_id=pair[1],
            similarity_score=score,
            reasons_json=json.dumps(reasons),
            status=DuplicateLinkStatus.CANDIDATE.value,
            created_at_utc=now,
            updated_at_utc=now,
        )
        session.add(link)
        existing_by_pair[pair] = link
        created += 1

    if created:
        # Flush immediately because sessions run with autoflush=False; subsequent calls in the
        # same transaction (multi-listing ingest or full repost scan) must see the new pair.
        session.flush()

    return created


def scan_all_possible_duplicates(session: Session, *, limit: int = 2000) -> int:
    """Scan existing listings for possible reposts and prune stale unconfirmed candidates.

    Always preserves user-triaged (confirmed / dismissed) links.
    """
    # Prune unconfirmed candidate links that no longer pass current similarity thresholds.
    existing_candidates = (
        session.execute(
            select(ListingDuplicateLink)
            .options(
                selectinload(ListingDuplicateLink.listing_a),
                selectinload(ListingDuplicateLink.listing_b),
            )
            .where(ListingDuplicateLink.status == DuplicateLinkStatus.CANDIDATE.value)
        )
        .scalars()
        .all()
    )
    pruned = 0
    for link in existing_candidates:
        if (
            link.listing_a is None
            or link.listing_b is None
            or compute_repost_similarity(link.listing_a, link.listing_b) is None
        ):
            session.delete(link)
            pruned += 1
    if pruned:
        session.flush()

    listings = (
        session.execute(
            select(Listing)
            .order_by(Listing.last_seen_at_utc.desc(), Listing.id.desc())
            .limit(limit)
        )
        .scalars()
        .all()
    )
    total_created = 0
    for listing in listings:
        total_created += detect_duplicates_for_listing(session, listing)
    return total_created


def load_duplicate_links_map(
    session: Session,
    listing_ids: list[int],
    *,
    include_dismissed: bool = False,
) -> dict[int, list[DuplicatePeerView]]:
    """Bulk-load duplicate links and peer listings for a set of listing IDs in one query."""
    if not listing_ids:
        return {}

    id_set = set(listing_ids)
    stmt = (
        select(ListingDuplicateLink)
        .options(
            selectinload(ListingDuplicateLink.listing_a),
            selectinload(ListingDuplicateLink.listing_b),
        )
        .where(
            or_(
                ListingDuplicateLink.listing_a_id.in_(id_set),
                ListingDuplicateLink.listing_b_id.in_(id_set),
            )
        )
        .order_by(ListingDuplicateLink.similarity_score.desc(), ListingDuplicateLink.id.desc())
    )
    if not include_dismissed:
        stmt = stmt.where(ListingDuplicateLink.status != DuplicateLinkStatus.DISMISSED.value)

    links = session.execute(stmt).scalars().all()
    result: dict[int, list[DuplicatePeerView]] = {lid: [] for lid in listing_ids}
    for link in links:
        try:
            reasons = [str(r) for r in json.loads(link.reasons_json or "[]")]
        except (TypeError, ValueError):
            reasons = []

        if link.listing_a_id in result and link.listing_b is not None:
            result[link.listing_a_id].append(
                DuplicatePeerView(
                    link_id=link.id,
                    status=link.status,
                    similarity_score=link.similarity_score,
                    reasons=reasons,
                    peer=link.listing_b,
                )
            )
        if link.listing_b_id in result and link.listing_a is not None:
            result[link.listing_b_id].append(
                DuplicatePeerView(
                    link_id=link.id,
                    status=link.status,
                    similarity_score=link.similarity_score,
                    reasons=reasons,
                    peer=link.listing_a,
                )
            )
    return result

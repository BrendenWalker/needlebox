"""Web routes for dashboard, listing details, non-search inbox, and health monitoring."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Generator
from typing import Any

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request, Response, status
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from sqlalchemy import and_, case, func, or_, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, selectinload

from app import APP_VERSION
from app.db import PAGE_FETCH_LOCK_ID, POLLER_LOCK_ID, advisory_lock
from app.models import (
    DuplicateLinkStatus,
    EmailClassification,
    EmailMessage,
    EmailProcessingState,
    Listing,
    ListingDuplicateLink,
    ListingNote,
    ListingObservation,
    PageFetchStatus,
    PollRun,
    ProcessingError,
    ReviewEvent,
    SearchProfile,
    utc_now,
)
from app.services.ingest import poll_mailbox, reprocess_email, retry_forward_email
from app.services.intelligence import (
    ProfileEvaluation,
    build_price_history,
    evaluate_profile,
    listing_price_delta,
    load_duplicate_links_map,
    load_keyword_list,
    parse_keyword_list,
    parse_optional_price,
    scan_all_possible_duplicates,
    validate_profile_bounds,
)
from app.services.page_fetcher import (
    MAX_PAGE_TEXT_CHARS,
    fetch_listing_page,
    fetch_pending_listing_pages,
)
from app.services.sanitize import is_safe_external_url
from app.web.csrf import verify_csrf

router = APIRouter()

VALID_REVIEW_STATUSES = {
    "new",
    "flagged",
    "rejected",
    "contacted",
    "needs_info",
    "archived",
    "purchased",
    "sold",
    "unavailable",
}

NON_SEARCH_CLASSIFICATIONS = {
    EmailClassification.CL_ADMIN.value,
    EmailClassification.SELLER_CORRESPONDENCE.value,
    EmailClassification.UNRECOGNIZED.value,
    EmailClassification.SPAM.value,
    EmailClassification.MALFORMED_NOTIFICATION.value,
}


def get_db(request: Request) -> Generator[Session, None, None]:
    session_factory = request.app.state.session_factory
    with session_factory() as session:
        yield session


def _base_context(request: Request, db: Session, **extra: Any) -> dict[str, Any]:
    unread_inbox = (
        db.execute(
            select(func.count(EmailMessage.id)).where(
                EmailMessage.classification.in_(NON_SEARCH_CLASSIFICATIONS),
                EmailMessage.processing_state != EmailProcessingState.ARCHIVED.value,
                EmailMessage.is_read.is_(False),
            )
        ).scalar()
        or 0
    )
    settings = request.app.state.settings
    ctx: dict[str, Any] = {
        "request": request,
        "csrf_token": getattr(request.state, "csrf_token", ""),
        "app_version": APP_VERSION,
        "delete_source_messages": settings.email.retention.delete_source_messages,
        "unread_inbox_count": unread_inbox,
        "is_safe_external_url": is_safe_external_url,
    }
    ctx.update(extra)
    return ctx


def _status_counts(db: Session) -> dict[str, int]:
    rows = db.execute(
        select(Listing.review_status, func.count(Listing.id)).group_by(Listing.review_status)
    ).all()
    counts = {row[0]: int(row[1]) for row in rows}
    counts["all"] = sum(counts.values())
    return counts


VALID_DUPLICATE_STATUSES = {
    DuplicateLinkStatus.CANDIDATE.value,
    DuplicateLinkStatus.CONFIRMED.value,
    DuplicateLinkStatus.DISMISSED.value,
}

_PROFILE_STATUS_RANK = {"match": 0, "partial": 1, "excluded": 2}


def _parse_optional_int(raw: str | None) -> int | None:
    if not raw or not raw.strip():
        return None
    try:
        return int(raw.strip())
    except ValueError:
        return None


@router.get("/favicon.ico", include_in_schema=False)
def favicon_redirect() -> RedirectResponse:
    return RedirectResponse(url="/static/favicon.svg", status_code=status.HTTP_307_TEMPORARY_REDIRECT)


@router.get("/", response_class=HTMLResponse)
def dashboard(
    request: Request,
    tab: str = Query(default="new"),
    sort: str = Query(default="recent"),
    q: str = Query(default=""),
    profile: str = Query(default=""),
    price_drops: bool = Query(default=False),
    hide_excluded: bool = Query(default=False),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    allowed_tabs = {"new", "flagged", "rejected", "archived", "all"} | VALID_REVIEW_STATUSES
    active_tab = tab if tab in allowed_tabs else "new"

    active_profiles = list(
        db.execute(
            select(SearchProfile)
            .where(SearchProfile.is_active.is_(True))
            .order_by(SearchProfile.name.asc())
        )
        .scalars()
        .all()
    )
    selected_profile_id = _parse_optional_int(profile)
    selected_profile: SearchProfile | None = None
    if selected_profile_id is not None:
        selected_profile = db.get(SearchProfile, selected_profile_id)
        if selected_profile is None:
            selected_profile_id = None

    obs_load = selectinload(Listing.observations)
    if selected_profile is not None:
        obs_load = obs_load.selectinload(ListingObservation.search_source)

    stmt = select(Listing).options(obs_load)
    if active_tab != "all":
        stmt = stmt.where(Listing.review_status == active_tab)

    search_term = q.strip()
    if search_term:
        like = f"%{search_term}%"
        stmt = stmt.where(
            or_(
                Listing.title.ilike(like),
                Listing.location.ilike(like),
                Listing.region.ilike(like),
                Listing.excerpt.ilike(like),
                Listing.page_text.ilike(like),
            )
        )

    if price_drops:
        stmt = stmt.where(
            Listing.original_asking_price.is_not(None),
            Listing.asking_price.is_not(None),
            Listing.original_asking_price > 0,
            Listing.asking_price > 0,
            Listing.original_asking_price > Listing.asking_price,
        )

    if sort == "price_asc":
        stmt = stmt.order_by(Listing.asking_price.asc().nulls_last())
    elif sort == "price_desc":
        stmt = stmt.order_by(Listing.asking_price.desc().nulls_last())
    elif sort == "price_drop":
        has_drop = and_(
            Listing.original_asking_price.is_not(None),
            Listing.asking_price.is_not(None),
            Listing.original_asking_price > 0,
            Listing.asking_price > 0,
            Listing.original_asking_price > Listing.asking_price,
        )
        stmt = stmt.order_by(
            case((has_drop, 0), else_=1),
            (Listing.original_asking_price - Listing.asking_price).desc().nulls_last(),
            Listing.first_seen_at_utc.desc(),
        )
    elif sort == "title":
        stmt = stmt.order_by(Listing.title.asc())
    elif sort == "profile_match" and selected_profile is not None:
        stmt = stmt.order_by(Listing.first_seen_at_utc.desc(), Listing.id.desc())
    else:
        sort = "recent"
        stmt = stmt.order_by(Listing.first_seen_at_utc.desc(), Listing.id.desc())

    profile_evals: dict[int, ProfileEvaluation] = {}
    if selected_profile is not None and (sort == "profile_match" or hide_excluded):
        # ponytail: bounded in-memory evaluation over up to 2,000 rows; upgrade to SQLite
        # materialized profile scores if a single tab ever exceeds ~2,000 listings.
        candidates = list(db.execute(stmt.limit(2000)).scalars().all())
        evaluated: list[tuple[Listing, ProfileEvaluation]] = []
        for item in candidates:
            ev = evaluate_profile(item, selected_profile)
            if hide_excluded and ev.status == "excluded":
                continue
            evaluated.append((item, ev))
        if sort == "profile_match":
            evaluated.sort(
                key=lambda pair: (
                    _PROFILE_STATUS_RANK.get(pair[1].status, 2),
                    -(pair[1].score if pair[1].score is not None else -1),
                    -pair[0].first_seen_at_utc.timestamp(),
                )
            )
        top = evaluated[:200]
        listings = [pair[0] for pair in top]
        profile_evals = {pair[0].id: pair[1] for pair in top}
    else:
        listings = list(db.execute(stmt.limit(200)).scalars().all())
        if selected_profile is not None:
            profile_evals = {
                item.id: evaluate_profile(item, selected_profile) for item in listings
            }

    listing_ids = [item.id for item in listings]
    price_deltas = {item.id: listing_price_delta(item) for item in listings}
    duplicate_map = load_duplicate_links_map(db, listing_ids, include_dismissed=False)

    counts = _status_counts(db)
    templates = request.app.state.templates
    return templates.TemplateResponse(
        request,
        "dashboard.html",
        _base_context(
            request,
            db,
            listings=listings,
            active_tab=active_tab,
            sort=sort,
            q=search_term,
            counts=counts,
            active_profiles=active_profiles,
            selected_profile=selected_profile,
            selected_profile_id=selected_profile_id,
            price_drops=price_drops,
            hide_excluded=hide_excluded,
            price_deltas=price_deltas,
            profile_evals=profile_evals,
            duplicate_map=duplicate_map,
        ),
    )


@router.post("/listings/{listing_id}/status", dependencies=[Depends(verify_csrf)])
def update_listing_status(
    request: Request,
    listing_id: int,
    new_status: str = Form(...),
    current_tab: str = Form(default="new"),
    source: str = Form(default="dashboard"),
    profile_id: str = Form(default=""),
    db: Session = Depends(get_db),
) -> Response:
    if new_status not in VALID_REVIEW_STATUSES:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid review status")

    listing = db.execute(
        select(Listing)
        .options(selectinload(Listing.observations).selectinload(ListingObservation.search_source))
        .where(Listing.id == listing_id)
    ).scalar_one_or_none()
    if listing is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Listing not found")

    old_status = listing.review_status
    if old_status != new_status:
        listing.review_status = new_status
        listing.updated_at_utc = utc_now()
        db.add(
            ReviewEvent(
                listing_id=listing.id,
                from_status=old_status,
                to_status=new_status,
                created_at_utc=utc_now(),
            )
        )
        db.commit()

    is_htmx = request.headers.get("HX-Request", "").lower() == "true"
    if is_htmx and source == "dashboard":
        if current_tab != "all" and current_tab != new_status:
            # Remove row smoothly from the filtered dashboard list.
            return HTMLResponse(content="", status_code=200)
        pid = _parse_optional_int(profile_id)
        selected_profile = db.get(SearchProfile, pid) if pid is not None else None
        profile_evals = (
            {listing.id: evaluate_profile(listing, selected_profile)}
            if selected_profile is not None
            else {}
        )
        duplicate_map = load_duplicate_links_map(db, [listing.id], include_dismissed=False)
        templates = request.app.state.templates
        return templates.TemplateResponse(
            request,
            "partials/listing_row.html",
            _base_context(
                request,
                db,
                listing=listing,
                active_tab=current_tab,
                selected_profile_id=pid if selected_profile else None,
                price_deltas={listing.id: listing_price_delta(listing)},
                profile_evals=profile_evals,
                duplicate_map=duplicate_map,
            ),
        )

    redirect_target = f"/listings/{listing_id}" if source == "detail" else f"/?tab={current_tab}"
    return RedirectResponse(url=redirect_target, status_code=status.HTTP_303_SEE_OTHER)


@router.get("/listings/{listing_id}", response_class=HTMLResponse)
def listing_detail(
    request: Request,
    listing_id: int,
    db: Session = Depends(get_db),
) -> HTMLResponse:
    listing = db.execute(
        select(Listing)
        .options(
            selectinload(Listing.observations).selectinload(ListingObservation.search_source),
            selectinload(Listing.notes),
            selectinload(Listing.review_events),
        )
        .where(Listing.id == listing_id)
    ).scalar_one_or_none()
    if listing is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Listing not found")

    active_profiles = list(
        db.execute(
            select(SearchProfile)
            .where(SearchProfile.is_active.is_(True))
            .order_by(SearchProfile.name.asc())
        )
        .scalars()
        .all()
    )
    profile_results = [(prof, evaluate_profile(listing, prof)) for prof in active_profiles]
    price_history = build_price_history(listing.observations)
    price_delta = listing_price_delta(listing)
    duplicate_peers = load_duplicate_links_map(db, [listing.id], include_dismissed=True).get(
        listing.id, []
    )

    templates = request.app.state.templates
    return templates.TemplateResponse(
        request,
        "listing_detail.html",
        _base_context(
            request,
            db,
            listing=listing,
            price_history=price_history,
            price_delta=price_delta,
            profile_results=profile_results,
            duplicate_peers=duplicate_peers,
        ),
    )


@router.post("/listings/{listing_id}/fetch-page", dependencies=[Depends(verify_csrf)])
async def fetch_single_listing_page(
    request: Request,
    listing_id: int,
) -> RedirectResponse:
    def _run() -> None:
        with request.app.state.session_factory() as session:
            fetch_listing_page(
                session,
                listing_id,
                fetcher=request.app.state.page_fetcher,
                force=True,
            )

    try:
        async with request.app.state.fetch_lock:
            await asyncio.to_thread(_run)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc

    return RedirectResponse(url=f"/listings/{listing_id}", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/listings/{listing_id}/description", dependencies=[Depends(verify_csrf)])
def save_listing_description(
    listing_id: int,
    page_text: str = Form(default=""),
    db: Session = Depends(get_db),
) -> RedirectResponse:
    listing = db.get(Listing, listing_id)
    if listing is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Listing not found")

    cleaned = page_text.strip()[:MAX_PAGE_TEXT_CHARS]
    now = utc_now()
    if cleaned:
        listing.page_text = cleaned
        listing.page_fetch_status = PageFetchStatus.MANUAL.value
        listing.page_fetched_at_utc = now
        listing.page_fetch_error = None
    else:
        listing.page_text = None
        listing.page_fetch_status = None
        listing.page_fetched_at_utc = None
        listing.page_fetch_error = None
    listing.updated_at_utc = now
    db.commit()
    return RedirectResponse(url=f"/listings/{listing_id}", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/duplicates/{link_id}/status", dependencies=[Depends(verify_csrf)])
def update_duplicate_status(
    request: Request,
    link_id: int,
    new_status: str = Form(...),
    listing_id: int = Form(...),
    db: Session = Depends(get_db),
) -> Response:
    if new_status not in VALID_DUPLICATE_STATUSES:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid duplicate status")

    link = db.get(ListingDuplicateLink, link_id)
    if link is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Duplicate link not found")
    if listing_id not in (link.listing_a_id, link.listing_b_id):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Listing does not match link")

    link.status = new_status
    link.updated_at_utc = utc_now()
    db.commit()

    if request.headers.get("HX-Request", "").lower() == "true":
        listing = db.get(Listing, listing_id)
        if listing is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Listing not found")
        duplicate_peers = load_duplicate_links_map(db, [listing.id], include_dismissed=True).get(
            listing.id, []
        )
        templates = request.app.state.templates
        return templates.TemplateResponse(
            request,
            "partials/duplicate_links.html",
            _base_context(request, db, listing=listing, duplicate_peers=duplicate_peers),
        )

    return RedirectResponse(url=f"/listings/{listing_id}", status_code=status.HTTP_303_SEE_OTHER)


def _profile_form_values(profile: SearchProfile | None = None) -> dict[str, str]:
    if profile is None:
        return {
            "name": "",
            "notes": "",
            "source_name_filter": "",
            "region_filter": "",
            "min_price": "",
            "max_price": "",
            "ideal_max_price": "",
            "required_keywords": "",
            "preferred_keywords": "",
            "excluded_keywords": "",
            "preferred_locations": "",
        }
    return {
        "name": profile.name,
        "notes": profile.notes or "",
        "source_name_filter": profile.source_name_filter or "",
        "region_filter": profile.region_filter or "",
        "min_price": "" if profile.min_price is None else str(profile.min_price),
        "max_price": "" if profile.max_price is None else str(profile.max_price),
        "ideal_max_price": "" if profile.ideal_max_price is None else str(profile.ideal_max_price),
        "required_keywords": ", ".join(load_keyword_list(profile.required_keywords_json)),
        "preferred_keywords": ", ".join(load_keyword_list(profile.preferred_keywords_json)),
        "excluded_keywords": ", ".join(load_keyword_list(profile.excluded_keywords_json)),
        "preferred_locations": ", ".join(load_keyword_list(profile.preferred_locations_json)),
    }


def _render_profiles_page(
    request: Request,
    db: Session,
    *,
    editing_profile: SearchProfile | None = None,
    form_values: dict[str, str] | None = None,
    form_error: str | None = None,
    status_code: int = 200,
) -> HTMLResponse:
    profiles = list(
        db.execute(
            select(SearchProfile).order_by(SearchProfile.is_active.desc(), SearchProfile.name.asc())
        )
        .scalars()
        .all()
    )
    profile_summaries = [
        {
            "profile": prof,
            "required": load_keyword_list(prof.required_keywords_json),
            "preferred": load_keyword_list(prof.preferred_keywords_json),
            "excluded": load_keyword_list(prof.excluded_keywords_json),
            "locations": load_keyword_list(prof.preferred_locations_json),
        }
        for prof in profiles
    ]
    templates = request.app.state.templates
    return templates.TemplateResponse(
        request,
        "profiles.html",
        _base_context(
            request,
            db,
            profile_summaries=profile_summaries,
            editing_profile=editing_profile,
            form_values=form_values or _profile_form_values(editing_profile),
            form_error=form_error,
        ),
        status_code=status_code,
    )


def _apply_profile_form(
    *,
    name: str,
    notes: str,
    source_name_filter: str,
    region_filter: str,
    min_price_raw: str,
    max_price_raw: str,
    ideal_max_price_raw: str,
    required_keywords_raw: str,
    preferred_keywords_raw: str,
    excluded_keywords_raw: str,
    preferred_locations_raw: str,
) -> dict[str, Any]:
    clean_name = " ".join(name.strip().split())
    if not clean_name:
        raise ValueError("Profile name is required.")
    if len(clean_name) > 120:
        raise ValueError("Profile name must be 120 characters or fewer.")

    min_price = parse_optional_price(min_price_raw, "Minimum price")
    max_price = parse_optional_price(max_price_raw, "Maximum price")
    ideal_max_price = parse_optional_price(ideal_max_price_raw, "Ideal max price")
    validate_profile_bounds(min_price, max_price, ideal_max_price)

    return {
        "name": clean_name,
        "notes": notes.strip()[:2000] or None,
        "source_name_filter": source_name_filter.strip()[:255] or None,
        "region_filter": region_filter.strip()[:128] or None,
        "min_price": min_price,
        "max_price": max_price,
        "ideal_max_price": ideal_max_price,
        "required_keywords_json": json.dumps(parse_keyword_list(required_keywords_raw)),
        "preferred_keywords_json": json.dumps(parse_keyword_list(preferred_keywords_raw)),
        "excluded_keywords_json": json.dumps(parse_keyword_list(excluded_keywords_raw)),
        "preferred_locations_json": json.dumps(parse_keyword_list(preferred_locations_raw)),
    }


@router.get("/profiles", response_class=HTMLResponse)
def profiles_page(
    request: Request,
    edit: str = Query(default=""),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    edit_id = _parse_optional_int(edit)
    editing_profile = db.get(SearchProfile, edit_id) if edit_id is not None else None
    return _render_profiles_page(request, db, editing_profile=editing_profile)


@router.post("/profiles", dependencies=[Depends(verify_csrf)])
def create_profile(
    request: Request,
    name: str = Form(default=""),
    notes: str = Form(default=""),
    source_name_filter: str = Form(default=""),
    region_filter: str = Form(default=""),
    min_price: str = Form(default=""),
    max_price: str = Form(default=""),
    ideal_max_price: str = Form(default=""),
    required_keywords: str = Form(default=""),
    preferred_keywords: str = Form(default=""),
    excluded_keywords: str = Form(default=""),
    preferred_locations: str = Form(default=""),
    db: Session = Depends(get_db),
) -> Response:
    submitted = {
        "name": name,
        "notes": notes,
        "source_name_filter": source_name_filter,
        "region_filter": region_filter,
        "min_price": min_price,
        "max_price": max_price,
        "ideal_max_price": ideal_max_price,
        "required_keywords": required_keywords,
        "preferred_keywords": preferred_keywords,
        "excluded_keywords": excluded_keywords,
        "preferred_locations": preferred_locations,
    }
    try:
        fields = _apply_profile_form(
            name=name,
            notes=notes,
            source_name_filter=source_name_filter,
            region_filter=region_filter,
            min_price_raw=min_price,
            max_price_raw=max_price,
            ideal_max_price_raw=ideal_max_price,
            required_keywords_raw=required_keywords,
            preferred_keywords_raw=preferred_keywords,
            excluded_keywords_raw=excluded_keywords,
            preferred_locations_raw=preferred_locations,
        )
        now = utc_now()
        db.add(SearchProfile(**fields, is_active=True, created_at_utc=now, updated_at_utc=now))
        db.commit()
    except ValueError as exc:
        return _render_profiles_page(
            request,
            db,
            form_values=submitted,
            form_error=str(exc),
            status_code=status.HTTP_400_BAD_REQUEST,
        )
    except IntegrityError:
        db.rollback()
        return _render_profiles_page(
            request,
            db,
            form_values=submitted,
            form_error="A profile with that name already exists.",
            status_code=status.HTTP_400_BAD_REQUEST,
        )

    return RedirectResponse(url="/profiles", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/profiles/{profile_id}", dependencies=[Depends(verify_csrf)])
def update_profile(
    request: Request,
    profile_id: int,
    name: str = Form(default=""),
    notes: str = Form(default=""),
    source_name_filter: str = Form(default=""),
    region_filter: str = Form(default=""),
    min_price: str = Form(default=""),
    max_price: str = Form(default=""),
    ideal_max_price: str = Form(default=""),
    required_keywords: str = Form(default=""),
    preferred_keywords: str = Form(default=""),
    excluded_keywords: str = Form(default=""),
    preferred_locations: str = Form(default=""),
    db: Session = Depends(get_db),
) -> Response:
    profile = db.get(SearchProfile, profile_id)
    if profile is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Profile not found")

    submitted = {
        "name": name,
        "notes": notes,
        "source_name_filter": source_name_filter,
        "region_filter": region_filter,
        "min_price": min_price,
        "max_price": max_price,
        "ideal_max_price": ideal_max_price,
        "required_keywords": required_keywords,
        "preferred_keywords": preferred_keywords,
        "excluded_keywords": excluded_keywords,
        "preferred_locations": preferred_locations,
    }
    try:
        fields = _apply_profile_form(
            name=name,
            notes=notes,
            source_name_filter=source_name_filter,
            region_filter=region_filter,
            min_price_raw=min_price,
            max_price_raw=max_price,
            ideal_max_price_raw=ideal_max_price,
            required_keywords_raw=required_keywords,
            preferred_keywords_raw=preferred_keywords,
            excluded_keywords_raw=excluded_keywords,
            preferred_locations_raw=preferred_locations,
        )
        for key, value in fields.items():
            setattr(profile, key, value)
        profile.updated_at_utc = utc_now()
        db.commit()
    except ValueError as exc:
        return _render_profiles_page(
            request,
            db,
            editing_profile=profile,
            form_values=submitted,
            form_error=str(exc),
            status_code=status.HTTP_400_BAD_REQUEST,
        )
    except IntegrityError:
        db.rollback()
        return _render_profiles_page(
            request,
            db,
            editing_profile=profile,
            form_values=submitted,
            form_error="A profile with that name already exists.",
            status_code=status.HTTP_400_BAD_REQUEST,
        )

    return RedirectResponse(url="/profiles", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/profiles/{profile_id}/toggle", dependencies=[Depends(verify_csrf)])
def toggle_profile(profile_id: int, db: Session = Depends(get_db)) -> RedirectResponse:
    profile = db.get(SearchProfile, profile_id)
    if profile is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Profile not found")
    profile.is_active = not profile.is_active
    profile.updated_at_utc = utc_now()
    db.commit()
    return RedirectResponse(url="/profiles", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/profiles/{profile_id}/delete", dependencies=[Depends(verify_csrf)])
def delete_profile(profile_id: int, db: Session = Depends(get_db)) -> RedirectResponse:
    profile = db.get(SearchProfile, profile_id)
    if profile is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Profile not found")
    db.delete(profile)
    db.commit()
    return RedirectResponse(url="/profiles", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/listings/{listing_id}/notes", dependencies=[Depends(verify_csrf)])
def add_listing_note(
    request: Request,
    listing_id: int,
    body: str = Form(...),
    db: Session = Depends(get_db),
) -> Response:
    listing = db.get(Listing, listing_id)
    if listing is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Listing not found")

    cleaned_body = body.strip()
    if not cleaned_body:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Note cannot be empty")

    db.add(ListingNote(listing_id=listing.id, body=cleaned_body[:4000], created_at_utc=utc_now()))
    db.commit()

    if request.headers.get("HX-Request", "").lower() == "true":
        notes = list(
            db.execute(
                select(ListingNote)
                .where(ListingNote.listing_id == listing.id)
                .order_by(ListingNote.created_at_utc.desc())
            )
            .scalars()
            .all()
        )
        templates = request.app.state.templates
        return templates.TemplateResponse(
            request,
            "partials/notes_list.html",
            _base_context(request, db, listing=listing, notes=notes),
        )

    return RedirectResponse(url=f"/listings/{listing_id}", status_code=status.HTTP_303_SEE_OTHER)


@router.get("/inbox", response_class=HTMLResponse)
def inbox_list(
    request: Request,
    view: str = Query(default="active"),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    stmt = select(EmailMessage).order_by(EmailMessage.received_at_utc.desc(), EmailMessage.id.desc())
    if view == "failed":
        stmt = stmt.where(
            EmailMessage.processing_state.in_(
                [
                    EmailProcessingState.PARSE_FAILED.value,
                    EmailProcessingState.FORWARD_FAILED.value,
                    EmailProcessingState.REQUIRES_REVIEW.value,
                ]
            )
        )
    elif view == "archived":
        stmt = stmt.where(EmailMessage.processing_state == EmailProcessingState.ARCHIVED.value)
    elif view == "all":
        pass
    else:
        view = "active"
        stmt = stmt.where(
            or_(
                EmailMessage.classification.in_(NON_SEARCH_CLASSIFICATIONS),
                EmailMessage.processing_state.in_(
                    [
                        EmailProcessingState.PARSE_FAILED.value,
                        EmailProcessingState.FORWARD_FAILED.value,
                        EmailProcessingState.REQUIRES_REVIEW.value,
                    ]
                ),
            ),
            EmailMessage.processing_state != EmailProcessingState.ARCHIVED.value,
        )

    messages = list(db.execute(stmt.limit(200)).scalars().all())
    parsed_attachments = {m.id: json.loads(m.attachments_json or "[]") for m in messages}
    templates = request.app.state.templates
    return templates.TemplateResponse(
        request,
        "inbox.html",
        _base_context(
            request,
            db,
            messages=messages,
            attachments_by_id=parsed_attachments,
            active_view=view,
        ),
    )


@router.get("/inbox/{email_id}", response_class=HTMLResponse)
def inbox_detail(
    request: Request,
    email_id: int,
    db: Session = Depends(get_db),
) -> HTMLResponse:
    email_row = db.execute(
        select(EmailMessage)
        .options(
            selectinload(EmailMessage.forwarding_events),
            selectinload(EmailMessage.processing_errors),
            selectinload(EmailMessage.observations),
        )
        .where(EmailMessage.id == email_id)
    ).scalar_one_or_none()
    if email_row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Email not found")

    if not email_row.is_read:
        email_row.is_read = True
        db.commit()

    attachments = json.loads(email_row.attachments_json or "[]")
    templates = request.app.state.templates
    return templates.TemplateResponse(
        request,
        "inbox_detail.html",
        _base_context(request, db, email=email_row, attachments=attachments),
    )


@router.post("/inbox/{email_id}/archive", dependencies=[Depends(verify_csrf)])
def inbox_archive(email_id: int, db: Session = Depends(get_db)) -> RedirectResponse:
    email_row = db.get(EmailMessage, email_id)
    if email_row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Email not found")
    email_row.processing_state = EmailProcessingState.ARCHIVED.value
    email_row.is_read = True
    db.commit()
    return RedirectResponse(url="/inbox", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/inbox/{email_id}/unread", dependencies=[Depends(verify_csrf)])
def inbox_mark_unread(email_id: int, db: Session = Depends(get_db)) -> RedirectResponse:
    email_row = db.get(EmailMessage, email_id)
    if email_row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Email not found")
    email_row.is_read = False
    db.commit()
    return RedirectResponse(url="/inbox", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/inbox/{email_id}/retry-forward", dependencies=[Depends(verify_csrf)])
def inbox_retry_forward(
    request: Request,
    email_id: int,
    db: Session = Depends(get_db),
) -> RedirectResponse:
    settings = request.app.state.settings
    forwarder_factory = request.app.state.forwarder_factory
    forwarder = forwarder_factory(settings) if forwarder_factory else None
    try:
        retry_forward_email(db, email_id=email_id, settings=settings, forwarder=forwarder)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    return RedirectResponse(url=f"/inbox/{email_id}", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/inbox/{email_id}/reprocess", dependencies=[Depends(verify_csrf)])
def inbox_reprocess(
    request: Request,
    email_id: int,
    db: Session = Depends(get_db),
) -> RedirectResponse:
    settings = request.app.state.settings
    forwarder_factory = request.app.state.forwarder_factory
    forwarder = forwarder_factory(settings) if forwarder_factory else None
    try:
        reprocess_email(db, email_id=email_id, settings=settings, forwarder=forwarder)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    return RedirectResponse(url=f"/inbox/{email_id}", status_code=status.HTTP_303_SEE_OTHER)


@router.get("/health", response_class=HTMLResponse)
def health_page(
    request: Request,
    scanned: str = Query(default=""),
    fetched: str = Query(default=""),
    blocked: str = Query(default=""),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    settings = request.app.state.settings
    db_ok = True
    try:
        db.execute(text("SELECT 1"))
    except Exception:
        db_ok = False

    last_success_poll = db.execute(
        select(PollRun)
        .where(PollRun.status == "success")
        .order_by(PollRun.finished_at_utc.desc())
        .limit(1)
    ).scalar_one_or_none()

    last_notification = db.execute(
        select(EmailMessage)
        .where(EmailMessage.classification == EmailClassification.SEARCH_NOTIFICATION.value)
        .order_by(EmailMessage.received_at_utc.desc())
        .limit(1)
    ).scalar_one_or_none()

    total_messages = db.execute(select(func.count(EmailMessage.id))).scalar() or 0
    total_listings = db.execute(select(func.count(Listing.id))).scalar() or 0
    total_observations = db.execute(select(func.count(ListingObservation.id))).scalar() or 0
    duplicate_observations = max(0, int(total_observations) - int(total_listings))
    possible_reposts = (
        db.execute(
            select(func.count(ListingDuplicateLink.id)).where(
                ListingDuplicateLink.status != DuplicateLinkStatus.DISMISSED.value
            )
        ).scalar()
        or 0
    )
    active_profiles_count = (
        db.execute(
            select(func.count(SearchProfile.id)).where(SearchProfile.is_active.is_(True))
        ).scalar()
        or 0
    )
    pages_fetched_count = (
        db.execute(
            select(func.count(Listing.id)).where(
                Listing.page_fetch_status.in_(
                    [PageFetchStatus.FETCHED.value, PageFetchStatus.MANUAL.value]
                )
            )
        ).scalar()
        or 0
    )
    pages_blocked_count = (
        db.execute(
            select(func.count(Listing.id)).where(
                Listing.page_fetch_status == PageFetchStatus.BLOCKED.value
            )
        ).scalar()
        or 0
    )
    non_search_count = (
        db.execute(
            select(func.count(EmailMessage.id)).where(
                EmailMessage.classification.in_(NON_SEARCH_CLASSIFICATIONS)
            )
        ).scalar()
        or 0
    )
    forward_failures = (
        db.execute(
            select(func.count(EmailMessage.id)).where(
                EmailMessage.processing_state == EmailProcessingState.FORWARD_FAILED.value
            )
        ).scalar()
        or 0
    )
    parse_failures = (
        db.execute(
            select(func.count(EmailMessage.id)).where(
                EmailMessage.processing_state == EmailProcessingState.PARSE_FAILED.value
            )
        ).scalar()
        or 0
    )
    recent_polls = list(
        db.execute(select(PollRun).order_by(PollRun.started_at_utc.desc()).limit(10)).scalars().all()
    )
    recent_errors = list(
        db.execute(
            select(ProcessingError)
            .where(ProcessingError.resolved_at_utc.is_(None))
            .order_by(ProcessingError.created_at_utc.desc())
            .limit(15)
        )
        .scalars()
        .all()
    )

    templates = request.app.state.templates
    return templates.TemplateResponse(
        request,
        "health.html",
        _base_context(
            request,
            db,
            db_ok=db_ok,
            db_backend=settings.database.backend_name,
            imap_configured=settings.is_imap_configured(),
            forwarding_ready=settings.is_forwarding_ready(),
            polling_interval=settings.email.polling_interval_seconds,
            last_success_poll=last_success_poll,
            last_notification=last_notification,
            total_messages=total_messages,
            total_listings=total_listings,
            duplicate_observations=duplicate_observations,
            possible_reposts=possible_reposts,
            active_profiles_count=active_profiles_count,
            automatic_page_retrieval=settings.listings.automatic_page_retrieval,
            pages_fetched_count=pages_fetched_count,
            pages_blocked_count=pages_blocked_count,
            scanned_count=_parse_optional_int(scanned),
            fetched_count=_parse_optional_int(fetched),
            blocked_count=_parse_optional_int(blocked),
            non_search_count=non_search_count,
            forward_failures=forward_failures,
            parse_failures=parse_failures,
            recent_polls=recent_polls,
            recent_errors=recent_errors,
            poller_running=bool(getattr(request.app.state, "poller_task", None)),
        ),
    )


@router.post("/health/scan-duplicates", dependencies=[Depends(verify_csrf)])
def trigger_scan_duplicates(db: Session = Depends(get_db)) -> RedirectResponse:
    created = scan_all_possible_duplicates(db)
    db.commit()
    return RedirectResponse(url=f"/health?scanned={created}", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/health/fetch-pages", dependencies=[Depends(verify_csrf)])
async def trigger_fetch_pages(request: Request) -> RedirectResponse:
    def _run():
        with advisory_lock(request.app.state.engine, PAGE_FETCH_LOCK_ID, blocking=False) as ok:
            if not ok:
                return None
            return fetch_pending_listing_pages(
                request.app.state.session_factory,
                fetcher=request.app.state.page_fetcher,
            )

    async with request.app.state.fetch_lock:
        stats = await asyncio.to_thread(_run)
    if stats is None:
        return RedirectResponse(url="/health", status_code=status.HTTP_303_SEE_OTHER)
    return RedirectResponse(
        url=f"/health?fetched={stats.fetched}&blocked={stats.blocked}",
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.post("/health/poll-now", dependencies=[Depends(verify_csrf)])
async def trigger_poll_now(request: Request) -> RedirectResponse:
    settings = request.app.state.settings
    if not settings.is_imap_configured() and request.app.state.mailbox_client_factory is None:
        return RedirectResponse(url="/health", status_code=status.HTTP_303_SEE_OTHER)

    def _run_poll() -> None:
        with advisory_lock(request.app.state.engine, POLLER_LOCK_ID, blocking=False) as ok:
            if not ok:
                return
            client_factory = request.app.state.mailbox_client_factory
            forwarder_factory = request.app.state.forwarder_factory
            client = client_factory(settings) if client_factory else None
            forwarder = forwarder_factory(settings) if forwarder_factory else None
            poll_mailbox(
                request.app.state.session_factory,
                settings=settings,
                mailbox_client=client,
                forwarder=forwarder,
            )

    poll_lock: asyncio.Lock = request.app.state.poll_lock
    async with poll_lock:
        await asyncio.to_thread(_run_poll)

    return RedirectResponse(url="/health", status_code=status.HTTP_303_SEE_OTHER)


@router.get("/api/health", response_class=JSONResponse)
def api_health(request: Request, db: Session = Depends(get_db)) -> JSONResponse:
    settings = request.app.state.settings
    try:
        db.execute(text("SELECT 1"))
        db_ok = True
    except Exception:
        db_ok = False

    last_poll = db.execute(
        select(PollRun).order_by(PollRun.started_at_utc.desc()).limit(1)
    ).scalar_one_or_none()

    payload = {
        "status": "ok" if db_ok else "degraded",
        "version": APP_VERSION,
        "db_ok": db_ok,
        "db_backend": settings.database.backend_name,
        "imap_configured": settings.is_imap_configured(),
        "delete_source_messages": settings.email.retention.delete_source_messages,
        "automatic_page_retrieval": settings.listings.automatic_page_retrieval,
        "last_poll_status": last_poll.status if last_poll else "never",
    }
    code = status.HTTP_200_OK if db_ok else status.HTTP_503_SERVICE_UNAVAILABLE
    return JSONResponse(content=payload, status_code=code)

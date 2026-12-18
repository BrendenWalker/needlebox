"""Web routes for dashboard, listing details, non-search inbox, and health monitoring."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Generator
from typing import Any

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request, Response, status
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from sqlalchemy import func, or_, select, text
from sqlalchemy.orm import Session, selectinload

from app import APP_VERSION
from app.models import (
    EmailClassification,
    EmailMessage,
    EmailProcessingState,
    Listing,
    ListingNote,
    ListingObservation,
    PollRun,
    ProcessingError,
    ReviewEvent,
    utc_now,
)
from app.services.ingest import poll_mailbox, reprocess_email, retry_forward_email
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


@router.get("/", response_class=HTMLResponse)
def dashboard(
    request: Request,
    tab: str = Query(default="new"),
    sort: str = Query(default="recent"),
    q: str = Query(default=""),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    allowed_tabs = {"new", "flagged", "rejected", "archived", "all"} | VALID_REVIEW_STATUSES
    active_tab = tab if tab in allowed_tabs else "new"

    stmt = select(Listing).options(selectinload(Listing.observations))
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
            )
        )

    if sort == "price_asc":
        stmt = stmt.order_by(Listing.asking_price.is_(None), Listing.asking_price.asc())
    elif sort == "price_desc":
        stmt = stmt.order_by(Listing.asking_price.is_(None), Listing.asking_price.desc())
    elif sort == "title":
        stmt = stmt.order_by(Listing.title.asc())
    else:
        sort = "recent"
        stmt = stmt.order_by(Listing.first_seen_at_utc.desc(), Listing.id.desc())

    listings = list(db.execute(stmt.limit(200)).scalars().all())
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
        ),
    )


@router.post("/listings/{listing_id}/status", dependencies=[Depends(verify_csrf)])
def update_listing_status(
    request: Request,
    listing_id: int,
    new_status: str = Form(...),
    current_tab: str = Form(default="new"),
    source: str = Form(default="dashboard"),
    db: Session = Depends(get_db),
) -> Response:
    if new_status not in VALID_REVIEW_STATUSES:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid review status")

    listing = db.execute(
        select(Listing)
        .options(selectinload(Listing.observations))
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
        templates = request.app.state.templates
        return templates.TemplateResponse(
            request,
            "partials/listing_row.html",
            _base_context(request, db, listing=listing, active_tab=current_tab),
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

    templates = request.app.state.templates
    return templates.TemplateResponse(
        request,
        "listing_detail.html",
        _base_context(request, db, listing=listing),
    )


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
def health_page(request: Request, db: Session = Depends(get_db)) -> HTMLResponse:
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
            imap_configured=settings.is_imap_configured(),
            forwarding_ready=settings.is_forwarding_ready(),
            polling_interval=settings.email.polling_interval_seconds,
            last_success_poll=last_success_poll,
            last_notification=last_notification,
            total_messages=total_messages,
            total_listings=total_listings,
            duplicate_observations=duplicate_observations,
            non_search_count=non_search_count,
            forward_failures=forward_failures,
            parse_failures=parse_failures,
            recent_polls=recent_polls,
            recent_errors=recent_errors,
            poller_running=bool(getattr(request.app.state, "poller_task", None)),
        ),
    )


@router.post("/health/poll-now", dependencies=[Depends(verify_csrf)])
async def trigger_poll_now(request: Request) -> RedirectResponse:
    settings = request.app.state.settings
    if not settings.is_imap_configured() and request.app.state.mailbox_client_factory is None:
        return RedirectResponse(url="/health", status_code=status.HTTP_303_SEE_OTHER)

    poll_lock: asyncio.Lock = request.app.state.poll_lock
    async with poll_lock:
        client_factory = request.app.state.mailbox_client_factory
        forwarder_factory = request.app.state.forwarder_factory
        client = client_factory(settings) if client_factory else None
        forwarder = forwarder_factory(settings) if forwarder_factory else None
        await asyncio.to_thread(
            poll_mailbox,
            request.app.state.session_factory,
            settings=settings,
            mailbox_client=client,
            forwarder=forwarder,
        )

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
        "imap_configured": settings.is_imap_configured(),
        "delete_source_messages": settings.email.retention.delete_source_messages,
        "last_poll_status": last_poll.status if last_poll else "never",
    }
    code = status.HTTP_200_OK if db_ok else status.HTTP_503_SERVICE_UNAVAILABLE
    return JSONResponse(content=payload, status_code=code)

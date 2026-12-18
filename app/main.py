"""FastAPI application factory, security headers, single-worker poller, and Jinja2 setup."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.base import BaseHTTPMiddleware

from app import APP_VERSION
from app.config import Settings, load_settings
from app.db import (
    PAGE_FETCH_LOCK_ID,
    POLLER_LOCK_ID,
    advisory_lock,
    create_db_engine,
    create_session_factory,
)
from app.models import Base
from app.parsing.url_utils import extract_seller_type_from_url
from app.services.ingest import poll_mailbox
from app.services.page_fetcher import PageFetcherFn, fetch_pending_listing_pages
from app.web.auth import OptionalBasicAuthMiddleware
from app.web.csrf import CsrfCookieMiddleware
from app.web.routes import router

logger = logging.getLogger(__name__)

APP_DIR = Path(__file__).resolve().parent
TEMPLATES_DIR = APP_DIR / "templates"
STATIC_DIR = APP_DIR / "static"

CSP_POLICY = (
    "default-src 'self'; "
    "img-src 'self'; "
    "script-src 'self'; "
    "style-src 'self'; "
    "base-uri 'none'; "
    "frame-ancestors 'none'; "
    "form-action 'self'"
)


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    """Attach strict CSP and defensive headers to every response."""

    async def dispatch(
        self,
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        response = await call_next(request)
        response.headers["Content-Security-Policy"] = CSP_POLICY
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        return response


def _configure_logging(level_name: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level_name.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )


async def _background_poller(app: FastAPI, stop_event: asyncio.Event) -> None:
    settings: Settings = app.state.settings
    interval = settings.email.polling_interval_seconds
    logger.info(
        "Background mailbox poller started (interval=%ss, db_backend=%s, "
        "delete_source_messages=%s, automatic_page_retrieval=%s)",
        interval,
        settings.database.backend_name,
        settings.email.retention.delete_source_messages,
        settings.listings.automatic_page_retrieval,
    )

    def _poll_with_cluster_lock() -> None:
        with advisory_lock(app.state.engine, POLLER_LOCK_ID, blocking=False) as acquired:
            if not acquired:
                logger.info("Skipping mailbox poll: another replica holds the poller lock.")
                return
            client_factory = app.state.mailbox_client_factory
            forwarder_factory = app.state.forwarder_factory
            client = client_factory(settings) if client_factory else None
            forwarder = forwarder_factory(settings) if forwarder_factory else None
            poll_mailbox(
                app.state.session_factory,
                settings=settings,
                mailbox_client=client,
                forwarder=forwarder,
            )

    def _fetch_with_cluster_lock() -> None:
        with advisory_lock(app.state.engine, PAGE_FETCH_LOCK_ID, blocking=False) as acquired:
            if not acquired:
                logger.info("Skipping page retrieval: another replica holds the fetch lock.")
                return
            stats = fetch_pending_listing_pages(
                app.state.session_factory,
                fetcher=app.state.page_fetcher,
                stop_check=stop_event.is_set,
            )
            if stats.attempted > 0:
                logger.info(
                    "Background page retrieval finished (attempted=%s fetched=%s "
                    "expired=%s blocked=%s failed=%s)",
                    stats.attempted,
                    stats.fetched,
                    stats.expired,
                    stats.blocked,
                    stats.failed,
                )

    while not stop_event.is_set():
        try:
            async with app.state.poll_lock:
                await asyncio.to_thread(_poll_with_cluster_lock)
        except Exception:
            logger.exception("Unhandled error during background mailbox poll")

        if settings.listings.automatic_page_retrieval and not stop_event.is_set():
            try:
                async with app.state.fetch_lock:
                    await asyncio.to_thread(_fetch_with_cluster_lock)
            except Exception:
                logger.exception("Unhandled error during background page retrieval")

        try:
            await asyncio.wait_for(stop_event.wait(), timeout=interval)
        except TimeoutError:
            continue
    logger.info("Background mailbox poller stopped cleanly")


def create_app(
    settings: Settings | None = None,
    *,
    start_poller: bool = True,
    auto_create_tables: bool = False,
    mailbox_client_factory: Callable[[Settings], Any] | None = None,
    forwarder_factory: Callable[[Settings], Any] | None = None,
    page_fetcher: PageFetcherFn | None = None,
) -> FastAPI:
    cfg = settings or load_settings()
    _configure_logging(cfg.application.log_level)

    engine = create_db_engine(cfg.database.effective_target)
    if auto_create_tables:
        Base.metadata.create_all(engine)
    session_factory = create_session_factory(engine)

    templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
    tz = cfg.application.tzinfo

    def format_local_dt(value: datetime | None) -> str:
        if value is None:
            return "Unknown"
        return value.astimezone(tz).strftime("%Y-%m-%d %H:%M %Z")

    def format_price(value: int | None) -> str:
        if value is None:
            return "Unknown"
        return f"${value:,}"

    def format_status_label(value: str | None) -> str:
        if value == "flagged":
            return "saved"
        return (value or "unknown").replace("_", " ")

    def resolve_seller_type(listing: Any) -> str | None:
        stored = getattr(listing, "seller_type", None)
        if stored in ("owner", "dealer"):
            return str(stored)
        return extract_seller_type_from_url(getattr(listing, "canonical_url", None))

    templates.env.filters["local_dt"] = format_local_dt
    templates.env.filters["format_price"] = format_price
    templates.env.filters["status_label"] = format_status_label
    templates.env.filters["seller_type"] = resolve_seller_type

    @asynccontextmanager
    async def lifespan(app_instance: FastAPI) -> AsyncIterator[None]:
        stop_event = asyncio.Event()
        poller_task: asyncio.Task[None] | None = None
        if start_poller and (cfg.is_imap_configured() or mailbox_client_factory is not None):
            poller_task = asyncio.create_task(_background_poller(app_instance, stop_event))
            app_instance.state.poller_task = poller_task
        else:
            app_instance.state.poller_task = None
            if start_poller:
                logger.info(
                    "IMAP not configured yet; background poller idle until credentials are provided."
                )
        try:
            yield
        finally:
            stop_event.set()
            if poller_task is not None:
                poller_task.cancel()
                try:
                    await poller_task
                except asyncio.CancelledError:
                    pass
            engine.dispose()

    app = FastAPI(title="Needlebox", version=APP_VERSION, lifespan=lifespan)
    app.state.settings = cfg
    app.state.engine = engine
    app.state.session_factory = session_factory
    app.state.templates = templates
    app.state.poll_lock = asyncio.Lock()
    app.state.fetch_lock = asyncio.Lock()
    app.state.mailbox_client_factory = mailbox_client_factory
    app.state.forwarder_factory = forwarder_factory
    app.state.page_fetcher = page_fetcher

    app.add_middleware(SecurityHeadersMiddleware)
    app.add_middleware(
        CsrfCookieMiddleware,
        secret=cfg.secrets.csrf_secret.get_secret_value(),
    )
    if cfg.web.require_auth:
        app.add_middleware(
            OptionalBasicAuthMiddleware,
            username=cfg.secrets.web_auth_username,
            password=cfg.secrets.web_auth_password.get_secret_value(),
        )

    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
    app.include_router(router)
    return app


def get_app() -> FastAPI:
    """ASGI factory entrypoint for uvicorn (`uvicorn app.main:get_app --factory`)."""
    return create_app()

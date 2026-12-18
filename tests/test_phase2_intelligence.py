"""Tests for Phase 2 intelligence: price history, generic search profiles, and repost detection."""

from __future__ import annotations

import re
from pathlib import Path

from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import inspect, select

from app.db import build_sqlite_url, create_db_engine
from app.main import create_app
from app.models import DuplicateLinkStatus, Listing, ListingDuplicateLink, SearchProfile
from app.services.ingest import ingest_raw_email_bytes, reprocess_email
from app.services.intelligence import (
    build_price_history,
    evaluate_profile,
    listing_price_delta,
    parse_keyword_list,
    scan_all_possible_duplicates,
)
from tests.conftest import FakeForwarder, build_raw_email, make_test_settings


def _extract_csrf(html_body: str) -> str:
    match = re.search(r'"X-CSRF-Token":\s*"([^"]+)"', html_body)
    assert match is not None, "CSRF token not found in HTML response"
    return match.group(1)


def _ingest(session, raw: bytes, uid: int, settings):
    email_row, _, _ = ingest_raw_email_bytes(
        session,
        raw_rfc822=raw,
        mailbox="INBOX",
        uidvalidity=1001,
        imap_uid=uid,
        settings=settings,
        forwarder=FakeForwarder(),
    )
    return email_row


def test_out_of_order_price_history_and_price_drop_filter(
    tmp_db_path: str, db_session_factory
) -> None:
    settings = make_test_settings(tmp_db_path)

    newer_email = build_raw_email(
        sender="alerts@alerts.craigslist.org",
        subject="(2 new results) cargo",
        date_header="Fri, 18 Dec 2026 18:00:00 +0000",
        plain_body=(
            "2022 Enclosed Cargo Box 12ft - $4,000 (Tacoma)\n"
            "https://seattle.craigslist.org/tac/tro/d/tacoma-cargo-box/7788001122.html\n\n"
            "Placeholder Free Listing - $0 (Seattle)\n"
            "https://seattle.craigslist.org/see/tro/d/seattle-placeholder/7788009999.html\n"
        ),
    )
    older_email = build_raw_email(
        sender="alerts@alerts.craigslist.org",
        subject="(1 new results) cargo",
        date_header="Wed, 16 Dec 2026 12:00:00 +0000",
        plain_body=(
            "2022 Enclosed Cargo Box 12ft - $4,500 (Tacoma)\n"
            "https://seattle.craigslist.org/tac/tro/d/tacoma-cargo-box/7788001122.html\n"
        ),
    )
    middle_same_price = build_raw_email(
        sender="alerts@alerts.craigslist.org",
        subject="(1 new results) cargo",
        date_header="Thu, 17 Dec 2026 12:00:00 +0000",
        plain_body=(
            "2022 Enclosed Cargo Box 12ft - $4,500 (Tacoma)\n"
            "https://seattle.craigslist.org/tac/tro/d/tacoma-cargo-box/7788001122.html\n"
        ),
    )

    with db_session_factory() as session:
        # Deliberately ingest newer email before older emails.
        _ingest(session, newer_email, 1, settings)
        _ingest(session, older_email, 2, settings)
        _ingest(session, middle_same_price, 3, settings)

        listing = session.execute(
            select(Listing).where(Listing.external_id == "7788001122")
        ).scalar_one()
        assert listing.original_asking_price == 4500
        assert listing.asking_price == 4000
        assert listing_price_delta(listing) == -500

        history = build_price_history(listing.observations)
        assert [(p.price, p.delta) for p in history] == [(4500, None), (4000, -500)]

        placeholder = session.execute(
            select(Listing).where(Listing.external_id == "7788009999")
        ).scalar_one()
        assert listing_price_delta(placeholder) is None
        listing_id = listing.id

    app = create_app(settings, start_poller=False, auto_create_tables=True)
    with TestClient(app) as client:
        resp = client.get("/?tab=new&price_drops=true&sort=price_drop")
        assert resp.status_code == 200
        assert "2022 Enclosed Cargo Box 12ft" in resp.text
        assert "-$500" in resp.text
        assert "Placeholder Free Listing" not in resp.text

        detail = client.get(f"/listings/{listing_id}")
        assert detail.status_code == 200
        assert "Price History (2)" in detail.text
        assert "$4,500" in detail.text
        assert "-$500" in detail.text


def test_generic_search_profiles_crud_validation_and_dashboard_filtering(
    tmp_db_path: str, db_session_factory
) -> None:
    assert parse_keyword_list("a, Steel , steel, ramp door;  , x") == ["Steel", "ramp door"]

    settings = make_test_settings(tmp_db_path)
    raw = build_raw_email(
        sender="alerts@alerts.craigslist.org",
        subject="(3 new results) workbench",
        plain_body=(
            "Heavy Duty Steel Workbench 8ft - $350 (Tacoma)\n"
            "https://seattle.craigslist.org/tac/tls/d/steel-workbench/8800001111.html\n\n"
            "Broken Salvage Workbench parts only - $90 (Seattle)\n"
            "https://seattle.craigslist.org/see/tls/d/salvage-workbench/8800002222.html\n\n"
            "Vintage Oak Workbench - $900 (Portland)\n"
            "https://portland.craigslist.org/mlt/tls/d/oak-workbench/8800003333.html\n"
        ),
    )
    with db_session_factory() as session:
        _ingest(session, raw, 10, settings)

    app = create_app(settings, start_poller=False, auto_create_tables=True)
    with TestClient(app) as client:
        page = client.get("/profiles")
        assert page.status_code == 200
        csrf = _extract_csrf(page.text)

        # Missing CSRF must fail with 403.
        no_csrf = client.post("/profiles", data={"name": "Unauthorized"})
        assert no_csrf.status_code == 403

        # Invalid bounds (min > max) returns 400 with clear error.
        bad = client.post(
            "/profiles",
            data={
                "csrf_token": csrf,
                "name": "Bad Bounds",
                "min_price": "500",
                "max_price": "200",
            },
        )
        assert bad.status_code == 400
        assert "Minimum price cannot exceed maximum price" in bad.text

        # Valid generic profile creation.
        created = client.post(
            "/profiles",
            data={
                "csrf_token": csrf,
                "name": "Shop Bench",
                "region_filter": "seattle",
                "max_price": "600",
                "ideal_max_price": "400",
                "required_keywords": "workbench",
                "preferred_keywords": "steel, heavy duty",
                "excluded_keywords": "salvage, broken",
                "preferred_locations": "Tacoma",
            },
            follow_redirects=False,
        )
        assert created.status_code == 303

        # Duplicate name rejected cleanly with 400.
        dup = client.post(
            "/profiles",
            data={"csrf_token": csrf, "name": "Shop Bench"},
        )
        assert dup.status_code == 400
        assert "already exists" in dup.text

        with db_session_factory() as session:
            prof = session.execute(
                select(SearchProfile).where(SearchProfile.name == "Shop Bench")
            ).scalar_one()
            profile_id = prof.id

        # Empty profile query param must work without 422.
        assert client.get("/?tab=new&profile=").status_code == 200

        # Dashboard with profile + hide_excluded keeps only the matching steel workbench.
        filtered = client.get(
            f"/?tab=new&profile={profile_id}&sort=profile_match&hide_excluded=true"
        )
        assert filtered.status_code == 200
        assert "Heavy Duty Steel Workbench 8ft" in filtered.text
        assert "Fits 100%" in filtered.text
        assert "Broken Salvage Workbench" not in filtered.text
        assert "Vintage Oak Workbench" not in filtered.text

        # Toggle pause and delete.
        toggle = client.post(
            f"/profiles/{profile_id}/toggle",
            data={"csrf_token": csrf},
            follow_redirects=False,
        )
        assert toggle.status_code == 303
        with db_session_factory() as session:
            prof = session.get(SearchProfile, profile_id)
            assert prof is not None and prof.is_active is False

        deleted = client.post(
            f"/profiles/{profile_id}/delete",
            data={"csrf_token": csrf},
            follow_redirects=False,
        )
        assert deleted.status_code == 303
        with db_session_factory() as session:
            assert session.get(SearchProfile, profile_id) is None


def test_possible_repost_detection_short_title_guard_and_triage_persistence(
    tmp_db_path: str, db_session_factory
) -> None:
    settings = make_test_settings(tmp_db_path)
    email1 = build_raw_email(
        sender="alerts@alerts.craigslist.org",
        subject="(2 new results) tools",
        date_header="Thu, 17 Dec 2026 10:00:00 +0000",
        plain_body=(
            "2021 Dewalt Table Saw 10 inch with stand - $450 (Tacoma)\n"
            "https://seattle.craigslist.org/tac/tls/d/dewalt-table-saw/9900001001.html\n\n"
            "Saw - $50 (Seattle)\n"
            "https://seattle.craigslist.org/see/tls/d/short-saw-one/9900002001.html\n"
        ),
    )
    email2 = build_raw_email(
        sender="alerts@alerts.craigslist.org",
        subject="(2 new results) tools",
        date_header="Fri, 18 Dec 2026 10:00:00 +0000",
        plain_body=(
            "2021 DeWalt Table Saw 10-inch w/ stand!! - $440 (Tacoma)\n"
            "https://seattle.craigslist.org/tac/tls/d/dewalt-table-saw-repost/9900001002.html\n\n"
            "Saw - $50 (Seattle)\n"
            "https://seattle.craigslist.org/see/tls/d/short-saw-two/9900002002.html\n"
        ),
    )

    with db_session_factory() as session:
        _ingest(session, email1, 20, settings)
        e2 = _ingest(session, email2, 21, settings)

        links = list(session.execute(select(ListingDuplicateLink)).scalars().all())
        # Short generic "Saw" listings must NOT produce a false duplicate link.
        assert len(links) == 1
        link = links[0]
        assert link.listing_a_id < link.listing_b_id
        assert link.status == DuplicateLinkStatus.CANDIDATE.value
        assert link.similarity_score >= 0.75

        first_listing = session.execute(
            select(Listing).where(Listing.external_id == "9900001001")
        ).scalar_one()
        repost_listing = session.execute(
            select(Listing).where(Listing.external_id == "9900001002")
        ).scalar_one()
        first_listing.review_status = "rejected"
        session.commit()

        link_id = link.id
        repost_id = repost_listing.id
        email2_id = e2.id

    app = create_app(settings, start_poller=False, auto_create_tables=True)
    with TestClient(app) as client:
        # Dashboard badge surfaces the peer's Rejected status.
        dash = client.get("/?tab=new")
        assert dash.status_code == 200
        assert "Possible repost" in dash.text
        assert "(rejected)" in dash.text
        csrf = _extract_csrf(dash.text)

        # Dismiss via HTMX endpoint.
        dismissed = client.post(
            f"/duplicates/{link_id}/status",
            data={
                "csrf_token": csrf,
                "listing_id": str(repost_id),
                "new_status": "dismissed",
            },
            headers={"HX-Request": "true"},
        )
        assert dismissed.status_code == 200
        assert "dismissed" in dismissed.text

        # Dashboard hides dismissed repost badge.
        dash_after = client.get("/?tab=new")
        assert "Possible repost" not in dash_after.text

        # Reprocessing and full scan must NEVER overwrite user's dismissed decision.
        with db_session_factory() as session:
            reprocess_email(session, email_id=email2_id, settings=settings, forwarder=FakeForwarder())
            scan_all_possible_duplicates(session)
            session.commit()
            refreshed = session.get(ListingDuplicateLink, link_id)
            assert refreshed is not None
            assert refreshed.status == DuplicateLinkStatus.DISMISSED.value

        # Health manual scan route works with CSRF.
        scan_resp = client.post(
            "/health/scan-duplicates",
            data={"csrf_token": csrf},
            follow_redirects=False,
        )
        assert scan_resp.status_code == 303
        assert scan_resp.headers["location"].startswith("/health?scanned=")


def test_alembic_upgrade_0001_to_0002_and_downgrade(tmp_path: Path) -> None:
    db_file = tmp_path / "phase2_mig.db"
    alembic_cfg = Config("alembic.ini")
    alembic_cfg.set_main_option("sqlalchemy.url", build_sqlite_url(str(db_file)))

    command.upgrade(alembic_cfg, "0001_initial_phase1")
    engine = create_db_engine(str(db_file))
    tables_v1 = set(inspect(engine).get_table_names())
    assert "search_profiles" not in tables_v1
    assert "listing_duplicate_links" not in tables_v1

    command.upgrade(alembic_cfg, "head")
    tables_v2 = set(inspect(engine).get_table_names())
    assert {"search_profiles", "listing_duplicate_links"}.issubset(tables_v2)

    command.downgrade(alembic_cfg, "0001_initial_phase1")
    tables_down = set(inspect(engine).get_table_names())
    assert "search_profiles" not in tables_down
    assert "listing_duplicate_links" not in tables_down
    engine.dispose()


def test_evaluate_profile_handles_unknown_price_as_partial() -> None:
    listing = Listing(
        canonical_url="https://seattle.craigslist.org/see/for/d/item/1234567890.html",
        title="Custom Storage Rack",
        asking_price=None,
        region="seattle",
    )
    profile = SearchProfile(
        name="Budget Rack",
        max_price=500,
        required_keywords_json='["storage"]',
        preferred_keywords_json="[]",
        excluded_keywords_json="[]",
        preferred_locations_json="[]",
    )
    ev = evaluate_profile(listing, profile)
    assert ev.status == "partial"
    assert any("Price unknown" in r for r in ev.failed_reasons)


def test_scan_all_possible_duplicates_handles_unflushed_pairs_without_unique_error(
    db_session_factory,
) -> None:
    """Regression: full scan over two unlinked reposts in one autoflush=False transaction."""
    with db_session_factory() as session:
        a = Listing(
            external_id="5550001111",
            canonical_url="https://sacramento.craigslist.org/tro/d/a/5550001111.html",
            title="2023 Enclosed Cargo Trailer 6x12 Ramp Door",
            asking_price=5200,
            region="sacramento",
        )
        b = Listing(
            external_id="5550002222",
            canonical_url="https://sacramento.craigslist.org/tro/d/b/5550002222.html",
            title="2023 Enclosed Cargo Trailer 6x12 Ramp Door!!",
            asking_price=5100,
            region="sacramento",
        )
        session.add_all([a, b])
        session.commit()

        created = scan_all_possible_duplicates(session)
        session.commit()
        assert created == 1
        links = list(session.execute(select(ListingDuplicateLink)).scalars().all())
        assert len(links) == 1
        assert links[0].listing_a_id < links[0].listing_b_id


def test_repost_detector_ignores_conflicting_dimensions_and_prunes_stale_candidates(
    db_session_factory,
) -> None:
    """Templated dealer ads with different dimensions (6x12 vs 7x14) must not link."""
    with db_session_factory() as session:
        a = Listing(
            external_id="6660001111",
            canonical_url="https://sacramento.craigslist.org/tro/d/a/6660001111.html",
            title="2026 Enclosed Cargo Trailer 6x12 Ramp Door",
            asking_price=5200,
            region="sacramento",
        )
        b = Listing(
            external_id="6660002222",
            canonical_url="https://sacramento.craigslist.org/tro/d/b/6660002222.html",
            title="2026 Enclosed Cargo Trailer 7x14 Ramp Door",
            asking_price=6400,
            region="sacramento",
        )
        session.add_all([a, b])
        session.commit()

        # Simulate a stale candidate link from an older looser threshold.
        stale = ListingDuplicateLink(
            listing_a_id=min(a.id, b.id),
            listing_b_id=max(a.id, b.id),
            similarity_score=0.79,
            reasons_json='["Title similarity 79%"]',
            status=DuplicateLinkStatus.CANDIDATE.value,
        )
        session.add(stale)
        session.commit()

        created = scan_all_possible_duplicates(session)
        session.commit()
        assert created == 0
        assert session.execute(select(ListingDuplicateLink)).scalars().all() == []

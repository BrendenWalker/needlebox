"""Tests for opt-in Craigslist page retrieval, SSRF guards, extraction, and profile scoring."""

from __future__ import annotations

import re
import urllib.request
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import inspect, select

from app.db import build_sqlite_url, create_db_engine
from app.main import create_app
from app.models import (
    Listing,
    ListingAvailabilityStatus,
    ListingReviewStatus,
    PageFetchStatus,
    SearchProfile,
)
from app.services.intelligence import evaluate_profile
from app.services.page_fetcher import (
    PageFetchOutcome,
    UnsafeFetchUrlError,
    _SafeCraigslistRedirectHandler,
    extract_craigslist_page_details,
    extract_craigslist_page_text,
    fetch_pending_listing_pages,
    validate_craigslist_fetch_url,
)
from tests.conftest import make_test_settings


def _extract_csrf(html_body: str) -> str:
    match = re.search(r'"X-CSRF-Token":\s*"([^"]+)"', html_body)
    assert match is not None, "CSRF token not found in HTML response"
    return match.group(1)


def test_validate_craigslist_fetch_url_blocks_ssrf_and_private_ips() -> None:
    public_dns = lambda host, port: ["208.82.238.129"]

    ok_classic = validate_craigslist_fetch_url(
        "https://seattle.craigslist.org/tac/tro/d/cargo-box/7812345678.html",
        resolve_host=public_dns,
    )
    assert ok_classic == "https://seattle.craigslist.org/tac/tro/d/cargo-box/7812345678.html"

    ok_view = validate_craigslist_fetch_url(
        "https://www.craigslist.org/view/d/enclosed-trailer/abcDEF123456",
        resolve_host=public_dns,
    )
    assert ok_view == "https://www.craigslist.org/view/d/enclosed-trailer/abcDEF123456"

    # Non-Craigslist or excluded subdomain must fail.
    for bad_url in (
        "https://evil.example.com/tro/d/foo/7812345678.html",
        "https://accounts.craigslist.org/login",
        "https://seattle.craigslist.org/search/tro",
        "https://seattle.craigslist.org:8443/tac/tro/d/cargo/7812345678.html",
    ):
        with pytest.raises(UnsafeFetchUrlError):
            validate_craigslist_fetch_url(bad_url, resolve_host=public_dns)

    # Loopback, RFC1918, cloud metadata, and IPv6 loopback must all fail.
    for private_ip in ("127.0.0.1", "10.0.0.5", "192.168.1.10", "169.254.169.254", "::1"):
        with pytest.raises(UnsafeFetchUrlError, match="non-public"):
            validate_craigslist_fetch_url(
                "https://seattle.craigslist.org/tac/tro/d/cargo-box/7812345678.html",
                resolve_host=lambda h, p, ip=private_ip: [ip],
            )


def test_redirect_handler_revalidates_every_hop_and_caps_redirects() -> None:
    public_dns = lambda host, port: ["208.82.238.129"]
    handler = _SafeCraigslistRedirectHandler(max_redirects=2, resolve_host=public_dns)
    req = urllib.request.Request("https://www.craigslist.org/view/d/item/abcDEF123456")

    # Redirect to off-domain metadata endpoint is blocked.
    with pytest.raises(UnsafeFetchUrlError):
        handler.redirect_request(
            req, None, 302, "Found", {}, "http://169.254.169.254/latest/meta-data/"
        )

    # Redirect cap enforced.
    handler2 = _SafeCraigslistRedirectHandler(max_redirects=1, resolve_host=public_dns)
    hop1 = handler2.redirect_request(
        req,
        None,
        302,
        "Found",
        {},
        "https://seattle.craigslist.org/tac/tro/d/item/7812345678.html",
    )
    assert hop1 is not None
    with pytest.raises(UnsafeFetchUrlError, match="maximum redirect"):
        handler2.redirect_request(
            hop1,
            None,
            302,
            "Found",
            {},
            "https://seattle.craigslist.org/tac/tro/d/item/7812345679.html",
        )


def test_extract_craigslist_page_text_handles_body_attrs_expired_and_blocked() -> None:
    sample_html = """
    <html><body>
      <script>alert('xss')</script>
      <section id="postingbody">
        <div class="print-information print-qrcode-container">
          <p class="print-qrcode-label">QR Code Link to This Post</p>
        </div>
        Clean single-owner item with rear ramp door and electric brakes.
        Interior height is 78 inches.
      </section>
      <p class="attrgroup">
        <span>condition: <b>excellent</b></span>
        <span>size / dimensions: <b>6x12</b></span>
      </p>
    </body></html>
    """
    text, is_expired, is_blocked = extract_craigslist_page_text(sample_html)
    assert is_expired is False
    assert is_blocked is False
    assert text is not None
    assert "rear ramp door" in text
    assert "78 inches" in text
    assert "condition: excellent" in text
    assert "size / dimensions: 6x12" in text
    assert "QR Code Link" not in text
    assert "alert('xss')" not in text

    expired_html = "<html><body><div class='removed'><h2>This posting has been deleted by its author.</h2></div></body></html>"
    text_exp, is_exp, is_blk = extract_craigslist_page_text(expired_html)
    assert text_exp is None and is_exp is True and is_blk is False

    blocked_html = "<html><body><p>Your request has been blocked automatically.</p></body></html>"
    text_blk, is_exp2, is_blk2 = extract_craigslist_page_text(blocked_html)
    assert text_blk is None and is_exp2 is False and is_blk2 is True


def test_extract_craigslist_page_details_detects_seller_type_from_redirect_canonical_and_breadcrumbs() -> None:
    base_body = "<section id='postingbody'>6x12 enclosed trailer with ramp door. NO DEALERS please.</section>"

    # 1. Redirect final_url takes priority (even if body mentions "NO DEALERS").
    _, _, _, s1 = extract_craigslist_page_details(
        f"<html><body>{base_body}</body></html>",
        final_url="https://reno.craigslist.org/tro/d/trailer/7812345678.html",
    )
    assert s1 == "owner"

    # 2. Canonical <link> when final_url is a /view/d/ link.
    _, _, _, s2 = extract_craigslist_page_details(
        f"<html><head><link rel='canonical' href='https://reno.craigslist.org/trb/d/trailer/7812345678.html'></head><body>{base_body}</body></html>",
        final_url="https://www.craigslist.org/view/d/trailer/abcDEF123456",
    )
    assert s2 == "dealer"

    # 3. Breadcrumb category link (/search/trb).
    _, _, _, s3 = extract_craigslist_page_details(
        f"<html><body><ul class='breadcrumbs'><li class='crumb category'><p><a href='/search/trb'>trailers</a></p></li></ul>{base_body}</body></html>",
    )
    assert s3 == "dealer"

    # 4. Breadcrumb category text ("trailers - by owner") without category href.
    _, _, _, s4 = extract_craigslist_page_details(
        f"<html><body><ul class='breadcrumbs'><li class='crumb category'><p>trailers - by owner</p></li></ul>{base_body}</body></html>",
    )
    assert s4 == "owner"

    # 5. Parent section navigation slug: "for sale by dealer >" / "for sale by owner >"
    _, _, _, s_section_dealer = extract_craigslist_page_details(
        f"""<html><body>
          <header>
            <nav>
              <a href="/">reno</a> &gt;
              <a href="/search/sss?purveyor=dealer">for sale by dealer</a> &gt;
              <a href="/search/tra">trailers</a>
            </nav>
          </header>
          {base_body}
        </body></html>""",
    )
    assert s_section_dealer == "dealer"

    _, _, _, s_section_owner = extract_craigslist_page_details(
        f"""<html><body>
          <header>
            <nav><span>reno &gt;</span><span>for sale by owner &gt;</span><span>trailers</span></nav>
          </header>
          {base_body}
        </body></html>""",
    )
    assert s_section_owner == "owner"

    # 6. <select> dropdown in breadcrumb form containing both owner & dealer options only reads selected.
    _, _, _, s_select = extract_craigslist_page_details(
        f"""<html><body>
          <ul class="breadcrumbs">
            <li class="crumb section">
              <select name="catAbb">
                <option value="sso">for sale by owner</option>
                <option value="ssq" selected>for sale by dealer</option>
              </select>
            </li>
          </ul>
          {base_body}
        </body></html>""",
    )
    assert s_select == "dealer"

    # 7. JSON-LD BreadcrumbList (modern 2026 /view/d/ format, including @graph wrapper).
    _, _, _, s_jsonld = extract_craigslist_page_details(
        f"""<html><head>
          <script type="application/ld+json">
          {{
            "@context": "https://schema.org",
            "@graph": [
              {{
                "@type": "BreadcrumbList",
                "itemListElement": [
                  {{"@type": "ListItem", "position": 1, "name": "reno"}},
                  {{"@type": "ListItem", "position": 2, "name": "for sale by dealer"}},
                  {{"@type": "ListItem", "position": 3, "name": "trailers"}}
                ]
              }}
            ]
          }}
          </script>
        </head><body>{base_body}</body></html>""",
    )
    assert s_jsonld == "dealer"

    # 8. Ad body text mentioning "for sale by dealer" must NEVER spoof seller_type.
    spoof_body = "<section id='postingbody'>This is NOT for sale by dealer, private seller.</section>"
    _, _, _, s_spoof = extract_craigslist_page_details(f"<html><body>{spoof_body}</body></html>")
    assert s_spoof is None

    # 9. No category signal -> None (never guesses from body text).
    _, _, _, s5 = extract_craigslist_page_details(f"<html><body>{base_body}</body></html>")
    assert s5 is None


def test_batch_fetcher_backfills_previously_fetched_listings_missing_seller_type(
    db_session_factory,
) -> None:
    with db_session_factory() as session:
        already_fetched_unknown = Listing(
            external_id="2001",
            canonical_url="https://www.craigslist.org/view/d/dealer-unit/abcDEF2001",
            title="Previously Fetched Dealer Trailer",
            page_text="Existing body text",
            page_fetch_status=PageFetchStatus.FETCHED.value,
            page_fetch_attempts=1,
            seller_type=None,
            review_status=ListingReviewStatus.NEW.value,
        )
        already_fetched_known = Listing(
            external_id="2002",
            canonical_url="https://www.craigslist.org/view/d/owner-unit/abcDEF2002",
            title="Already Known Owner Trailer",
            page_text="Existing body text",
            page_fetch_status=PageFetchStatus.FETCHED.value,
            page_fetch_attempts=1,
            seller_type="owner",
            review_status=ListingReviewStatus.NEW.value,
        )
        session.add_all([already_fetched_unknown, already_fetched_known])
        session.commit()
        unknown_id = already_fetched_unknown.id

    called: list[str] = []

    def fake_fetcher(url: str) -> PageFetchOutcome:
        called.append(url)
        return PageFetchOutcome(
            status="fetched",
            page_text="Refreshed body text",
            seller_type="dealer",
            http_status=200,
        )

    stats = fetch_pending_listing_pages(
        db_session_factory,
        max_pages=10,
        delay_seconds=0.0,
        fetcher=fake_fetcher,
    )
    assert stats.fetched == 1
    assert len(called) == 1 and "abcDEF2001" in called[0]

    with db_session_factory() as session:
        refreshed = session.get(Listing, unknown_id)
        assert refreshed is not None
        assert refreshed.seller_type == "dealer"


def test_batch_fetcher_skips_rejected_and_manual_and_breaks_circuit_on_block(
    db_session_factory,
) -> None:
    with db_session_factory() as session:
        l_ok = Listing(
            external_id="1001",
            canonical_url="https://seattle.craigslist.org/tac/tro/d/ok/7800001001.html",
            title="Item One",
            review_status=ListingReviewStatus.NEW.value,
        )
        l_block = Listing(
            external_id="1002",
            canonical_url="https://seattle.craigslist.org/tac/tro/d/block/7800001002.html",
            title="Item Two",
            review_status=ListingReviewStatus.NEW.value,
        )
        l_after_block = Listing(
            external_id="1003",
            canonical_url="https://seattle.craigslist.org/tac/tro/d/after/7800001003.html",
            title="Item Three",
            review_status=ListingReviewStatus.NEW.value,
        )
        l_rejected = Listing(
            external_id="1004",
            canonical_url="https://seattle.craigslist.org/tac/tro/d/rej/7800001004.html",
            title="Item Four Rejected",
            review_status=ListingReviewStatus.REJECTED.value,
        )
        l_manual = Listing(
            external_id="1005",
            canonical_url="https://seattle.craigslist.org/tac/tro/d/man/7800001005.html",
            title="Item Five Manual",
            page_text="User pasted description",
            page_fetch_status=PageFetchStatus.MANUAL.value,
            review_status=ListingReviewStatus.NEW.value,
        )
        session.add_all([l_ok, l_block, l_after_block, l_rejected, l_manual])
        session.commit()

    called_urls: list[str] = []

    def fake_fetcher(url: str) -> PageFetchOutcome:
        called_urls.append(url)
        if "7800001002" in url:
            return PageFetchOutcome(status="blocked", http_status=403, error="HTTP 403")
        return PageFetchOutcome(status="fetched", page_text="Fetched body", http_status=200)

    stats = fetch_pending_listing_pages(
        db_session_factory,
        max_pages=10,
        delay_seconds=0.0,
        fetcher=fake_fetcher,
    )
    assert stats.circuit_broken is True
    assert stats.blocked == 1
    # Rejected and manual listings must never be fetched.
    assert not any("7800001004" in u or "7800001005" in u for u in called_urls)
    # Circuit breaker stops before fetching all remaining items.
    assert len(called_urls) < 3


def test_web_fetch_and_manual_paste_feed_profile_scoring_and_dashboard_search(
    tmp_db_path: str, db_session_factory
) -> None:
    settings = make_test_settings(tmp_db_path)
    with db_session_factory() as session:
        listing = Listing(
            external_id="7700112233",
            canonical_url="https://seattle.craigslist.org/tac/for/d/cargo-unit/7700112233.html",
            title="Clean Cargo Unit",
            asking_price=4200,
            region="seattle",
        )
        expired_listing = Listing(
            external_id="7700112299",
            canonical_url="https://seattle.craigslist.org/tac/for/d/old-unit/7700112299.html",
            title="Old Unit",
            asking_price=3000,
            region="seattle",
        )
        profile = SearchProfile(
            name="Ramp Target",
            required_keywords_json='["electric brakes", "ramp door"]',
            preferred_keywords_json="[]",
            excluded_keywords_json="[]",
            preferred_locations_json="[]",
        )
        session.add_all([listing, expired_listing, profile])
        session.commit()
        listing_id = listing.id
        expired_id = expired_listing.id
        profile_id = profile.id

        # Before page retrieval, profile misses keywords only in the ad body.
        assert evaluate_profile(listing, profile).status == "partial"

    def fake_fetcher(url: str) -> PageFetchOutcome:
        if "7700112299" in url:
            return PageFetchOutcome(status="expired", http_status=404, error="Expired")
        return PageFetchOutcome(
            status="fetched",
            page_text="Includes rear ramp door, electric brakes, and clean title in hand.",
            seller_type="dealer",
            http_status=200,
        )

    app = create_app(
        settings,
        start_poller=False,
        auto_create_tables=True,
        page_fetcher=fake_fetcher,
    )
    with TestClient(app) as client:
        detail = client.get(f"/listings/{listing_id}")
        assert detail.status_code == 200
        csrf = _extract_csrf(detail.text)

        # Fetch single page via button.
        resp = client.post(
            f"/listings/{listing_id}/fetch-page",
            data={"csrf_token": csrf},
            follow_redirects=False,
        )
        assert resp.status_code == 303

        # Profile now matches 100%, dashboard ?q= finds page_text, and seller badge shows Dealer.
        dash = client.get(f"/?tab=new&profile={profile_id}&q=electric+brakes")
        assert dash.status_code == 200
        assert "Clean Cargo Unit" in dash.text
        assert "Fits 100%" in dash.text
        assert "badge-dealer" in dash.text

        # Manual paste overrides and sets status to manual.
        paste = client.post(
            f"/listings/{listing_id}/description",
            data={
                "csrf_token": csrf,
                "page_text": "Custom verified seller notes: tandem axle, electric brakes, ramp door.",
            },
            follow_redirects=False,
        )
        assert paste.status_code == 303

        # Batch health fetch marks expired listing as expired without overwriting manual listing.
        batch = client.post(
            "/health/fetch-pages",
            data={"csrf_token": csrf},
            follow_redirects=False,
        )
        assert batch.status_code == 303

    with db_session_factory() as session:
        refreshed = session.get(Listing, listing_id)
        assert refreshed is not None
        assert refreshed.page_fetch_status == PageFetchStatus.MANUAL.value
        assert "tandem axle" in (refreshed.page_text or "")

        exp = session.get(Listing, expired_id)
        assert exp is not None
        assert exp.page_fetch_status == PageFetchStatus.EXPIRED.value
        assert exp.availability_status == ListingAvailabilityStatus.EXPIRED.value


def test_alembic_upgrade_0002_to_0003_and_downgrade(tmp_path: Path) -> None:
    db_file = tmp_path / "phase2_fetch_mig.db"
    alembic_cfg = Config("alembic.ini")
    alembic_cfg.set_main_option("sqlalchemy.url", build_sqlite_url(str(db_file)))

    command.upgrade(alembic_cfg, "0002_phase2_intelligence")
    engine = create_db_engine(str(db_file))
    cols_v2 = {c["name"] for c in inspect(engine).get_columns("listings")}
    assert "page_text" not in cols_v2

    command.upgrade(alembic_cfg, "head")
    cols_v4 = {c["name"] for c in inspect(engine).get_columns("listings")}
    assert {
        "page_text",
        "page_fetched_at_utc",
        "page_fetch_status",
        "page_fetch_error",
        "page_fetch_attempts",
        "seller_type",
    }.issubset(cols_v4)

    command.downgrade(alembic_cfg, "0003_page_retrieval")
    cols_v3 = {c["name"] for c in inspect(engine).get_columns("listings")}
    assert "seller_type" not in cols_v3
    assert "page_text" in cols_v3

    command.downgrade(alembic_cfg, "0002_phase2_intelligence")
    cols_down = {c["name"] for c in inspect(engine).get_columns("listings")}
    assert "page_text" not in cols_down
    engine.dispose()

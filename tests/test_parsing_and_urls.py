"""Tests for Craigslist URL normalization and plain-text/HTML/multipart notification parsing."""

from __future__ import annotations

from app.parsing.craigslist import CraigslistNotificationParser
from app.parsing.url_utils import (
    DEALER_CATEGORY_CODES,
    OWNER_CATEGORY_CODES,
    classify_craigslist_category,
    extract_craigslist_url_info,
    extract_seller_type_from_url,
)
from app.services.ingest import decode_rfc822
from tests.conftest import build_raw_email


def test_url_normalization_strips_tracking_and_extracts_id() -> None:
    info = extract_craigslist_url_info(
        "http://RENO.Craigslist.org/tro/d/sparks-6x12-enclosed-trailer/7812345678.html"
        "?utm_source=email&utm_medium=alert&fbclid=abc123#top"
    )
    assert info is not None
    assert info.external_id == "7812345678"
    assert info.region == "reno"
    assert info.canonical_url == (
        "https://reno.craigslist.org/tro/d/sparks-6x12-enclosed-trailer/7812345678.html"
    )
    assert info.seller_type == "owner"


def test_craigslist_seller_type_classification_and_url_extraction() -> None:
    assert OWNER_CATEGORY_CODES.isdisjoint(DEALER_CATEGORY_CODES)

    # Known tricky Craigslist category codes.
    assert classify_craigslist_category("tro") == "owner"
    assert classify_craigslist_category("trb") == "dealer"
    assert classify_craigslist_category("trd") is None  # skilled trades jobs, NOT trailer dealer
    assert classify_craigslist_category("tra") is None  # combined all-trailers search code
    assert classify_craigslist_category("grd") == "owner"  # farm & garden by owner
    assert classify_craigslist_category("grq") == "dealer"  # farm & garden by dealer
    assert classify_craigslist_category("emd") == "owner"  # cds/dvds/vhs by owner
    assert classify_craigslist_category("emq") == "dealer"  # cds/dvds/vhs by dealer
    assert classify_craigslist_category("boa") == "owner"  # boats by owner
    assert classify_craigslist_category("boo") is None  # boats combined parent
    assert classify_craigslist_category("rvs") == "owner"
    assert classify_craigslist_category("rvd") == "dealer"
    assert classify_craigslist_category("snw") == "owner"
    assert classify_craigslist_category("snd") == "dealer"
    assert classify_craigslist_category("sso") == "owner"
    assert classify_craigslist_category("ssq") == "dealer"

    # Classic URLs with and without subareas.
    assert (
        extract_seller_type_from_url("https://seattle.craigslist.org/tac/trb/d/cargo/7812345678.html")
        == "dealer"
    )
    assert (
        extract_seller_type_from_url("https://reno.craigslist.org/cto/d/truck/7812345678.html")
        == "owner"
    )
    # 2026 /view/d/ alert URLs have no category in path.
    assert (
        extract_seller_type_from_url("https://www.craigslist.org/view/d/reno-trailer/aliwQ8f38RGZOIpEffVizQ")
        is None
    )
    # Saved-search footer & nav URLs with ?cat=, ?purveyor=, or /search/<code>.
    assert (
        extract_seller_type_from_url("https://www.craigslist.org/search/area/reno?cat=tro&query=enclosed")
        == "owner"
    )
    assert (
        extract_seller_type_from_url("https://www.craigslist.org/search/area/reno?cat=trb&query=enclosed")
        == "dealer"
    )
    assert (
        extract_seller_type_from_url("https://www.craigslist.org/search/area/reno?cat=tra&query=enclosed")
        is None
    )
    assert (
        extract_seller_type_from_url("https://reno.craigslist.org/search/sss?purveyor=dealer")
        == "dealer"
    )
    assert (
        extract_seller_type_from_url("https://reno.craigslist.org/search/tra?purveyor=owner")
        == "owner"
    )
    assert extract_seller_type_from_url("https://reno.craigslist.org/search/ssq") == "dealer"
    assert extract_seller_type_from_url("https://reno.craigslist.org/search/sso") == "owner"
    assert extract_seller_type_from_url("https://evil.example.com/tro/d/x/7812345678.html") is None


def test_parse_2026_alert_inherits_seller_type_from_single_type_footer_only() -> None:
    owner_raw = build_raw_email(
        sender='"CL Search Alerts" <alerts@alerts.craigslist.org>',
        subject="(1 new result) enclosed",
        html_body=(
            '<p><a href="https://www.craigslist.org/view/d/reno-6x12/aliwQ8f38RGZOIpEffVizQ">'
            "6x12 Cargo Trailer</a> - $4,500 (Reno)</p>"
            '<p><a href="https://www.craigslist.org/search/area/reno?cat=tro&query=enclosed">view all</a></p>'
        ),
    )
    dec = decode_rfc822(owner_raw)
    res = CraigslistNotificationParser().parse(
        msg=dec.msg, plain_text=dec.plain_text, raw_html=dec.raw_html
    )
    assert len(res.listings) == 1
    assert res.listings[0].seller_type == "owner"

    mixed_raw = build_raw_email(
        sender='"CL Search Alerts" <alerts@alerts.craigslist.org>',
        subject="(1 new result) enclosed",
        html_body=(
            '<p><a href="https://www.craigslist.org/view/d/reno-6x12/bliwQ8f38RGZOIpEffVizQ">'
            "6x12 Cargo Trailer</a> - $4,500 (Reno)</p>"
            '<p><a href="https://www.craigslist.org/search/area/reno?cat=tra&query=enclosed">view all</a></p>'
        ),
    )
    dec2 = decode_rfc822(mixed_raw)
    res2 = CraigslistNotificationParser().parse(
        msg=dec2.msg, plain_text=dec2.plain_text, raw_html=dec2.raw_html
    )
    assert len(res2.listings) == 1
    assert res2.listings[0].seller_type is None


def test_url_normalization_rejects_non_listing_and_non_craigslist_urls() -> None:
    assert extract_craigslist_url_info("https://accounts.craigslist.org/login/verify") is None
    assert extract_craigslist_url_info("https://reno.craigslist.org/search/tro?query=enclosed") is None
    assert extract_craigslist_url_info("https://evilcraigslist.org/tro/d/x/7812345678.html") is None
    assert extract_craigslist_url_info("javascript:alert(1)") is None


def test_parse_plain_text_multi_listing_notification() -> None:
    raw = build_raw_email(
        sender="alerts@craigslist.org",
        subject='New results for "enclosed trailer"',
        plain_body=(
            "New postings matching your saved search:\n\n"
            "2022 Carry-On 6x12 V-Nose Enclosed Cargo Trailer - $3,900 (Sparks)\n"
            "https://reno.craigslist.org/tro/d/sparks-2022-carry-on-6x12/7800000001.html?utm_source=alert\n\n"
            "7x12 Cargo Mate Ramp Door\n"
            "https://sacramento.craigslist.org/tro/d/auburn-7x12-cargo-mate/7800000002.html\n"
        ),
    )
    decoded = decode_rfc822(raw)
    result = CraigslistNotificationParser().parse(
        msg=decoded.msg, plain_text=decoded.plain_text, raw_html=decoded.raw_html
    )

    assert result.search_name == "enclosed trailer"
    assert len(result.listings) == 2

    first = result.listings[0]
    assert first.external_id == "7800000001"
    assert first.asking_price == 3900
    assert first.location == "Sparks"
    assert first.region == "reno"
    assert "Carry-On 6x12" in first.title

    # Missing price and location must remain None, never fabricated.
    second = result.listings[1]
    assert second.external_id == "7800000002"
    assert second.asking_price is None
    assert second.location is None
    assert second.region == "sacramento"


def test_parse_html_multipart_with_entities_and_duplicate_anchors() -> None:
    html_body = """
    <html><body>
      <ul>
        <li>
          <a href="https://reno.craigslist.org/tro/d/reno-haulmark-7x12/7811112222.html?ref=thumb">Image</a>
          <a href="https://reno.craigslist.org/tro/d/reno-haulmark-7x12/7811112222.html?utm_campaign=ss">
            Haulmark 7x12 &amp; Ramp Door
          </a>
          <span>$4,250</span> (Carson City)
        </li>
      </ul>
    </body></html>
    """
    plain_body = (
        "Haulmark 7x12 & Ramp Door - $4,250 (Carson City)\n"
        "https://reno.craigslist.org/tro/d/reno-haulmark-7x12/7811112222.html\n"
    )
    raw = build_raw_email(
        sender="alerts@craigslist.org",
        subject="=?utf-8?Q?Saved_search:_6x12_&_7x12_trailers?=",
        plain_body=plain_body,
        html_body=html_body,
    )
    decoded = decode_rfc822(raw)
    result = CraigslistNotificationParser().parse(
        msg=decoded.msg, plain_text=decoded.plain_text, raw_html=decoded.raw_html
    )

    assert result.search_name == "6x12 & 7x12 trailers"
    assert len(result.listings) == 1
    item = result.listings[0]
    assert item.external_id == "7811112222"
    assert item.asking_price == 4250
    assert item.location == "Carson City"
    assert "Haulmark 7x12 & Ramp Door" in item.title


def test_parse_malformed_notification_returns_empty_with_warning() -> None:
    raw = build_raw_email(
        sender="alerts@craigslist.org",
        subject="New results for enclosed trailer",
        html_body="<html><body><p>Something changed and no links were rendered.</p></body></html>",
    )
    decoded = decode_rfc822(raw)
    result = CraigslistNotificationParser().parse(
        msg=decoded.msg, plain_text=decoded.plain_text, raw_html=decoded.raw_html
    )
    assert result.listings == []
    assert result.warnings


def test_parse_real_2026_craigslist_view_url_format_and_area_footer() -> None:
    from app.email_ingest.classifier import classify_email
    from app.models import EmailClassification

    html_body = """
    <hr>
    <p> <a href="https://www.craigslist.org/view/d/reno-2027-interstate-6x12/aliwQ8f38RGZOIpEffVizQ">2027 Interstate 6X12 Victory Cargo Trailer</a>  - $6,099 <small>(Sparks)</small>
      <br>
      <a href="https://www.craigslist.org/view/d/reno-2027-interstate-6x12/aliwQ8f38RGZOIpEffVizQ"><img src="https://images.craigslist.org/00w0w_test_300x300.jpg" title="2027 Interstate 6X12 Victory Cargo Trailer"></a>
    </p>
    <hr>
    <p>
      <a href="https://www.craigslist.org/search/area/reno?cat=tra&max_price=7500&query=enclosed">view all</a>
      <a href="https://accounts.craigslist.org/savesearch/edit?subID=37755702">edit</a>
      <a href="https://accounts.craigslist.org/savesearch/unsubscribe?subID=37755702&userID=1&t=abc">unsubscribe</a>
    </p>
    """
    raw = build_raw_email(
        sender='"CL Search Alerts" <alerts@alerts.craigslist.org>',
        subject="(1 new result) enclosed",
        html_body=html_body,
        extra_headers={
            "List-Unsubscribe": "<https://accounts.craigslist.org/savesearch/unsubscribe?subID=37755702&userID=1&t=abc>"
        },
    )
    decoded = decode_rfc822(raw)
    assert (
        classify_email(msg=decoded.msg, plain_text=decoded.plain_text, raw_html=decoded.raw_html)
        == EmailClassification.SEARCH_NOTIFICATION
    )

    result = CraigslistNotificationParser().parse(
        msg=decoded.msg, plain_text=decoded.plain_text, raw_html=decoded.raw_html
    )
    assert result.search_name == "enclosed"
    assert result.expected_count == 1
    assert result.region == "reno"
    assert len(result.listings) == 1
    item = result.listings[0]
    assert item.external_id == "aliwQ8f38RGZOIpEffVizQ"
    assert item.asking_price == 6099
    assert item.location == "Sparks"
    assert item.region == "reno"


def test_parse_2026_zero_results_alert_and_signup_admin_email_and_inline_forward() -> None:
    from app.email_ingest.classifier import classify_email
    from app.email_ingest.forwarder import build_forwarded_email
    from app.models import EmailClassification

    zero_raw = build_raw_email(
        sender='"CL Search Alerts" <alerts@alerts.craigslist.org>',
        subject="(0 new results) enclosed",
        html_body=(
            '<hr><p><a href="https://www.craigslist.org/search/area/goldcountry?cat=tra&query=enclosed">view all</a>'
            '<a href="https://accounts.craigslist.org/savesearch/unsubscribe?subID=1">unsubscribe</a></p>'
        ),
        extra_headers={
            "List-Unsubscribe": "<https://accounts.craigslist.org/savesearch/unsubscribe?subID=1>"
        },
    )
    z_dec = decode_rfc822(zero_raw)
    assert (
        classify_email(msg=z_dec.msg, plain_text=z_dec.plain_text, raw_html=z_dec.raw_html)
        == EmailClassification.SEARCH_NOTIFICATION
    )
    z_res = CraigslistNotificationParser().parse(
        msg=z_dec.msg, plain_text=z_dec.plain_text, raw_html=z_dec.raw_html
    )
    assert z_res.expected_count == 0
    assert z_res.listings == []
    assert z_res.region == "goldcountry"
    assert z_res.warnings == []

    signup_raw = build_raw_email(
        sender='"craigslist - automated message, do not reply" <robot@craigslist.org>',
        subject="craigslist account sign-up",
        plain_body="to complete your craigslist account\nhttps://www.craigslist.org/account/password?key=abc",
    )
    s_dec = decode_rfc822(signup_raw)
    assert (
        classify_email(msg=s_dec.msg, plain_text=s_dec.plain_text, raw_html=s_dec.raw_html)
        == EmailClassification.CL_ADMIN
    )

    fwd = build_forwarded_email(
        raw_rfc822=signup_raw,
        from_address="monitor@example.com",
        destination="owner@example.com",
        original_from=s_dec.from_address,
        original_subject=s_dec.subject,
    )
    # Default inline forwarding must not attach a .eml file (avoids Exim/HostGator 550 errors).
    assert not fwd.is_multipart()
    assert "complete your craigslist account" in fwd.get_content()
    assert fwd["X-Needlebox-Forwarded"] == "true"

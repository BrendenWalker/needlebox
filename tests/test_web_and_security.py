"""Tests for FastAPI UI workflow, HTML/XSS sanitization, CSP headers, CSRF, and Basic Auth."""

from __future__ import annotations

import base64

from fastapi.testclient import TestClient

from app.main import create_app
from app.services.ingest import ingest_raw_email_bytes
from app.services.sanitize import sanitize_attachment_name
from app.web.csrf import CSRF_COOKIE_NAME
from tests.conftest import build_raw_email, make_test_settings


def test_regression_8_xss_and_remote_images_sanitized_with_strict_csp(tmp_db_path: str) -> None:
    """Regression #8: malicious HTML script, event handler, and remote tracking pixel are stripped."""
    settings = make_test_settings(tmp_db_path, forwarding_enabled=False)
    app = create_app(settings, start_poller=False, auto_create_tables=True)

    malicious_html = (
        '<div>Hello seller '
        '<script>alert("xss")</script>'
        '<img src="https://tracker.evil.example/pixel.gif" onerror="alert(2)">'
        '<a href="javascript:alert(3)" onclick="steal()">Bad Link</a>'
        '<a href="https://reno.craigslist.org/tro/d/x/7899999999.html">Good Link</a>'
        "</div>"
    )
    raw = build_raw_email(
        sender="seller@sale.craigslist.org",
        subject="Trailer photos",
        html_body=malicious_html,
        attachments=[("../../etc/passwd", b"not-a-real-file", "text/plain")],
    )
    with app.state.session_factory() as session:
        email_row, _, _ = ingest_raw_email_bytes(
            session,
            raw_rfc822=raw,
            mailbox="INBOX",
            uidvalidity=1,
            imap_uid=1,
            settings=settings,
        )
        email_id = email_row.id

    with TestClient(app) as client:
        resp = client.get(f"/inbox/{email_id}")
        assert resp.status_code == 200
        body = resp.text

        assert "<script>" not in body
        assert 'alert("xss")' not in body
        assert "tracker.evil.example" not in body
        assert "<img" not in body
        assert "javascript:alert" not in body
        assert "onerror=" not in body
        assert "onclick=" not in body
        assert "Good Link" in body
        assert "../../etc/passwd" not in body
        assert "passwd" in body

        csp = resp.headers.get("Content-Security-Policy", "")
        assert "img-src 'none'" in csp
        assert "script-src 'self'" in csp


def test_csrf_enforced_and_dashboard_review_notes_workflow(tmp_db_path: str) -> None:
    """State-changing POSTs require valid CSRF token; Flag/Reject/Restore and Notes work end-to-end."""
    settings = make_test_settings(tmp_db_path, forwarding_enabled=False)
    app = create_app(settings, start_poller=False, auto_create_tables=True)

    raw = build_raw_email(
        sender="alerts@craigslist.org",
        subject='New results for "6x12"',
        plain_body=(
            "6x12 Cargo Trailer\n"
            "https://reno.craigslist.org/tro/d/reno-6x12/7877771234.html\n"
        ),
    )
    with app.state.session_factory() as session:
        ingest_raw_email_bytes(
            session,
            raw_rfc822=raw,
            mailbox="INBOX",
            uidvalidity=1,
            imap_uid=1,
            settings=settings,
        )

    with TestClient(app) as client:
        # GET dashboard issues signed CSRF cookie and shows unknown badges for missing fields.
        dash = client.get("/")
        assert dash.status_code == 200
        assert "6x12 Cargo Trailer" in dash.text
        assert "Price unknown" in dash.text
        csrf_token = client.cookies.get(CSRF_COOKIE_NAME)
        assert csrf_token

        # POST without CSRF token must be rejected with 403.
        bad_post = client.post(
            "/listings/1/status",
            data={"new_status": "rejected", "current_tab": "new", "source": "dashboard"},
        )
        assert bad_post.status_code == 403

        # Valid HTMX POST removes row from 'new' dashboard tab and moves listing to 'flagged'.
        flag_resp = client.post(
            "/listings/1/status",
            headers={"X-CSRF-Token": csrf_token, "HX-Request": "true"},
            data={"new_status": "flagged", "current_tab": "new", "source": "dashboard"},
        )
        assert flag_resp.status_code == 200
        assert flag_resp.text == ""

        assert "6x12 Cargo Trailer" not in client.get("/?tab=new").text
        assert "6x12 Cargo Trailer" in client.get("/?tab=flagged").text

        # Add a note on the detail page.
        note_resp = client.post(
            "/listings/1/notes",
            headers={"X-CSRF-Token": csrf_token},
            data={"body": "Ask seller for interior width and axle tag photo."},
            follow_redirects=True,
        )
        assert note_resp.status_code == 200
        assert "Ask seller for interior width" in note_resp.text

        # Restore back to 'new'.
        restore_resp = client.post(
            "/listings/1/status",
            data={
                "csrf_token": csrf_token,
                "new_status": "new",
                "current_tab": "flagged",
                "source": "dashboard",
            },
            follow_redirects=True,
        )
        assert restore_resp.status_code == 200
        assert "6x12 Cargo Trailer" in client.get("/?tab=new").text

        # Health JSON & HTML endpoints work.
        api_health = client.get("/api/health")
        assert api_health.status_code == 200
        payload = api_health.json()
        assert payload["status"] == "ok"
        assert payload["db_ok"] is True
        assert payload["delete_source_messages"] is False

        html_health = client.get("/health")
        assert html_health.status_code == 200
        assert "Leave on server" in html_health.text


def test_optional_basic_auth_protects_ui_but_keeps_api_health_open(tmp_db_path: str) -> None:
    settings = make_test_settings(tmp_db_path, require_auth=True)
    app = create_app(settings, start_poller=False, auto_create_tables=True)

    with TestClient(app) as client:
        assert client.get("/api/health").status_code == 200
        assert client.get("/").status_code == 401

        creds = base64.b64encode(b"admin:hunter2").decode("ascii")
        assert client.get("/", headers={"Authorization": f"Basic {creds}"}).status_code == 200


def test_sanitize_attachment_name_blocks_traversal() -> None:
    assert sanitize_attachment_name("../../evil/..\\..\\secret.exe") == "secret.exe"
    assert sanitize_attachment_name("a..b.txt") == "a_b.txt"
    assert sanitize_attachment_name("") == "unnamed-attachment"

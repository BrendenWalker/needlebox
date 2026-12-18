# Needlebox Project Status

Last updated: 2026-12-18

## Completed Functionality (Phase 1 MVP)

- Repository scaffolding with `pyproject.toml`, `uv.lock`, `.env.example`, and `.gitignore` (single `.env` configuration loaded once at startup and cached in memory).
- SQLite persistence with WAL mode, `foreign_keys=ON`, `busy_timeout=5000`, `synchronous=FULL`, SQLAlchemy 2.1 ORM models, and Alembic initial migration (`0001_initial_phase1`).
- Decoupled `MailboxClient` and `MailForwarder` Protocols with stdlib TLS implementations (`ImapMailboxClient`, `SmtpForwarder`).
- Safe default testing/analysis mode (`delete_source_messages: false`, read-only IMAP `SELECT`, `BODY.PEEK[]`) plus production two-phase durable-commit-then-delete mode (`delete_source_messages: true`).
- Fail-safe email classification separating Craigslist saved-search alerts from Craigslist admin/verification notices, seller correspondence, and unrecognized mail.
- Decoupled `CraigslistNotificationParser` supporting plain-text, HTML, multipart, multi-listing notifications, RFC2047 headers, HTML entities, and tracking-parameter URL normalization.
- Idempotent listing deduplication by Craigslist posting ID (with canonical URL fallback) preserving user `review_status` across re-notifications and offline reprocessing.
- Non-search email forwarding with `message/rfc822` original attachment, loop prevention (`X-Needlebox-Forwarded`), attempt logging, and manual retry.
- FastAPI + Jinja2 + vendored HTMX 2.0.11 web UI: main dashboard (filter/sort/single-click Flag, Reject, Archive, Restore), listing detail + notes + observations + review history, non-search & failed email inbox with sanitized HTML (`nh3`), and operational health page + `/api/health`.
- Security controls: `nh3` HTML sanitization with remote image stripping, strict CSP header, signed double-submit CSRF protection, optional HTTP Basic Auth, localhost-only default Docker port binding.
- Inspection CLI (`python -m app.cli poll-once`, `dump-fixtures`, `reprocess`).
- Non-root Docker image (`python:3.13-slim-trixie`), `compose.yaml`, and SHA-pinned GitHub Actions CI + GHCR tag-release workflows.
- Validated against real 2026 Craigslist saved-search alerts (`alerts@alerts.craigslist.org`, `/view/d/<slug>/<token>`, `/search/area/<region>`, `(0 new results)` handling, and `robot@craigslist.org` account sign-up routing) plus inline SMTP forwarding for strict Exim/HostGator gateways.
- Verified local Docker Compose build, non-root runtime, Alembic startup migration, localhost-only port binding, and `/api/health`.
- Automated `pytest` regression suite covering Phase 1 requirements (25/25 passing).

## Outstanding Work

- Phase 2 (Listing Intelligence): configurable search profiles, deterministic trailer attribute extraction, suitability scoring, information completeness, price history, verification checklist, user attribute correction, possible duplicate detection, manual detail import, and estimated acquisition cost.
- Phase 3 (Operational Improvements): search-source activity reporting, bulk actions, email retention pruning controls.

## Known Defects

- None currently known; all Phase 1 automated tests pass.

## Architectural Decisions

- Single-container FastAPI app with an in-process `asyncio` background poller guarded by an `asyncio.Lock` (blocking IMAP/SMTP calls run via `asyncio.to_thread`) rather than adding APScheduler, Redis, or a second container for MVP.
- Vendored `htmx.min.js` v2.0.11 served locally under strict CSP (`script-src 'self'; img-src 'none'`).
- Raw RFC822 messages are retained in SQLite (`email_messages.raw_rfc822`) so failed parses, forwarding errors, and parser upgrades can always be reprocessed offline even after production IMAP deletion.
- GitHub Releases are created with the runner's built-in `gh` CLI rather than a third-party release action; all external GitHub Actions are pinned by immutable commit SHA.

## External Dependencies

- Python 3.12+ (Docker uses `python:3.13-slim-trixie`)
- `fastapi`, `uvicorn`, `jinja2`, `python-multipart`, `sqlalchemy`, `alembic`, `pydantic`, `python-dotenv`, `nh3`, `beautifulsoup4`
- Vendored `htmx.min.js` (2.0.11)
- Dev/Test: `pytest`, `httpx`

## Unresolved Requirements

- Production switch to `DELETE_SOURCE_MESSAGES=true` once the user is ready for server-side inbox cleanup.
- Phase 2 trailer fit verification (6x12 interior dimensions and final ATV specs).

## Next Implementation Steps

1. Push `main` and tag `v0.1.0` to verify GitHub Actions CI, GHCR container publishing, and GitHub Release creation.
2. Enable `DELETE_SOURCE_MESSAGES=true` when ready for unattended production operation.
3. Begin Phase 2 (Listing Intelligence: trailer attribute extraction, scoring, completeness, checklist, and price history).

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
- Automated `pytest` regression suite covering Phase 1 & Phase 2A requirements (42/42 local + live PostgreSQL 17 CI integration test).

## Completed Functionality (Phase 2A – `v0.2.0`)

- **Chronological Price History & Price-Drop Badges**: root-cause chronological reconciliation of `original_asking_price` and `asking_price` from `listing_observations` on ingest/reprocess, native SQLite `Price drops only` filter & `Biggest price drop` sort, compact `-$X` / `+$X` dashboard badges (ignoring `$0`/`$1` placeholders), and full **Price History** timeline on listing detail pages.
- **Generic, UI-Editable Search Profiles (`/profiles`)**: zero hardcoded trailer bias; CSRF-protected create, edit, pause/activate, and delete workflows with plain-token keyword matching (required, preferred, excluded), optional source/region filters, preferred locations, and validated min/ideal/max price bounds; dashboard profile selector, `Best profile match` sort, `Hide excluded` toggle, and transparent matched/missing reason display.
- **Advisory Possible-Duplicate / Repost Detection**: canonical `listing_duplicate_links` table (`listing_a_id < listing_b_id`), stdlib `difflib` + Unicode NFKC similarity detector with short-title noise guard, incremental detection on ingest/reprocess, manual full scan (`POST /health/scan-duplicates` and `python -m app.cli scan-duplicates`), single-query bulk badge loading on the dashboard surfacing peer review status, and HTMX Confirm/Dismiss/Reset triage on listing detail pages (never auto-merges or overwrites user decisions).
- **Opt-In Page Retrieval (`AUTOMATIC_PAGE_RETRIEVAL`)**: SSRF-hardened stdlib HTTPS fetcher (`app/services/page_fetcher.py`) with per-hop `*.craigslist.org` + global-IP redirect validation, 1 MiB response cap, `#postingbody` + `.attrgroup` plain-text extraction, 403/429 batch circuit breaker, manual **Fetch Page Now** & **Paste / Edit Description** fallback on listing detail, `python -m app.cli fetch-pages`, and automatic inclusion of `page_text` in profile evaluation and dashboard search.
- **Remote PostgreSQL & Docker Swarm Readiness**: optional `DATABASE_URL` / `DATABASE_URL_FILE` (`SecretStr`, auto-normalizing `postgres://` and `postgresql://` to `postgresql+psycopg://` using `psycopg[binary]` 3.3), connection pooling with `pool_pre_ping`, `AUTOCOMMIT` PostgreSQL advisory locks coordinating migrations & polling across Swarm rolling updates/replicas, SQLite-only `render_as_batch`, naive-UTC `UTCDateTime` cross-dialect parity, Portainer/Swarm stack example (`portainer-stack.example.yaml`), and a PostgreSQL 17 integration job in CI.
- Alembic migrations `0002_phase2_intelligence` and `0003_page_retrieval` upgrading cleanly from `0001_initial_phase1`.

## Outstanding Work

- Optional future Phase 2B items (if desired later): manual ad-text paste & attribute extraction, verification checklists, and estimated acquisition cost calculator.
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

1. Commit Phase 2A (`v0.2.0`), push `main`, and tag `v0.2.0` to publish the updated GHCR image and GitHub Release.
2. Enable `DELETE_SOURCE_MESSAGES=true` when ready for unattended production operation.
3. Deploy to Portainer / NAS from `ghcr.io/brendenwalker/needlebox:latest` or plan Phase 3 operational improvements.

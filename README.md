# Needlebox

Self-hosted, Docker-containerized web application that monitors a dedicated email account for Craigslist saved-search notifications, persists and deduplicates listings in SQLite, forwards non-search correspondence, and provides a fast HTMX review interface.

Needlebox **never** scrapes Craigslist directly, requires no Craigslist credentials, and uses no external AI services or paid APIs.

## Quick Start (Testing / Analysis Mode First)

By default, `DELETE_SOURCE_MESSAGES` is `false`. In this mode, Needlebox opens your IMAP mailbox **read-only** and uses `BODY.PEEK[]`, leaving every message and flag untouched on the server.

1. Copy `.env.example` to `.env` and fill in your settings (`IMAP_HOST`, `IMAP_USERNAME`, `IMAP_PASSWORD`, `SMTP_HOST`, `FORWARDING_DESTINATION`, and a random `CSRF_SECRET`). Keep `DELETE_SOURCE_MESSAGES=false` while testing against your live inbox:

```bash
cp .env.example .env
openssl rand -hex 32
```

2. Test a single safe poll locally and inspect your real Craigslist notifications (`.env` is loaded automatically once at startup and cached in memory):

```bash
uv sync
uv run alembic upgrade head
uv run python -m app.cli poll-once
uv run python -m app.cli dump-fixtures --out tests/fixtures/captured
```

3. Start with Docker Compose:

```bash
docker compose up -d --build
```

Open `http://127.0.0.1:8080` in your browser.

For production deployments from GHCR via Portainer, see `portainer-stack.example.yaml`.

## Switching to Production Mode (Delete After Persist)

Once you have verified that Needlebox parses your real Craigslist notifications and forwards non-search mail cleanly, you can enable server cleanup in `.env`:

```bash
PRESERVE_ORIGINAL_MESSAGES=true
DELETE_SOURCE_MESSAGES=true
```

**Durability guarantee**: Even in production mode, Needlebox enforces a strict two-phase commit:

1. Download the full RFC822 message via `BODY.PEEK[]` (after checking `RFC822.SIZE` against `max_message_bytes`).
2. Persist `raw_rfc822` to SQLite with `PRAGMA synchronous=FULL` and commit.
3. **Only after** the SQLite commit succeeds does Needlebox issue `IMAP STORE +FLAGS (\Deleted)` and `EXPUNGE`.

If parsing or SMTP forwarding later fails, the complete raw email remains safely stored in SQLite for inspection, retry, and manual reprocessing.

## Security & Network Exposure

- Bound to `127.0.0.1:8080` by default in `compose.yaml`.
- Email HTML is sanitized with `nh3` (Ammonia), stripping scripts, active content, and remote `<img>` tracking pixels.
- Every response includes a strict `Content-Security-Policy` (`img-src 'none'; script-src 'self'; style-src 'self'`).
- Every state-changing `POST` route verifies a signed double-submit CSRF token.
- If you expose Needlebox beyond localhost, set `WEB_REQUIRE_AUTH=true`, `WEB_AUTH_USERNAME`, and `WEB_AUTH_PASSWORD` in `.env`, and terminate TLS in a reverse proxy (Caddy, Traefik, or Nginx).

## Backup and Restore

### Local SQLite (default)

SQLite runs in WAL mode inside the `needlebox_data` Docker volume (`/data/classifieds.db`). Because the database may retain forwarded correspondence, store backups securely.

Backup:

```bash
docker compose exec needlebox python -c "import sqlite3; src=sqlite3.connect('/data/classifieds.db'); dst=sqlite3.connect('/data/backup.db'); src.backup(dst); dst.close(); src.close()"
docker compose cp needlebox:/data/backup.db ./classifieds-backup.db
```

Restore:

```bash
docker compose stop needlebox
docker compose cp ./classifieds-backup.db needlebox:/data/classifieds.db
docker compose start needlebox
```

### Remote PostgreSQL (Docker Swarm / Cluster Mode)

Set `DATABASE_URL` (or Docker Swarm secret `DATABASE_URL_FILE`) to store all state on a remote PostgreSQL server and run Needlebox statelessly:

```bash
DATABASE_URL=postgresql://needlebox:secret@postgres.internal:5432/needlebox?sslmode=require
```

PostgreSQL advisory locks automatically coordinate startup Alembic migrations and background polling/fetching across rolling updates or multiple replicas. Back up with `pg_dump --format=custom "$DATABASE_URL" > needlebox.dump`.

## Releases & Container Registry (GHCR)

- **Pull Requests** (any branch) and untagged pushes to `main` run `.github/workflows/ci.yml` (automated `pytest` suite only).
- **Releases** are triggered by pushing a semantic version tag (`v*.*.*`) pointing to a commit on `main`:

```bash
git checkout main
git pull
git tag -a v0.1.0 -m "v0.1.0"
git push origin v0.1.0
```

`.github/workflows/release.yml` verifies the tag is reachable from `main`, runs the full test suite, builds and pushes `ghcr.io/<owner>/needlebox` (`0.1.0`, `0.1`, and `latest` for non-prerelease tags), and publishes a GitHub Release with generated notes and the container digest.

Note: New GHCR packages default to private on GitHub; change package visibility in GitHub Package Settings if you want anonymous pulls.

## Known Limitations

- **SMTP delivery semantics**: If an SMTP connection drops after the remote server accepts a forwarded message but before returning its final acknowledgment, Needlebox marks the attempt failed and allows manual retry; strictly-once SMTP delivery cannot be guaranteed across all network faults.
- **Listing availability**: The absence of new notification emails does not prove a listing is sold or expired; listings remain marked `availability: unknown` unless updated manually.
- **Parser tuning**: `CraigslistNotificationParser` (`app/parsing/craigslist.py`) is intentionally decoupled behind `NotificationParser` so selectors can be tuned against your captured real-inbox `.eml` samples without modifying ingestion, database, or UI code.

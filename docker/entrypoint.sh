#!/usr/bin/env sh
set -eu

# Run pending Alembic migrations before starting the web/poller server.
alembic upgrade head

exec uvicorn app.main:get_app --factory --host "${WEB_HOST:-0.0.0.0}" --port "${WEB_PORT:-8080}"

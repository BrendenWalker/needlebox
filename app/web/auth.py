"""Optional HTTP Basic Auth middleware for non-localhost deployments behind TLS."""

from __future__ import annotations

import base64
import secrets
from collections.abc import Awaitable, Callable

from fastapi import Request, Response, status
from starlette.middleware.base import BaseHTTPMiddleware


class OptionalBasicAuthMiddleware(BaseHTTPMiddleware):
    """Enforce HTTP Basic Auth when web.require_auth is enabled (leaves /api/health open for Docker)."""

    def __init__(self, app: object, *, username: str, password: str) -> None:
        super().__init__(app)  # type: ignore[arg-type]
        self._username = username
        self._password = password

    async def dispatch(
        self,
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        if request.url.path == "/api/health":
            return await call_next(request)

        auth_header = request.headers.get("Authorization", "")
        if auth_header.startswith("Basic "):
            encoded = auth_header[6:].strip()
            try:
                decoded = base64.b64decode(encoded).decode("utf-8")
                provided_user, _, provided_pass = decoded.partition(":")
                if secrets.compare_digest(provided_user, self._username) and secrets.compare_digest(
                    provided_pass, self._password
                ):
                    return await call_next(request)
            except Exception:
                pass

        return Response(
            content="Authentication required",
            status_code=status.HTTP_401_UNAUTHORIZED,
            headers={"WWW-Authenticate": 'Basic realm="Needlebox"'},
        )

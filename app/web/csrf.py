"""Signed double-submit CSRF protection using Python standard library hmac/secrets."""

from __future__ import annotations

import hashlib
import hmac
import secrets
from collections.abc import Awaitable, Callable

from fastapi import HTTPException, Request, Response, status
from starlette.middleware.base import BaseHTTPMiddleware

CSRF_COOKIE_NAME = "needlebox_csrf"
CSRF_HEADER_NAME = "X-CSRF-Token"
CSRF_FORM_FIELD = "csrf_token"


def _sign_nonce(nonce: str, secret: str) -> str:
    sig = hmac.new(secret.encode("utf-8"), nonce.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{nonce}.{sig}"


def generate_csrf_token(secret: str) -> str:
    return _sign_nonce(secrets.token_hex(24), secret)


def is_valid_csrf_token(token: str | None, secret: str) -> bool:
    if not token or "." not in token:
        return False
    nonce, provided_sig = token.split(".", 1)
    if len(nonce) < 16 or not provided_sig:
        return False
    expected = _sign_nonce(nonce, secret)
    return hmac.compare_digest(token, expected)


class CsrfCookieMiddleware(BaseHTTPMiddleware):
    """Ensure every request has a signed HttpOnly CSRF cookie and expose token on request.state."""

    def __init__(self, app: object, *, secret: str) -> None:
        super().__init__(app)  # type: ignore[arg-type]
        self._secret = secret

    async def dispatch(
        self,
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        cookie_token = request.cookies.get(CSRF_COOKIE_NAME)
        issued_new = False
        if is_valid_csrf_token(cookie_token, self._secret):
            assert cookie_token is not None
            token = cookie_token
        else:
            token = generate_csrf_token(self._secret)
            issued_new = True

        request.state.csrf_token = token
        response = await call_next(request)
        if issued_new:
            response.set_cookie(
                key=CSRF_COOKIE_NAME,
                value=token,
                httponly=True,
                samesite="lax",
                secure=request.url.scheme == "https",
                path="/",
            )
        return response


async def verify_csrf(request: Request) -> None:
    """FastAPI dependency enforcing signed double-submit CSRF verification on state-changing POSTs."""
    secret: str = request.app.state.settings.secrets.csrf_secret.get_secret_value()
    cookie_token = request.cookies.get(CSRF_COOKIE_NAME)
    if not is_valid_csrf_token(cookie_token, secret):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Missing or invalid CSRF cookie",
        )
    assert cookie_token is not None

    submitted = request.headers.get(CSRF_HEADER_NAME)
    if not submitted:
        content_type = (request.headers.get("content-type") or "").lower()
        if "application/x-www-form-urlencoded" in content_type or "multipart/form-data" in content_type:
            form = await request.form()
            raw_field = form.get(CSRF_FORM_FIELD)
            submitted = str(raw_field) if raw_field is not None else None

    if not submitted or not hmac.compare_digest(cookie_token, submitted):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="CSRF token verification failed",
        )

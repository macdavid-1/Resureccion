"""Shared FastAPI helpers: auth guard used by every route module."""
from __future__ import annotations

from fastapi import Request

from app.security import AuthError, AuthIdentity, AuthService

AUTH_COOKIE_NAME = "resurreccion_session"


def get_auth(request: Request) -> AuthService:
    return request.app.state.auth


def _token(request: Request) -> str | None:
    return request.headers.get("X-Auth-Token") or request.cookies.get(AUTH_COOKIE_NAME)


def current_identity(request: Request) -> AuthIdentity | None:
    """The authenticated user for this request, or None. Never raises."""
    auth = get_auth(request)
    token = _token(request)
    return auth.identity_for_token(token) if token else None


def require_user_sync(request: Request) -> AuthIdentity:
    """Raise AuthError unless the request carries a valid token (either user).

    Accepts the token via the `X-Auth-Token` header (API clients) or the
    HttpOnly auth cookie (browser dashboard).
    """
    identity = current_identity(request)
    if identity is None:
        raise AuthError("Authentication required", status=401)
    return identity


def require_owner_sync(request: Request) -> AuthIdentity:
    """Owner-only guard (User 1 must never reach owner surfaces)."""
    identity = require_user_sync(request)
    if not identity.is_owner:
        raise AuthError("Owner access required", status=403)
    return identity

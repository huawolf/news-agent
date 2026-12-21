from __future__ import annotations

from typing import Optional

from fastapi import HTTPException, Request

from src.auth import AuthError, Identity, authenticate, require_admin
from src.db.repositories import ensure_user_watchlist_initialized
from src.db.session import session_scope


async def current_identity(request: Request) -> Identity:
    try:
        with session_scope() as session:
            identity = await authenticate(
                session,
                request.app.state.config,
                dict(request.headers),
                project_profile=False,
            )
            ensure_user_watchlist_initialized(session, identity.user_id)
            return identity
    except AuthError as exc:
        raise HTTPException(status_code=exc.status, detail=exc.message) from exc


async def admin_identity(request: Request) -> Identity:
    identity = await current_identity(request)
    try:
        require_admin(identity)
    except AuthError as exc:
        raise HTTPException(status_code=exc.status, detail=exc.message) from exc
    return identity


async def optional_identity(request: Request) -> Optional[Identity]:
    """The verified caller, or ``None`` for an anonymous request.

    Public endpoints stay reachable without a token; a token only narrows the
    answer to the caller's own data. An unverified token is treated as
    anonymous rather than as an error, so a stale cookie never breaks the
    public portal.
    """
    from src.auth import AuthError, extract_bearer

    # Public feed requests often carry a browser login token as well. The token
    # can narrow the personalized watchlist, but it must not make public feeds
    # depend on the availability of the identity provider.
    if (
        request.url.path.endswith("/api/server/signals")
        and request.query_params.get("group", "all") != "watchlist"
    ):
        return None
    if not extract_bearer(dict(request.headers)):
        return None
    try:
        with session_scope() as session:
            identity = await authenticate(
                session,
                request.app.state.config,
                dict(request.headers),
                project_profile=False,
            )
            ensure_user_watchlist_initialized(session, identity.user_id)
            return identity
    except AuthError:
        return None

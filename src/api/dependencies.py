from __future__ import annotations

from typing import Optional

from fastapi import HTTPException, Request

from src.auth import AuthError, Identity, authenticate, require_admin
from src.db.session import session_scope


async def current_identity(request: Request) -> Identity:
    try:
        with session_scope() as session:
            identity = await authenticate(
                session,
                request.app.state.config,
                dict(request.headers),
            )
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

    if not extract_bearer(dict(request.headers)):
        return None
    try:
        with session_scope() as session:
            return await authenticate(session, request.app.state.config, dict(request.headers))
    except AuthError:
        return None

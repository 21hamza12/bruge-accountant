"""Dependencies of the platform owner's pages (phase I).

* ``get_owner``: the signed-in owner from ``__Host-owner_session`` (never the agencies' cookie),
  with the owner bound; None otherwise.
* ``require_owner``: **404, not 403**, for anybody who is not a signed-in owner (anonymous, agent,
  accountant, manager): the same page as a path that does not exist. Every owner route but the
  sign-in page depends on it, and it runs before CSRF and before the form is validated, so a POST
  does not answer differently either.
* ``current_owner``: a signed-in owner with no pending forced password change (otherwise sent to
  ``/owner/password``).
* ``owner_csrf``: the synchronizer token of the owner's session plus the Origin check, on unsafe
  methods (the same functions as ``app.web.csrf``). A failure is the 403 page and an audit event
  with no agency.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Annotated

from fastapi import Depends, HTTPException, Request
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool
from starlette.responses import RedirectResponse

from app import audit
from app.auth.sessions import SessionPolicy
from app.clock import Clock
from app.models import OwnerSession, PlatformOwner
from app.owner import auth as owner_auth
from app.settings import Settings
from app.web.cookies import owner_session_cookie_name
from app.web.csrf import SAFE_METHODS, origin_allowed, submitted_token, tokens_match
from app.web.deps import client_ip, get_clock, get_session, get_settings
from app.web.errors import ResponseException
from app.web.security import OWNER_RESOLVED_STATE

PASSWORD_PATH = "/owner/password"  # noqa: S105 - a path, not a secret


@dataclass(frozen=True)
class OwnerContext:
    owner: PlatformOwner
    session: OwnerSession

    @property
    def csrf_token(self) -> str:
        return self.session.csrf_token


def get_owner(
    request: Request,
    db: Annotated[Session, Depends(get_session)],
    settings: Annotated[Settings, Depends(get_settings)],
    clock: Annotated[Clock, Depends(get_clock)],
) -> OwnerContext | None:
    # Tells OwnerAreaGuardMiddleware that the cookie was looked up: a 400 from here on is the
    # answer to a signed-in owner (or comes after require_owner's 404), not a body-parse error.
    setattr(request.state, OWNER_RESOLVED_STATE, True)
    token = request.cookies.get(owner_session_cookie_name(settings))
    if not token:
        return None
    found = owner_auth.lookup_session(db, token, clock(), SessionPolicy.from_settings(settings))
    if found is None:
        return None
    return OwnerContext(found.owner, found.session)


def require_owner(
    ctx: Annotated[OwnerContext | None, Depends(get_owner)],
) -> OwnerContext:
    if ctx is None:
        raise HTTPException(status_code=404)
    return ctx


def current_owner(
    request: Request, ctx: Annotated[OwnerContext, Depends(require_owner)]
) -> OwnerContext:
    if ctx.owner.must_change_password:
        if request.method in ("GET", "HEAD"):
            raise ResponseException(RedirectResponse(PASSWORD_PATH, status_code=303))
        raise HTTPException(status_code=403)
    return ctx


async def owner_csrf(
    request: Request,
    db: Annotated[Session, Depends(get_session)],
    settings: Annotated[Settings, Depends(get_settings)],
    clock: Annotated[Clock, Depends(get_clock)],
    ctx: Annotated[OwnerContext, Depends(require_owner)],
) -> None:
    if request.method in SAFE_METHODS:
        return
    reason = None
    if not origin_allowed(request, settings):
        reason = "origin"
    elif not tokens_match(ctx.csrf_token, await submitted_token(request)):
        reason = "token"
    if reason is None:
        return
    details = {"reason": reason, "method": request.method, "owner_id": ctx.owner.id}

    def write() -> None:
        audit.record_and_commit(
            db, audit.CSRF_FAILED, ip=client_ip(request), details=details, now=clock()
        )

    await run_in_threadpool(write)
    raise HTTPException(status_code=403)

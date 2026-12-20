"""The platform owner's pages, under ``/owner`` (phase I; docs/design/20-owner-dashboard-plan.md).

``/owner/login`` is the only page anybody can open. Every other route depends on
``require_owner``: 404 for anybody who is not a signed-in owner, for every method, and a
catch-all at the end turns every other path or method under ``/owner`` into the same 404 (no 405
tells a route exists). Writes are CSRF-protected (``owner_csrf``), rate-limited
(``OWNER_WRITE``, counted and committed before the write) and audited by the services.

The sign-in follows ``app.web.routes.auth`` step for step: the login CSRF cookie, the per-IP
limit shared with the agencies, limits of its own per phone and address and per phone across
every address (``unlock-owner`` clears them), failures only, one generic
message, a new token at every sign-in. A temporary password is shown only in the response of
the POST that issued it, with ``Cache-Control: no-store``.
"""

from __future__ import annotations

import secrets
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from sqlalchemy.orm import Session
from starlette.responses import RedirectResponse, Response

from app import audit
from app.auth import ratelimit
from app.auth.passwords import hash_password, password_policy_error, verify_password
from app.auth.phone import InvalidPhoneError, mask_phone, normalize_phone
from app.auth.sessions import SessionPolicy
from app.clock import Clock
from app.models import OWNER_PAYMENT_METHODS
from app.owner import agencies as owner_agencies
from app.owner import auth as owner_auth
from app.owner import payments as owner_payments
from app.owner.payments import OwnerConflict, OwnerError, OwnerNotFound
from app.settings import Settings
from app.web.cookies import (
    clear_login_csrf_cookie,
    clear_owner_session_cookie,
    login_csrf_cookie_name,
    owner_session_cookie_name,
    set_login_csrf_cookie,
    set_owner_session_cookie,
)
from app.web.csrf import login_csrf_protect, new_login_token, usable_login_token
from app.web.deps import client_ip, get_clock, get_session, get_settings
from app.web.owner_deps import (
    OwnerContext,
    current_owner,
    get_owner,
    owner_csrf,
    require_owner,
)
from app.web.pages import page
from app.web.params import DbId, parse_day, parse_db_id
from app.web.routes.auth import GENERIC_FAILURE, rate_limited

router = APIRouter(prefix="/owner")

NO_STORE = {"Cache-Control": "no-store"}
ALL_METHODS = ["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"]
WRONG_CURRENT = "Le mot de passe actuel est incorrect."
MISMATCH = "Les deux nouveaux mots de passe ne sont pas identiques."
UNCHANGED = "Le nouveau mot de passe doit être différent de l'ancien."

ACTIVE_AGENCIES = "agencies"
ACTIVE_NEW = "new"
ACTIVE_PAYMENTS = "payments"

Db = Annotated[Session, Depends(get_session)]
Signed = Annotated[OwnerContext, Depends(current_owner)]


def _shell(ctx: OwnerContext, active: str) -> dict[str, Any]:
    return {"owner_shell": {"owner": ctx.owner, "active": active}, "csrf_token": ctx.csrf_token}


def _write_budget(db: Session, request: Request, ctx: OwnerContext, now: Any) -> None:
    """Count one owner write, committed before the write; the 429 when over the limit."""
    decision = ratelimit.hit(db, ratelimit.OWNER_WRITE, f"owner:{ctx.owner.id}", now)
    db.commit()
    if decision.allowed:
        return
    details = {"scope": "owner_write", "owner_id": ctx.owner.id}
    if decision.first_rejection:
        audit.record_and_commit(
            db, audit.RATE_LIMITED, ip=client_ip(request), details=details, now=now
        )
    else:
        audit.log_only(audit.RATE_LIMITED, ip=client_ip(request), details=details)
    raise HTTPException(status_code=429, headers={"Retry-After": str(decision.retry_after)})


# --- signing in and out -----------------------------------------------------------------------


def _login_page(
    settings: Settings, request: Request, status_code: int = 200, error: str | None = None
) -> Response:
    token = usable_login_token(request.cookies.get(login_csrf_cookie_name(settings)))
    token = token or new_login_token()
    response = page("owner/login.html", status_code=status_code, form_token=token, error=error)
    set_login_csrf_cookie(response, token, settings)
    return response


@router.get("/login")
def owner_login_form(
    request: Request,
    settings: Annotated[Settings, Depends(get_settings)],
    ctx: Annotated[OwnerContext | None, Depends(get_owner)],
) -> Response:
    if ctx is not None:
        return RedirectResponse("/owner", status_code=303)
    return _login_page(settings, request)


@router.post("/login", dependencies=[Depends(login_csrf_protect)])
def owner_login_submit(
    request: Request,
    db: Db,
    settings: Annotated[Settings, Depends(get_settings)],
    clock: Annotated[Clock, Depends(get_clock)],
    phone: Annotated[str, Form(max_length=256)] = "",
    password: Annotated[str, Form(max_length=4096)] = "",
) -> Response:
    now = clock()
    ip = client_ip(request)
    try:
        e164: str | None = normalize_phone(phone)
    except InvalidPhoneError:
        e164 = None
    by_ip = ratelimit.hit(db, ratelimit.LOGIN_IP, ip, now) if ip is not None else None
    ip_allowed = by_ip is None or by_ip.allowed
    # The phone from this address first; the phone from every address only when that passed,
    # so the attempts refused by the tight bucket do not also use up the shared ceiling.
    subject = ratelimit.owner_login_subject(e164, ip) if e164 else None
    by_phone = (
        ratelimit.hit(db, ratelimit.OWNER_LOGIN_PHONE, subject, now)
        if subject is not None and ip_allowed
        else None
    )
    by_phone_all = (
        ratelimit.hit(db, ratelimit.OWNER_LOGIN_PHONE_ALL, e164, now)
        if e164 and by_phone is not None and by_phone.allowed
        else None
    )
    db.commit()  # the counts must survive whatever happens next
    if by_ip is not None and not by_ip.allowed:
        raise rate_limited(db, request, now, "owner_ip", by_ip, e164)
    if by_phone is not None and not by_phone.allowed:
        raise rate_limited(db, request, now, "owner_phone", by_phone, e164)
    if by_phone_all is not None and not by_phone_all.allowed:
        raise rate_limited(db, request, now, "owner_phone_all", by_phone_all, e164)

    result = owner_auth.authenticate_owner(db, e164, password)
    masked = mask_phone(e164) if e164 else None
    if not result.ok or result.owner is None:
        audit.record_and_commit(
            db,
            audit.OWNER_LOGIN_FAILURE,
            ip=ip,
            details={"reason": result.reason, "phone": masked},
            now=now,
        )
        return _login_page(settings, request, status_code=401, error=GENERIC_FAILURE)

    owner = result.owner
    if subject is not None and e164:
        # This address is cleared; the shared ceiling only gets this one attempt back, so a
        # success never wipes failures that came from other addresses.
        ratelimit.reset(db, ratelimit.OWNER_LOGIN_PHONE, subject)
        ratelimit.refund(db, ratelimit.OWNER_LOGIN_PHONE_ALL, e164, now)
    if ip is not None:
        ratelimit.refund(db, ratelimit.LOGIN_IP, ip, now)
    policy = SessionPolicy.from_settings(settings)
    owner_auth.revoke_by_token(
        db, request.cookies.get(owner_session_cookie_name(settings), ""), owner.id, now
    )
    created = owner_auth.create_session(db, owner, now, policy)
    audit.record(
        db,
        audit.OWNER_LOGIN_SUCCESS,
        ip=ip,
        details={"owner_id": owner.id, "phone": masked},
        now=now,
    )
    db.commit()
    target = "/owner/password" if owner.must_change_password else "/owner"
    response = RedirectResponse(target, status_code=303)
    set_owner_session_cookie(response, created.token, settings, policy)
    clear_login_csrf_cookie(response, settings)
    return response


@router.post("/logout", dependencies=[Depends(owner_csrf)])
def owner_logout(
    request: Request,
    db: Db,
    settings: Annotated[Settings, Depends(get_settings)],
    clock: Annotated[Clock, Depends(get_clock)],
    ctx: Annotated[OwnerContext, Depends(require_owner)],
) -> Response:
    now = clock()
    owner_auth.revoke_session(db, ctx.session, now)
    audit.record(
        db, audit.OWNER_LOGOUT, ip=client_ip(request), details={"owner_id": ctx.owner.id}, now=now
    )
    db.commit()
    response = RedirectResponse("/owner/login", status_code=303)
    clear_owner_session_cookie(response, settings)
    return response


# --- the owner's password ---------------------------------------------------------------------


def _password_page(ctx: OwnerContext, error: str | None = None, status_code: int = 200) -> Response:
    return page(
        "owner/password.html",
        status_code=status_code,
        forced=ctx.owner.must_change_password,
        error=error,
        csrf_token=ctx.csrf_token,
    )


@router.get("/password")
def owner_password_form(ctx: Annotated[OwnerContext, Depends(require_owner)]) -> Response:
    return _password_page(ctx)


@router.post("/password", dependencies=[Depends(owner_csrf)])
def owner_password_submit(
    request: Request,
    db: Db,
    settings: Annotated[Settings, Depends(get_settings)],
    clock: Annotated[Clock, Depends(get_clock)],
    ctx: Annotated[OwnerContext, Depends(require_owner)],
    current_password: Annotated[str, Form(max_length=4096)] = "",
    new_password: Annotated[str, Form(max_length=4096)] = "",
    confirm_password: Annotated[str, Form(max_length=4096)] = "",
) -> Response:
    """The same rules as ``/password/change``: wrong guesses of the current password count
    (5 per 15 minutes), the policy applies with the phone, the session token is rotated and every
    other session revoked."""
    now = clock()
    owner = ctx.owner
    subject = f"owner:{owner.id}"
    decision = ratelimit.hit(db, ratelimit.PASSWORD_CHANGE_USER, subject, now)
    db.commit()
    if not decision.allowed:
        details = {"scope": "owner_password_change", "owner_id": owner.id}
        if decision.first_rejection:
            audit.record_and_commit(
                db, audit.RATE_LIMITED, ip=client_ip(request), details=details, now=now
            )
        else:
            audit.log_only(audit.RATE_LIMITED, ip=client_ip(request), details=details)
        raise HTTPException(status_code=429, headers={"Retry-After": str(decision.retry_after)})
    if not verify_password(current_password, owner.password_hash):
        return _password_page(ctx, WRONG_CURRENT, 400)
    ratelimit.refund(db, ratelimit.PASSWORD_CHANGE_USER, subject, now)
    db.commit()
    if new_password != confirm_password:
        return _password_page(ctx, MISMATCH, 400)
    if new_password == current_password:
        return _password_page(ctx, UNCHANGED, 400)
    problem = password_policy_error(new_password, owner.phone)
    if problem is not None:
        return _password_page(ctx, problem, 400)
    owner.password_hash = hash_password(new_password)
    owner.must_change_password = False
    owner.updated_at = now
    policy = SessionPolicy.from_settings(settings)
    created = owner_auth.create_session(db, owner, now, policy)
    owner_auth.revoke_all_for_owner(db, owner.id, now, except_session_id=created.row.id)
    audit.record(
        db,
        audit.OWNER_PASSWORD_CHANGED,
        ip=client_ip(request),
        details={"owner_id": owner.id},
        now=now,
    )
    db.commit()
    response = RedirectResponse("/owner", status_code=303)
    set_owner_session_cookie(response, created.token, settings, policy)
    return response


# --- the agencies -----------------------------------------------------------------------------


@router.get("")
def owner_dashboard(db: Db, ctx: Signed) -> Response:
    rows = owner_agencies.overview(db)
    active, suspended = owner_agencies.counts(rows)
    return page(
        "owner/dashboard.html",
        **_shell(ctx, ACTIVE_AGENCIES),
        rows=rows,
        active_count=active,
        suspended_count=suspended,
        grand_totals=owner_agencies.total_paid(rows),
    )


def _new_agency_page(
    ctx: OwnerContext,
    *,
    error: str | None = None,
    form: dict[str, str] | None = None,
    status_code: int = 200,
) -> Response:
    return page(
        "owner/agency_new.html",
        status_code=status_code,
        **_shell(ctx, ACTIVE_NEW),
        error=error,
        form=form or {"currency": owner_agencies.DEFAULT_CURRENCY},
    )


@router.get("/agencies/new")
def owner_agency_new(ctx: Signed) -> Response:
    return _new_agency_page(ctx)


@router.post("/agencies", dependencies=[Depends(owner_csrf)])
def owner_agency_create(
    request: Request,
    db: Db,
    clock: Annotated[Clock, Depends(get_clock)],
    ctx: Signed,
    slug: Annotated[str, Form(max_length=256)] = "",
    name: Annotated[str, Form(max_length=1024)] = "",
    currency: Annotated[str, Form(max_length=16)] = "",
    direct_label: Annotated[str, Form(max_length=64)] = "",
    manager_name: Annotated[str, Form(max_length=512)] = "",
    manager_phone: Annotated[str, Form(max_length=256)] = "",
) -> Response:
    now = clock()
    _write_budget(db, request, ctx, now)
    form = {
        "slug": slug,
        "name": name,
        "currency": currency,
        "direct_label": direct_label,
        "manager_name": manager_name,
        "manager_phone": manager_phone,
    }
    try:
        created = owner_agencies.create_agency(
            db,
            ctx.owner,
            slug=slug,
            name=name,
            currency=currency,
            direct_label=direct_label,
            manager_name=manager_name,
            manager_phone=manager_phone,
            now=now,
            ip=client_ip(request),
        )
    except OwnerError as exc:
        return _new_agency_page(ctx, error=str(exc), form=form, status_code=400)
    return page(
        "owner/agency_created.html",
        headers=NO_STORE,
        **_shell(ctx, ACTIVE_NEW),
        created=created,
        heading="Agence ajoutée",
    )


def _agency_page(
    db: Session,
    ctx: OwnerContext,
    agency_id: int,
    *,
    error: str | None = None,
    form: dict[str, str] | None = None,
    status_code: int = 200,
) -> Response:
    try:
        row = owner_agencies.get_agency_row(db, agency_id)
    except OwnerNotFound:
        raise HTTPException(status_code=404) from None
    return page(
        "owner/agency.html",
        status_code=status_code,
        **_shell(ctx, ACTIVE_AGENCIES),
        row=row,
        payments=owner_payments.list_payments(db, agency_id=agency_id),
        totals=owner_payments.totals(db, agency_id=agency_id),
        pending=owner_agencies.pending_managers(db, agency_id),
        methods=[(m, owner_payments.METHOD_LABELS[m]) for m in OWNER_PAYMENT_METHODS],
        request_key=secrets.token_urlsafe(24),
        error=error,
        form=form or {"currency": row.agency.currency, "method": "cash"},
    )


@router.get("/agencies/{agency_id}")
def owner_agency_detail(agency_id: DbId, db: Db, ctx: Signed) -> Response:
    return _agency_page(db, ctx, agency_id)


def _back(agency_id: int) -> Response:
    return RedirectResponse(f"/owner/agencies/{agency_id}", status_code=303)


def _not_found(exc: OwnerError) -> None:
    if isinstance(exc, OwnerNotFound):
        raise HTTPException(status_code=404) from None


def _suspend_page(
    db: Session,
    ctx: OwnerContext,
    agency_id: int,
    *,
    error: str | None = None,
    reason: str = "",
    status_code: int = 200,
) -> Response:
    """The confirmation of a suspension: the agency, how many active accounts it locks out, the
    reason asked for. Nothing is written."""
    try:
        row = owner_agencies.get_agency_row(db, agency_id)
    except OwnerNotFound:
        raise HTTPException(status_code=404) from None
    if row.agency.is_suspended:
        return _back(agency_id)
    return page(
        "owner/agency_suspend.html",
        status_code=status_code,
        headers=NO_STORE,
        **_shell(ctx, ACTIVE_AGENCIES),
        row=row,
        error=error,
        reason=reason,
        min_reason=owner_agencies.MIN_SUSPEND_REASON,
        max_reason=owner_agencies.MAX_SUSPEND_REASON,
    )


@router.get("/agencies/{agency_id}/suspend")
def owner_agency_suspend_confirm(agency_id: DbId, db: Db, ctx: Signed) -> Response:
    return _suspend_page(db, ctx, agency_id)


@router.post("/agencies/{agency_id}/suspend", dependencies=[Depends(owner_csrf)])
def owner_agency_suspend(
    request: Request,
    agency_id: DbId,
    db: Db,
    clock: Annotated[Clock, Depends(get_clock)],
    ctx: Signed,
    reason: Annotated[str, Form(max_length=2048)] = "",
) -> Response:
    now = clock()
    _write_budget(db, request, ctx, now)
    try:
        owner_agencies.suspend(
            db, ctx.owner, agency_id, reason=reason, now=now, ip=client_ip(request)
        )
    except OwnerError as exc:
        db.rollback()
        _not_found(exc)
        return _suspend_page(
            db, ctx, agency_id, error=str(exc), reason=reason[:500], status_code=400
        )
    db.commit()
    return _back(agency_id)


@router.post("/agencies/{agency_id}/reactivate", dependencies=[Depends(owner_csrf)])
def owner_agency_reactivate(
    request: Request,
    agency_id: DbId,
    db: Db,
    clock: Annotated[Clock, Depends(get_clock)],
    ctx: Signed,
) -> Response:
    now = clock()
    _write_budget(db, request, ctx, now)
    try:
        owner_agencies.reactivate(db, ctx.owner, agency_id, now=now, ip=client_ip(request))
    except OwnerError as exc:
        db.rollback()
        _not_found(exc)
        raise
    db.commit()
    return _back(agency_id)


@router.post(
    "/agencies/{agency_id}/managers/{user_id}/temp-password", dependencies=[Depends(owner_csrf)]
)
def owner_manager_temp_password(
    request: Request,
    agency_id: DbId,
    user_id: DbId,
    db: Db,
    clock: Annotated[Clock, Depends(get_clock)],
    ctx: Signed,
    expected_temp_id: Annotated[str, Form(max_length=32)] = "",
) -> Response:
    """Like the staff pages' re-issue: the form carries the id of the latest temporary password
    it saw, so a reload or a double click shows the page again instead of issuing another one
    (which would retire the password just shown)."""
    now = clock()
    _write_budget(db, request, ctx, now)
    try:
        issued = owner_agencies.reissue_manager_password(
            db,
            ctx.owner,
            agency_id,
            user_id,
            expected_temp_id=expected_temp_id,
            now=now,
            ip=client_ip(request),
        )
    except OwnerNotFound:
        raise HTTPException(status_code=404) from None
    except owner_agencies.OwnerReplay as exc:
        return _agency_page(db, ctx, agency_id, error=str(exc), status_code=409)
    return page(
        "owner/agency_created.html",
        headers=NO_STORE,
        **_shell(ctx, ACTIVE_AGENCIES),
        created=issued,
        heading="Nouveau mot de passe temporaire",
    )


@router.post("/agencies/{agency_id}/payments", dependencies=[Depends(owner_csrf)])
def owner_payment_record(
    request: Request,
    agency_id: DbId,
    db: Db,
    clock: Annotated[Clock, Depends(get_clock)],
    ctx: Signed,
    amount: Annotated[str, Form(max_length=512)] = "",
    currency: Annotated[str, Form(max_length=16)] = "",
    paid_on: Annotated[str, Form(max_length=32)] = "",
    method: Annotated[str, Form(max_length=32)] = "",
    period_from: Annotated[str, Form(max_length=32)] = "",
    period_to: Annotated[str, Form(max_length=32)] = "",
    note: Annotated[str, Form(max_length=2048)] = "",
    request_key: Annotated[str, Form(max_length=128)] = "",
) -> Response:
    now = clock()
    _write_budget(db, request, ctx, now)
    form = {
        "amount": amount,
        "currency": currency,
        "paid_on": paid_on,
        "method": method,
        "period_from": period_from,
        "period_to": period_to,
        "note": note,
    }
    try:
        owner_payments.record_payment(
            db,
            ctx.owner,
            agency_id,
            amount=amount,
            currency=currency,
            paid_on=paid_on,
            method=method,
            period_from=period_from,
            period_to=period_to,
            note=note,
            request_key=request_key,
            now=now,
            ip=client_ip(request),
        )
        db.commit()
    except OwnerError as exc:
        db.rollback()
        _not_found(exc)
        status = 409 if isinstance(exc, OwnerConflict) else 400
        return _agency_page(db, ctx, agency_id, error=str(exc), form=form, status_code=status)
    return _back(agency_id)


@router.post(
    "/agencies/{agency_id}/payments/{payment_id}/cancel", dependencies=[Depends(owner_csrf)]
)
def owner_payment_cancel(
    request: Request,
    agency_id: DbId,
    payment_id: DbId,
    db: Db,
    clock: Annotated[Clock, Depends(get_clock)],
    ctx: Signed,
    reason: Annotated[str, Form(max_length=2048)] = "",
) -> Response:
    now = clock()
    _write_budget(db, request, ctx, now)
    try:
        owner_payments.cancel_payment(
            db, ctx.owner, agency_id, payment_id, reason=reason, now=now, ip=client_ip(request)
        )
        db.commit()
    except OwnerError as exc:
        db.rollback()
        _not_found(exc)
        status = 409 if isinstance(exc, OwnerConflict) else 400
        return _agency_page(db, ctx, agency_id, error=str(exc), status_code=status)
    return _back(agency_id)


# --- every payment ----------------------------------------------------------------------------


@router.get("/payments")
def owner_payments_list(
    db: Db,
    ctx: Signed,
    agency: Annotated[str | None, Query(max_length=32)] = None,
    date_from: Annotated[str | None, Query(alias="from", max_length=32)] = None,
    date_to: Annotated[str | None, Query(alias="to", max_length=32)] = None,
) -> Response:
    agency_id = None
    if agency:
        agency_id = parse_db_id(agency)
        if agency_id is None:
            raise HTTPException(status_code=400)
    start, end = parse_day(date_from), parse_day(date_to)
    return page(
        "owner/payments.html",
        **_shell(ctx, ACTIVE_PAYMENTS),
        agencies=owner_agencies.all_agencies(db),
        payments=owner_payments.list_payments(
            db, agency_id=agency_id, date_from=start, date_to=end
        ),
        totals=owner_payments.totals(db, agency_id=agency_id, date_from=start, date_to=end),
        limit=owner_payments.LIST_LIMIT,
        chosen={
            "agency": agency_id,
            "from": start.isoformat() if start else "",
            "to": end.isoformat() if end else "",
        },
    )


# --- everything else under /owner: the same 404 for everyone -----------------------------------


@router.api_route("", methods=ALL_METHODS, include_in_schema=False)
@router.api_route("/{rest:path}", methods=ALL_METHODS, include_in_schema=False)
def owner_not_found() -> Response:
    raise HTTPException(status_code=404)

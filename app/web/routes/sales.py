"""The sale pages that are not the entry form: the day's list, a sale with its history, the
void confirmation, and « Annuler après clôture » (the manager cancels a sale of a closed day in
one guided action: ``app/cancel_after_close.py``). The entry, read-back, confirm and edit routes
are in ``sale_entry.py``; the shared logic (errors as pages, rate limits, page builders) in
``app/web/sale_pages.py``.

Same rules as the entry routes: CSRF on the router, ``can_use_sales_screens``, the agency from the
session, another agency's or (staff) another sign's sale is a 404, no-store pages.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy.exc import DBAPIError
from starlette.responses import RedirectResponse, Response

from app import accounts, approvals, cancel_after_close, days, permissions, reasons, sales
from app.auth import ratelimit
from app.errors import RETRY_LATER, UserError, is_lock_conflict
from app.models import SALE_VOIDED, ReportDay
from app.sales import SaleView
from app.web import sale_forms
from app.web.csrf import csrf_protect
from app.web.deps import AuthContext, client_ip, require_permission
from app.web.params import DayParam, DbId, parse_day
from app.web.sale_pages import (
    Auth,
    Db,
    Failure,
    Now,
    Posted,
    cancel_after_close_page,
    detail_page,
    failure_for,
    get_sale,
    go_to,
    list_page,
    throttle,
    void_page,
)

router = APIRouter(prefix="/sales", dependencies=[Depends(csrf_protect)])

MAX_SIGN_FILTER = 32
DONE_AFTER_CLOSE = "annulee-apres-cloture"
# The permission that guards « Rouvrir la journée »: the manager only.
Reopener = Annotated[AuthContext, Depends(require_permission(permissions.can_reopen_day))]


@router.get("")
def sale_list(
    db: Db,
    clock: Now,
    auth: Auth,
    day: DayParam = None,
    sign: Annotated[str | None, Query(max_length=MAX_SIGN_FILTER)] = None,
) -> Response:
    chosen = parse_day(day) or clock().date()
    wanted: list[str] | None = None
    if sign and sign.strip():
        try:
            wanted = [accounts.normalize_staff_sign(sign)]
        except accounts.AccountError:
            wanted = [sign.strip()]
    views = sales.sales_for_day_for(db, auth.user, chosen, signs=wanted)
    return list_page(db, auth, clock, chosen, views, wanted[0] if wanted else "")


@router.get("/{sale_id}")
def sale_detail(
    sale_id: DbId,
    db: Db,
    clock: Now,
    auth: Auth,
    fait: Annotated[str | None, Query(max_length=32)] = None,
) -> Response:
    view = get_sale(db, auth, sale_id)
    # The banner only for a sale this action really cancelled; looked up only when asked for.
    done = fait == DONE_AFTER_CLOSE and cancel_after_close.cancelled_here(
        db, auth.user.agency_id, view
    )
    return detail_page(db, auth, clock, view, cancelled_after_close=done)


@router.get("/{sale_id}/void")
def sale_confirm_void(sale_id: DbId, db: Db, clock: Now, auth: Auth) -> Response:
    """The confirmation step: nothing changes until the form on this page is posted."""
    view = get_sale(db, auth, sale_id)
    if view.status == SALE_VOIDED:
        return detail_page(db, auth, clock, view, error=sales.VOIDED, status_code=409)
    return void_page(db, auth, view)


@router.post("/{sale_id}/void")
def sale_void(
    sale_id: DbId, request: Request, db: Db, clock: Now, auth: Auth, posted: Posted
) -> Response:
    throttle(db, request, auth, clock, write=True)
    view = get_sale(db, auth, sale_id)
    raw = posted.get("reason")
    reason = raw[: sale_forms.CLIP] if isinstance(raw, str) else ""
    raw_version = posted.get("version_no")
    # The version the confirmation page was built on is required: no version, no stale check.
    version = sale_forms.parse_version(raw_version) if isinstance(raw_version, str) else None
    if version is None:
        return detail_page(db, auth, clock, view, error=sale_forms.BAD_VERSION, status_code=400)
    try:
        reasons.required_reason(reason)
    except reasons.ReasonError as exc:
        return void_page(
            db, auth, view, reason=reason, errors={"reason": str(exc)}, status_code=400
        )
    try:
        sales.void_sale(
            db,
            auth.user,
            view.id,
            reason,
            now=clock(),
            ip=client_ip(request),
            expected_version=version,
        )
        db.commit()
    except UserError as exc:
        db.rollback()
        failure = failure_for(exc)
        return detail_page(db, auth, clock, view, error=failure.message, status_code=failure.status)
    return go_to(view.id)


# --- « Annuler après clôture » (the manager only) ---------------------------------------------


def _day_of(db: Db, auth: AuthContext, view: SaleView) -> ReportDay | None:
    return days.get_day(db, auth.user.agency_id, view.day)


@router.get("/{sale_id}/cancel-after-close")
def sale_confirm_cancel_after_close(sale_id: DbId, db: Db, clock: Now, auth: Reopener) -> Response:
    """The confirmation step: nothing changes until the form on this page is posted."""
    view = get_sale(db, auth, sale_id)
    report_day = _day_of(db, auth, view)
    problem = cancel_after_close.refusal(auth.user, view, report_day)
    if (
        problem is None
        and report_day is not None
        and not cancel_after_close.was_a_sale_at_first_close(db, auth.user, view, report_day)
    ):
        problem = cancel_after_close.NOT_FROM_FIRST_CLOSE
    if problem is not None:
        return detail_page(db, auth, clock, view, error=problem, status_code=409)
    return cancel_after_close_page(db, auth, view)


@router.post("/{sale_id}/cancel-after-close")
def sale_cancel_after_close(
    sale_id: DbId, request: Request, db: Db, clock: Now, auth: Reopener, posted: Posted
) -> Response:
    """Reopen, cancel, compare, set aside and close again, in one transaction (see
    ``app/cancel_after_close.py``). Anything that still blocks the close: everything is rolled
    back and the manager is told why, and how to do it step by step."""
    throttle(db, request, auth, clock, write=True, limit=ratelimit.DAY_ACTION_USER)
    view = get_sale(db, auth, sale_id)
    raw = posted.get("reason")
    reason = raw[: sale_forms.CLIP] if isinstance(raw, str) else ""
    raw_version = posted.get("version_no")
    version = sale_forms.parse_version(raw_version) if isinstance(raw_version, str) else None
    if version is None:
        return detail_page(db, auth, clock, view, error=sale_forms.BAD_VERSION, status_code=400)
    try:
        reasons.required_reason(reason)
    except reasons.ReasonError as exc:
        return cancel_after_close_page(
            db, auth, view, reason=reason, errors={"reason": str(exc)}, status_code=400
        )
    try:
        cancel_after_close.cancel_after_close(
            db, auth.user, view.id, reason, expected_version=version, now=clock(),
            ip=client_ip(request),
        )  # fmt: skip
        db.commit()
    except approvals.CloseBlocked as blocked:
        db.rollback()  # all or nothing: the day stays closed and the sale active
        message = f"{cancel_after_close.NOTHING_CHANGED} {'; '.join(blocked.reasons)}"
        return cancel_after_close_page(
            db, auth, view, reason=reason, error=message, status_code=409
        )
    except UserError as exc:
        db.rollback()
        failure = failure_for(exc)
        if isinstance(exc, days.DayError):
            failure = Failure(409, str(exc))
        return detail_page(db, auth, clock, view, error=failure.message, status_code=failure.status)
    except DBAPIError as exc:
        if not is_lock_conflict(exc):
            raise
        db.rollback()
        return cancel_after_close_page(
            db, auth, view, reason=reason, error=RETRY_LATER, status_code=409
        )
    return RedirectResponse(f"/sales/{view.id}?fait={DONE_AFTER_CLOSE}", status_code=303)


__all__ = ["router"]

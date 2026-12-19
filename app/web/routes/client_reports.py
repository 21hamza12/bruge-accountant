"""The two documents of phase G4: « Factures impayées » (the agency's unpaid invoices) and
« Situation de client » (one client's statement over a period), each as a page, a printable A4
page and an Excel file; and G5's prepared reminder of one client (« Relance », decision 8): a
page with the text to copy and a printable A4 letter. The application sends nothing: no e-mail,
no SMS, no call; the accountant copies or prints it and sends it herself.

Beside G2's and G3's pages and with the same rules: manager and accountant only
(``permissions.can_record_client_payment``), staff get the 403 page and a ``permission_denied``
audit event. The agency is the session's: a client of another agency is a 404. Reads count
against ``CLIENT_READ_USER``. URLs carry ids and dates only (``?du=2026-12-01&au=2026-12-17``),
never a name or a phone. Pages are ``Cache-Control: no-store`` and show the P.B only, never the
cost or the profit (decision 24). The printable pages use the application's stylesheet only: no
script, nothing inline (the strict CSP). An Excel download is audited (which document, the
client's id and the dates).
"""

from __future__ import annotations

from datetime import date
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy import select
from sqlalchemy.orm import Session
from starlette.responses import RedirectResponse, Response

from app import audit
from app import client_invoices as ci
from app import client_openings as co
from app import client_reminders as reminders
from app import client_reports as cr
from app import export_client_reports as export
from app.client_accounts import AccountConflict, ClientAccountError
from app.clock import Clock
from app.models import Agency
from app.web.csrf import csrf_protect
from app.web.deps import AuthContext, client_ip
from app.web.pages import page
from app.web.params import ClientId
from app.web.routes.client_accounts import NO_STORE, Auth, _client_or_404, _read
from app.web.sale_pages import Db, Now
from app.web.shell import ACTIVE_CLIENTS, shell_context

router = APIRouter(prefix="/client-reports", dependencies=[Depends(csrf_protect)])

DayText = Annotated[str | None, Query(max_length=10)]
BAD_DAY = "Saisissez des dates valides (AAAA-MM-JJ)."


def _agency(db: Session, auth: AuthContext) -> Agency:
    return db.scalars(select(Agency).where(Agency.id == auth.user.agency_id)).one()


def _download(content: bytes, name: str) -> Response:
    return Response(
        content,
        media_type=export.XLSX_MEDIA_TYPE,
        headers={
            **NO_STORE,
            "Content-Disposition": f'attachment; filename="{name}"',
            "X-Content-Type-Options": "nosniff",
        },
    )


def _audit(
    db: Session, request: Request, auth: AuthContext, clock: Clock, **details: object
) -> None:
    audit.record(
        db, audit.CLIENT_REPORT_DOWNLOADED, agency_id=auth.user.agency_id,
        actor_user_id=auth.user.id, ip=client_ip(request), details=dict(details), now=clock(),
    )  # fmt: skip
    db.commit()


# --- « Factures impayées » --------------------------------------------------------------------


@router.get("/unpaid")
def unpaid(request: Request, db: Db, clock: Now, auth: Auth) -> Response:
    _read(db, request, auth, clock)
    return page(
        "client_reports/unpaid.html",
        headers=NO_STORE,
        **shell_context(db, auth, ACTIVE_CLIENTS),
        found=cr.unpaid_invoices(db, auth.user, today=clock().date()),
        openings=co.opening_debts(db, auth.user),
        labels=ci.STATUS_LABELS,
    )


@router.get("/unpaid/print")
def unpaid_print(request: Request, db: Db, clock: Now, auth: Auth) -> Response:
    _read(db, request, auth, clock)
    return page(
        "client_reports/unpaid_print.html",
        headers=NO_STORE,
        found=cr.unpaid_invoices(db, auth.user, today=clock().date()),
        openings=co.opening_debts(db, auth.user),
        block=ci._agency_block(db, auth.user.agency_id),
        labels=ci.STATUS_LABELS,
    )


@router.get("/unpaid.xlsx")
def unpaid_xlsx(request: Request, db: Db, clock: Now, auth: Auth) -> Response:
    _read(db, request, auth, clock)
    today = clock().date()
    found = cr.unpaid_invoices(db, auth.user, today=today)
    agency = _agency(db, auth)
    content = export.build_unpaid_xlsx(
        found, agency_name=agency.name, currency=agency.currency,
        openings=co.opening_debts(db, auth.user),
    )  # fmt: skip
    _audit(db, request, auth, clock, report="unpaid", day=today.isoformat())
    return _download(content, export.unpaid_filename(today))


# --- « Situation de client » ------------------------------------------------------------------


def _day(raw: str | None) -> date | None:
    if not raw:
        return None
    try:
        return date.fromisoformat(raw)
    except ValueError:
        raise ClientAccountError(BAD_DAY) from None


def _situation(
    db: Session, auth: AuthContext, clock: Clock, client_id: int, du: str | None, au: str | None
) -> cr.SituationPage | Response | str:
    """The statement asked for; a redirect for a merged client; the French error of a bad
    period."""
    client = _client_or_404(db, auth, client_id)
    if client.merged_into_id is not None:
        return RedirectResponse(
            f"/client-reports/clients/{client.merged_into_id}/situation", status_code=303
        )
    try:
        return cr.client_situation(
            db, auth.user, client.id, start=_day(du), end=_day(au), today=clock().date()
        )
    except ClientAccountError as exc:
        return str(exc)


def _situation_page(
    db: Session,
    auth: AuthContext,
    clock: Clock,
    client_id: int,
    du: str | None,
    au: str | None,
) -> Response:
    asked = _situation(db, auth, clock, client_id, du, au)
    if isinstance(asked, Response):
        return asked
    error = asked if isinstance(asked, str) else None
    found = _situation(db, auth, clock, client_id, None, None) if error is not None else asked
    if not isinstance(found, cr.SituationPage):  # pragma: no cover - the default is valid
        raise HTTPException(status_code=404)
    return page(
        "client_reports/situation.html",
        status_code=400 if error else 200,
        headers=NO_STORE,
        **shell_context(db, auth, ACTIVE_CLIENTS),
        found=found,
        lines=cr.statement_lines(found),
        labels=ci.STATUS_LABELS,
        query=_query(found),
        today=clock().date(),
        error=error,
    )


def _query(found: cr.SituationPage) -> str:
    """The period of the statement shown, for its print, Excel and back links. A default
    statement narrowed to its last ``MAX_LINES`` lines gives no start: the links narrow it the
    same way (a start of its own could hold more than the cap, one day alone, and be refused)."""
    s = found.situation
    if found.narrowed:
        return f"au={s.end.isoformat()}"
    return f"du={s.start.isoformat()}&au={s.end.isoformat()}"


@router.get("/clients/{client_id}/situation")
def situation(
    client_id: ClientId,
    request: Request,
    db: Db,
    clock: Now,
    auth: Auth,
    du: DayText = None,
    au: DayText = None,
) -> Response:
    _read(db, request, auth, clock)
    return _situation_page(db, auth, clock, client_id, du, au)


@router.get("/clients/{client_id}/situation/print")
def situation_print(
    client_id: ClientId,
    request: Request,
    db: Db,
    clock: Now,
    auth: Auth,
    du: DayText = None,
    au: DayText = None,
) -> Response:
    _read(db, request, auth, clock)
    found = _situation(db, auth, clock, client_id, du, au)
    if not isinstance(found, cr.SituationPage):
        return _situation_page(db, auth, clock, client_id, du, au)
    return page(
        "client_reports/situation_print.html",
        headers=NO_STORE,
        found=found,
        lines=cr.statement_lines(found, for_client=True),
        labels=ci.STATUS_LABELS,
        query=_query(found),
        block=ci._agency_block(db, auth.user.agency_id),
    )


@router.get("/clients/{client_id}/situation.xlsx")
def situation_xlsx(
    client_id: ClientId,
    request: Request,
    db: Db,
    clock: Now,
    auth: Auth,
    du: DayText = None,
    au: DayText = None,
) -> Response:
    _read(db, request, auth, clock)
    found = _situation(db, auth, clock, client_id, du, au)
    if not isinstance(found, cr.SituationPage):
        return _situation_page(db, auth, clock, client_id, du, au)
    agency = _agency(db, auth)
    content = export.build_situation_xlsx(found, agency_name=agency.name, currency=agency.currency)
    s = found.situation
    _audit(
        db, request, auth, clock, report="situation", client_id=found.client.id,
        start=s.start.isoformat(), end=s.end.isoformat(),
    )  # fmt: skip
    return _download(content, export.situation_filename(found))


# --- « Relance » (G5) -------------------------------------------------------------------------


def _reminder(
    db: Session, auth: AuthContext, clock: Clock, client_id: int
) -> reminders.Reminder | Response:
    """The reminder of an active client; a redirect to the client kept for a merged one."""
    client = _client_or_404(db, auth, client_id)
    if client.merged_into_id is not None:
        return RedirectResponse(
            f"/client-reports/clients/{client.merged_into_id}/reminder", status_code=303
        )
    try:
        return reminders.prepare_reminder(db, auth.user, client.id, today=clock().date())
    except AccountConflict:  # pragma: no cover - merged between the two reads
        raise HTTPException(status_code=404) from None


@router.get("/clients/{client_id}/reminder")
def reminder(client_id: ClientId, request: Request, db: Db, clock: Now, auth: Auth) -> Response:
    _read(db, request, auth, clock)
    found = _reminder(db, auth, clock, client_id)
    if isinstance(found, Response):
        return found
    return page(
        "client_reports/reminder.html",
        headers=NO_STORE,
        **shell_context(db, auth, ACTIVE_CLIENTS),
        found=found,
        labels=ci.STATUS_LABELS,
    )


@router.get("/clients/{client_id}/reminder/print")
def reminder_print(
    client_id: ClientId, request: Request, db: Db, clock: Now, auth: Auth
) -> Response:
    _read(db, request, auth, clock)
    found = _reminder(db, auth, clock, client_id)
    if isinstance(found, Response):
        return found
    return page("client_reports/reminder_print.html", headers=NO_STORE, found=found)


__all__ = ["router"]

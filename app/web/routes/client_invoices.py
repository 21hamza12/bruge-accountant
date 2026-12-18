"""The client invoice pages (phase G, slice G3): « Factures », one invoice, « Créer une facture »,
« Annuler par un avoir », the manager's decision on a credit note (from « À approuver »), and the
printable A4 pages of an invoice and of a credit note.

Beside G2's account pages and with the same rules: manager and accountant only
(``permissions.can_record_client_payment``), staff get the 403 page and a ``permission_denied``
audit event; the decision is the manager's. The agency is the session's: an invoice of another
agency is a 404. CSRF on the router; reads count against ``CLIENT_READ_USER``, writes against
``CLIENT_WRITE_USER``; every form carries a ``request_key``. Names and phones never go into a
URL: the search is a POST. Pages are ``Cache-Control: no-store`` and show the P.B only, never the
cost or the profit (decision 24).

The printable pages are plain HTML with the application's stylesheet (its print rules): printed
or saved as PDF from the browser, no script, nothing inline, so they work under the strict CSP.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session
from starlette.responses import RedirectResponse, Response

from app import client_accounts as ca
from app import client_invoices as ci
from app import client_links, permissions
from app.client_accounts import AccountNotFound, ClientAccountError
from app.clock import Clock
from app.web.csrf import csrf_protect
from app.web.deps import AuthContext, client_ip
from app.web.pages import page
from app.web.params import ClientId, DbId, parse_db_id
from app.web.routes.client_accounts import (
    DONE,
    MAX_PAGE,
    NO_STORE,
    Auth,
    Done,
    PageNo,
    _account_or_404,
    _chosen_ids,
    _fresh_key_if_stale,
    _read,
    _status,
    _text,
    _waiting_page,
    _write,
    new_key,
)
from app.web.sale_pages import Db, Now, Posted
from app.web.shell import ACTIVE_CLIENTS, shell_context

router = APIRouter(prefix="/client-invoices", dependencies=[Depends(csrf_protect)])

DONE_INVOICES = {
    **DONE,
    "facture": "Facture créée.",
    "avoir": "Facture annulée par un avoir.",
}
STATUS_LABELS = ci.STATUS_LABELS


def _invoice_or_404(db: Session, auth: AuthContext, invoice_id: int) -> ci.InvoicePage:
    try:
        return ci.get_invoice(db, auth.user, invoice_id)
    except AccountNotFound:
        raise HTTPException(status_code=404) from None


# --- the list ---------------------------------------------------------------------------------


def _list_page(
    db: Session, auth: AuthContext, clock: Clock, query: str = "", number: int = 1
) -> Response:
    waiting = client_links.sweep(db, auth.user.agency_id, clock())
    return page(
        "client_invoices/list.html",
        headers=NO_STORE,
        **shell_context(db, auth, ACTIVE_CLIENTS),
        found=ci.invoice_list(db, auth.user, query, number, today=clock().date()),
        query=query,
        today=clock().date(),
        labels=STATUS_LABELS,
        waiting=waiting,
    )


@router.get("")
def invoice_list(request: Request, db: Db, clock: Now, auth: Auth, number: PageNo = 1) -> Response:
    _read(db, request, auth, clock)
    return _list_page(db, auth, clock, number=number)


@router.post("/search")
def invoice_search(request: Request, db: Db, clock: Now, auth: Auth, posted: Posted) -> Response:
    _read(db, request, auth, clock)
    number = parse_db_id(_text(posted, "page")) or 1
    return _list_page(db, auth, clock, _text(posted, "q")[:120], min(number, MAX_PAGE))


# --- creating one -----------------------------------------------------------------------------


def _new_page(
    db: Session,
    auth: AuthContext,
    clock: Clock,
    client_id: int,
    form: dict[str, str] | None,
    *,
    chosen: set[int] | None = None,
    confirm_duplicate: bool = False,
    error: str | None = None,
    status_code: int = 200,
) -> Response:
    waiting = client_links.sweep(db, auth.user.agency_id, clock())
    acc = _account_or_404(db, auth, client_id)
    if isinstance(acc, Response):
        return acc
    new = ci.new_invoice(db, auth.user, acc.client.id)
    return page(
        "client_invoices/new.html",
        status_code=status_code,
        headers=NO_STORE,
        **shell_context(db, auth, ACTIVE_CLIENTS),
        new=new,
        acc=new.acc,
        form=form or {"request_key": new_key()},
        # every sale that may go on an invoice is ticked at first, oldest first
        chosen={c.sale.sale_id for c in new.ok} if chosen is None else chosen,
        confirm_duplicate=confirm_duplicate,
        today=clock().date(),
        waiting=waiting,
        error=error,
    )


@router.get("/clients/{client_id}/new")
def invoice_new(client_id: ClientId, request: Request, db: Db, clock: Now, auth: Auth) -> Response:
    _read(db, request, auth, clock)
    return _new_page(db, auth, clock, client_id, None)


@router.post("/clients/{client_id}")
def invoice_add(
    client_id: ClientId, request: Request, db: Db, clock: Now, auth: Auth, posted: Posted
) -> Response:
    _write(db, request, auth, clock)
    form = {"request_key": _text(posted, "request_key")}
    chosen = _chosen_ids(posted, ci.MAX_INVOICE_SALES)
    confirm = _text(posted, "confirm_duplicate") == "1"
    try:
        written = ci.create_invoice(
            db, auth.user, client_id, sale_ids=chosen, request_key=form["request_key"],
            confirm_duplicates=confirm, now=clock(), ip=client_ip(request),
        )  # fmt: skip
        db.commit()
    except (ClientAccountError, DBAPIError) as exc:
        status, message = _status(db, exc)
        _fresh_key_if_stale(exc, form)
        return _new_page(
            db, auth, clock, client_id, form, chosen=set(chosen), confirm_duplicate=confirm,
            error=message, status_code=status,
        )  # fmt: skip
    done = "facture" if written.created else "deja"
    return RedirectResponse(f"/client-invoices/{written.row.id}?fait={done}", status_code=303)


# --- credit notes -----------------------------------------------------------------------------


@router.post("/requests/{request_id}/decision")
def decide(
    request_id: DbId, request: Request, db: Db, clock: Now, auth: Auth, posted: Posted
) -> Response:
    _write(db, request, auth, clock)
    try:
        ca.check_request_key(_text(posted, "request_key"))
        ci.decide_credit_note(
            db, auth.user, request_id, decision=_text(posted, "decision"),
            note=_text(posted, "note"), now=clock(), ip=client_ip(request),
        )  # fmt: skip
        db.commit()
    except (ClientAccountError, DBAPIError) as exc:
        status, message = _status(db, exc)
        return _waiting_page(db, auth, error=message, status_code=status)
    return RedirectResponse("/client-accounts/waiting?fait=decide", status_code=303)


@router.get("/credit-notes/{note_id}/print")
def credit_note_print(note_id: DbId, request: Request, db: Db, clock: Now, auth: Auth) -> Response:
    _read(db, request, auth, clock)
    try:
        found = ci.get_credit_note(db, auth.user, note_id)
    except AccountNotFound:
        raise HTTPException(status_code=404) from None
    return page(
        "client_invoices/print.html",
        headers=NO_STORE,
        doc=found.note,
        invoice=found.invoice,
        lines=found.lines,
        note=found.note,
        block=ci.printed_block(found.note.agency_block),
        cancelled_by=None,
    )


def _cancel_page(
    db: Session,
    auth: AuthContext,
    invoice_id: int,
    form: dict[str, str] | None,
    *,
    error: str | None = None,
    status_code: int = 200,
) -> Response:
    found = _invoice_or_404(db, auth, invoice_id)
    return page(
        "client_invoices/cancel_form.html",
        status_code=status_code,
        headers=NO_STORE,
        **shell_context(db, auth, ACTIVE_CLIENTS),
        found=found,
        view=found.view,
        form=form or {"request_key": new_key()},
        manager=permissions.can_approve_client_correction(auth.user),
        error=error,
    )


@router.get("/{invoice_id}/credit-note/new")
def cancel_form(invoice_id: DbId, request: Request, db: Db, clock: Now, auth: Auth) -> Response:
    _read(db, request, auth, clock)
    return _cancel_page(db, auth, invoice_id, None)


@router.post("/{invoice_id}/credit-note")
def cancel(
    invoice_id: DbId, request: Request, db: Db, clock: Now, auth: Auth, posted: Posted
) -> Response:
    _write(db, request, auth, clock)
    form = {name: _text(posted, name) for name in ("reason", "request_key")}
    _invoice_or_404(db, auth, invoice_id)
    try:
        written = ci.request_credit_note(
            db, auth.user, invoice_id, reason=form["reason"], request_key=form["request_key"],
            now=clock(), ip=client_ip(request),
        )  # fmt: skip
        db.commit()
    except (ClientAccountError, DBAPIError) as exc:
        status, message = _status(db, exc)
        _fresh_key_if_stale(exc, form)
        return _cancel_page(db, auth, invoice_id, form, error=message, status_code=status)
    if not written.created:
        return RedirectResponse(f"/client-invoices/{invoice_id}?fait=deja", status_code=303)
    done = "attente" if written.row.needs_approval else "avoir"
    return RedirectResponse(f"/client-invoices/{invoice_id}?fait={done}", status_code=303)


# --- one invoice ------------------------------------------------------------------------------


@router.get("/{invoice_id}")
def invoice_show(
    invoice_id: DbId, request: Request, db: Db, clock: Now, auth: Auth, fait: Done = None
) -> Response:
    _read(db, request, auth, clock)
    found = _invoice_or_404(db, auth, invoice_id)
    return page(
        "client_invoices/invoice.html",
        headers=NO_STORE,
        **shell_context(db, auth, ACTIVE_CLIENTS),
        found=found,
        view=found.view,
        labels=STATUS_LABELS,
        today=clock().date(),
        notice=DONE_INVOICES.get(fait or ""),
    )


@router.get("/{invoice_id}/print")
def invoice_print(invoice_id: DbId, request: Request, db: Db, clock: Now, auth: Auth) -> Response:
    _read(db, request, auth, clock)
    found = _invoice_or_404(db, auth, invoice_id)
    view = found.view
    return page(
        "client_invoices/print.html",
        headers=NO_STORE,
        doc=view.invoice,
        invoice=view.invoice,
        lines=view.lines,
        note=None,
        block=ci.printed_block(view.invoice.agency_block),
        cancelled_by=view.credit_note,
    )

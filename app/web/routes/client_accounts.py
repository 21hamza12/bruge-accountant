"""The client account pages (phase G, slice G2): « Comptes clients », « Dettes sans nom », one
client's account, « Enregistrer un paiement », « Rembourser », « Annuler ce paiement »,
« Retirer ce choix » and « À approuver ».

They sit beside G1's « Clients » pages (same menu entry, links both ways): a client's own page
keeps its sales and its names; its account says what it owes. Manager and accountant only
(``permissions.can_record_client_payment``); staff get the 403 page and a ``permission_denied``
audit event; the approval itself is the manager's. The agency is the session's: a client or a
payment of another agency is a 404. CSRF on the router; reads count against
``CLIENT_READ_USER``, writes against ``CLIENT_WRITE_USER``. Every form carries a
``request_key``. Names and phones never go into a URL: the search is a POST. Pages are
``Cache-Control: no-store`` and show the P.B only, never the cost or the profit (decision 24).
Each page first lets ``client_links.sweep`` settle the sales still waiting to be matched.
"""

from __future__ import annotations

import secrets
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session
from starlette.datastructures import FormData
from starlette.responses import RedirectResponse, Response

from app import client_accounts as ca
from app import client_invoices as ci
from app import client_links, permissions
from app import client_openings as co
from app.auth import ratelimit
from app.client_accounts import (
    AccountConflict,
    AccountForbidden,
    AccountNotFound,
    ClientAccountError,
    StaleRequestKey,
)
from app.clock import Clock
from app.errors import RETRY_LATER
from app.models import PARTNER_PAYMENT_METHODS, Client
from app.web import sale_forms
from app.web.csrf import csrf_protect
from app.web.deps import AuthContext, client_ip, require_permission
from app.web.pages import page
from app.web.params import MAX_DB_ID, ClientId, DbId, parse_db_id
from app.web.sale_pages import Db, Now, Posted, throttle
from app.web.shell import ACTIVE_CLIENTS, shell_context

router = APIRouter(prefix="/client-accounts", dependencies=[Depends(csrf_protect)])

NO_STORE = {"Cache-Control": "no-store"}
MAX_FIELD = 600
MAX_PAGE = 100_000
require_accounts = require_permission(permissions.can_record_client_payment)
Auth = Annotated[AuthContext, Depends(require_accounts)]
PageNo = Annotated[int, Query(alias="page", ge=1, le=MAX_PAGE)]
DONE = {
    "paiement": "Paiement enregistré.",
    "deja": "Ce formulaire avait déjà été envoyé : rien de plus n'a été enregistré.",
    "rembourse": "Remboursement enregistré.",
    "attente": "Demande enregistrée : elle compte une fois approuvée par le gérant.",
    "annule": "Paiement annulé.",
    "retire": "Choix retiré : le paiement va maintenant aux ventes impayées les plus anciennes.",
    "decide": "Décision enregistrée.",
    "ouverture": "Solde d'ouverture enregistré : il compte dans le solde.",
    "ouv_attente": "Solde d'ouverture enregistré : il compte une fois approuvé par le gérant.",
    "ouv_annule": "Solde d'ouverture annulé.",
    "fusionne": (
        "Ce client a été fusionné avec celui-ci : saisissez le solde d'ouverture sur ce compte."
    ),
}
Done = Annotated[str | None, Query(alias="fait", max_length=16)]


def _text(posted: Posted, name: str) -> str:
    raw = posted.get(name)
    return raw[:MAX_FIELD] if isinstance(raw, str) else ""


def _read(db: Session, request: Request, auth: AuthContext, clock: Clock) -> None:
    throttle(db, request, auth, clock, write=False, limit=ratelimit.CLIENT_READ_USER)


def _write(db: Session, request: Request, auth: AuthContext, clock: Clock) -> None:
    throttle(db, request, auth, clock, write=True, limit=ratelimit.CLIENT_WRITE_USER)


def new_key() -> str:
    return secrets.token_urlsafe(24)


def _status(db: Session, exc: ClientAccountError | DBAPIError) -> tuple[int, str]:
    db.rollback()
    if isinstance(exc, DBAPIError):
        if client_links.lost_lock(exc):
            return 409, RETRY_LATER
        raise exc
    if isinstance(exc, AccountNotFound):
        raise HTTPException(status_code=404)
    if isinstance(exc, AccountForbidden):
        return 403, str(exc)
    return (409 if isinstance(exc, AccountConflict) else 400), str(exc)


def _go(client_id: int, done: str) -> Response:
    return RedirectResponse(f"/client-accounts/{client_id}?fait={done}", status_code=303)


def _account_or_404(db: Session, auth: AuthContext, client_id: int) -> ca.ClientAccount | Response:
    client = _client_or_404(db, auth, client_id)
    if client.merged_into_id is not None:
        return RedirectResponse(f"/client-accounts/{client.merged_into_id}", status_code=303)
    return ca.get_account(db, auth.user, client.id)


def _client_or_404(db: Session, auth: AuthContext, client_id: int) -> Client:
    try:
        return ca.get_client(db, auth.user, client_id)
    except AccountNotFound:
        raise HTTPException(status_code=404) from None


# --- the list ---------------------------------------------------------------------------------


def _list_page(
    db: Session, auth: AuthContext, clock: Clock, query: str = "", number: int = 1
) -> Response:
    waiting = client_links.sweep(db, auth.user.agency_id, clock())
    return page(
        "client_accounts/list.html",
        headers=NO_STORE,
        **shell_context(db, auth, ACTIVE_CLIENTS),
        found=ca.account_list(db, auth.user, query, number),
        query=query,
        today=clock().date(),
        waiting=waiting,
        approvals=len(ca.waiting_items(db, auth.user))
        + len(ci.waiting_requests(db, auth.user))
        + len(co.waiting_openings(db, auth.user)),
    )


@router.get("")
def account_list(request: Request, db: Db, clock: Now, auth: Auth, number: PageNo = 1) -> Response:
    _read(db, request, auth, clock)
    return _list_page(db, auth, clock, number=number)


@router.post("/search")
def account_search(request: Request, db: Db, clock: Now, auth: Auth, posted: Posted) -> Response:
    _read(db, request, auth, clock)
    number = parse_db_id(_text(posted, "page")) or 1
    return _list_page(db, auth, clock, _text(posted, "q")[:120], min(number, MAX_PAGE))


@router.get("/unnamed")
def unnamed(request: Request, db: Db, clock: Now, auth: Auth) -> Response:
    _read(db, request, auth, clock)
    waiting = client_links.sweep(db, auth.user.agency_id, clock())
    return page(
        "client_accounts/unnamed.html",
        headers=NO_STORE,
        **shell_context(db, auth, ACTIVE_CLIENTS),
        unnamed=ca.unnamed_debts(db, auth.user),
        payments=sale_forms.PAYMENT_NAME,
        waiting=waiting,
    )


def _waiting_page(
    db: Session,
    auth: AuthContext,
    *,
    notice: str | None = None,
    error: str | None = None,
    status_code: int = 200,
) -> Response:
    items = ca.waiting_items(db, auth.user, explain=True)
    notes = ci.waiting_requests(db, auth.user)
    openings = co.waiting_openings(db, auth.user)
    authors = {i.created_by_user_id for i in items} | {n.request.created_by_user_id for n in notes}
    authors |= {o.row.created_by_user_id for o in openings}
    return page(
        "client_accounts/waiting.html",
        status_code=status_code,
        headers=NO_STORE,
        **shell_context(db, auth, ACTIVE_CLIENTS),
        items=items,
        notes=notes,
        openings=openings,
        names=ca.user_names(db, auth.user.agency_id, authors),
        payments=sale_forms.PAYMENT_NAME,
        can_decide=permissions.can_approve_client_correction(auth.user),
        me=auth.user.id,
        key=new_key(),
        notice=notice,
        error=error,
    )


@router.get("/waiting")
def waiting(request: Request, db: Db, clock: Now, auth: Auth, fait: Done = None) -> Response:
    _read(db, request, auth, clock)
    return _waiting_page(db, auth, notice=DONE.get(fait or ""))


@router.post("/{kind}/{item_id}/decision")
def decide(
    kind: str, item_id: DbId, request: Request, db: Db, clock: Now, auth: Auth, posted: Posted
) -> Response:
    _write(db, request, auth, clock)
    if kind not in ("refunds", "cancellations"):
        raise HTTPException(status_code=404)
    try:
        ca.check_request_key(_text(posted, "request_key"))
        ca.decide(
            db, auth.user, decision=_text(posted, "decision"),
            refund_id=item_id if kind == "refunds" else None,
            cancellation_id=item_id if kind == "cancellations" else None,
            note=_text(posted, "note"), now=clock(), ip=client_ip(request),
        )  # fmt: skip
        db.commit()
    except (ClientAccountError, DBAPIError) as exc:
        status, message = _status(db, exc)
        return _waiting_page(db, auth, error=message, status_code=status)
    return RedirectResponse("/client-accounts/waiting?fait=decide", status_code=303)


# --- one account ------------------------------------------------------------------------------


def _account_page(
    db: Session,
    auth: AuthContext,
    clock: Clock,
    client_id: int,
    *,
    notice: str | None = None,
    error: str | None = None,
    status_code: int = 200,
    opening_form: dict[str, str] | None = None,
) -> Response:
    waiting = client_links.sweep(db, auth.user.agency_id, clock())
    acc = _account_or_404(db, auth, client_id)
    if isinstance(acc, Response):
        return acc
    ids = {p.row.received_by_user_id for p in acc.payments}
    ids |= {o.row.created_by_user_id for o in acc.openings}
    ids |= {c.row.created_by_user_id for p in acc.payments for c in p.cancellations}
    ids |= {r.row.created_by_user_id for r in acc.refunds}
    elsewhere = {c for s in acc.sales for c in s.given_elsewhere(acc.client.id)}
    invoices = ci.invoices_of(db, auth.user, acc)
    # a sale kept on this client by a live tick or a live invoice while another name or phone
    # is typed on it: « client changé sur la vente » (the sweep leaves a frozen link as it was)
    frozen = {i for p in acc.payments if p.counted for i in p.chosen}
    frozen |= {i for v in invoices if v.live for i in v.sale_ids}
    return page(
        "client_accounts/account.html",
        status_code=status_code,
        headers=NO_STORE,
        **shell_context(db, auth, ACTIVE_CLIENTS),
        acc=acc,
        names=ca.user_names(db, auth.user.agency_id, ids),
        elsewhere=ca.client_codes(db, auth.user.agency_id, elsewhere),
        invoices=invoices,
        changed={s.sale_id for s in acc.sales if s.client_changed and s.sale_id in frozen},
        labels=ci.STATUS_LABELS,
        methods=ca.METHOD_LABELS,
        payments=sale_forms.PAYMENT_NAME,
        newest=list(reversed(acc.sales)),
        today=clock().date(),
        waiting=waiting,
        notice=notice,
        error=error,
        key=new_key(),
        opening_form=opening_form or {"request_key": new_key()},
        opening_labels=co.STATE_LABELS,
        manager=permissions.can_approve_client_correction(auth.user),
        me=auth.user.id,
    )


@router.get("/{client_id}")
def account_show(
    client_id: ClientId, request: Request, db: Db, clock: Now, auth: Auth, fait: Done = None
) -> Response:
    _read(db, request, auth, clock)
    return _account_page(db, auth, clock, client_id, notice=DONE.get(fait or ""))


def _form_page(
    template: str,
    db: Session,
    auth: AuthContext,
    clock: Clock,
    client_id: int,
    form: dict[str, str] | None,
    *,
    chosen: set[int] | None = None,
    error: str | None = None,
    status_code: int = 200,
) -> Response:
    acc = _account_or_404(db, auth, client_id)
    if isinstance(acc, Response):
        return acc
    return page(
        template,
        status_code=status_code,
        headers=NO_STORE,
        **shell_context(db, auth, ACTIVE_CLIENTS),
        acc=acc,
        methods=[(m, ca.METHOD_LABELS[m]) for m in PARTNER_PAYMENT_METHODS],
        payments=sale_forms.PAYMENT_NAME,
        receivers=ca.receivers(db, auth.user.agency_id),
        form=form or {"request_key": new_key(), "received_by": str(auth.user.id)},
        chosen=chosen or set(),
        today=clock().date(),
        manager=permissions.can_approve_client_correction(auth.user),
        error=error,
    )


def _fresh_key_if_stale(exc: Exception, form: dict[str, str]) -> None:
    if isinstance(exc, StaleRequestKey):
        form["request_key"] = new_key()


def _chosen_ids(posted: FormData, limit: int) -> list[int]:
    """The sales ticked (``sale``), one more than ``limit`` at most so that the service says
    there are too many."""
    ids = [parse_db_id(v) for v in posted.getlist("sale")[: limit + 1]]
    return [i for i in ids if i is not None]


def _chosen(posted: FormData) -> list[int]:
    return _chosen_ids(posted, ca.MAX_CHOSEN)


@router.get("/{client_id}/payments/new")
def payment_new(client_id: ClientId, request: Request, db: Db, clock: Now, auth: Auth) -> Response:
    _read(db, request, auth, clock)
    return _form_page("client_accounts/payment_form.html", db, auth, clock, client_id, None)


@router.post("/{client_id}/payments")
def payment_add(
    client_id: ClientId, request: Request, db: Db, clock: Now, auth: Auth, posted: Posted
) -> Response:
    _write(db, request, auth, clock)
    fields = ("amount", "method", "paid_on", "reference", "received_by", "request_key")
    form = {name: _text(posted, name) for name in fields}
    chosen = _chosen(posted)
    try:
        written = ca.record_payment(
            db, auth.user, client_id, amount=form["amount"], method=form["method"],
            paid_on=form["paid_on"], reference=form["reference"],
            received_by_user_id=parse_db_id(form["received_by"]), chosen=chosen,
            request_key=form["request_key"], clock=clock, ip=client_ip(request),
        )  # fmt: skip
        db.commit()
    except (ClientAccountError, DBAPIError) as exc:
        status, message = _status(db, exc)
        _fresh_key_if_stale(exc, form)
        return _form_page(
            "client_accounts/payment_form.html", db, auth, clock, client_id, form,
            chosen=set(chosen), error=message, status_code=status,
        )  # fmt: skip
    return _go(client_id, "paiement" if written.created else "deja")


SaleChoice = Annotated[int | None, Query(alias="vente", ge=1, le=MAX_DB_ID)]


@router.get("/{client_id}/refunds/new")
def refund_new(
    client_id: ClientId, request: Request, db: Db, clock: Now, auth: Auth, sale: SaleChoice = None
) -> Response:
    _read(db, request, auth, clock)
    form = None
    if sale is not None:
        form = {"request_key": new_key(), "sale": str(sale)}
    return _form_page("client_accounts/refund_form.html", db, auth, clock, client_id, form)


@router.post("/{client_id}/refunds")
def refund_add(
    client_id: ClientId, request: Request, db: Db, clock: Now, auth: Auth, posted: Posted
) -> Response:
    _write(db, request, auth, clock)
    fields = (
        "amount", "method", "refunded_on", "reference", "reason", "sale", "request_key",
        "beyond_limit",
    )  # fmt: skip
    form = {name: _text(posted, name) for name in fields}
    try:
        written = ca.request_refund(
            db, auth.user, client_id, amount=form["amount"], method=form["method"],
            refunded_on=form["refunded_on"], reference=form["reference"], reason=form["reason"],
            sale_id=parse_db_id(form["sale"]), beyond_limit=form["beyond_limit"] == "1",
            request_key=form["request_key"], now=clock(), ip=client_ip(request),
        )  # fmt: skip
        db.commit()
    except (ClientAccountError, DBAPIError) as exc:
        status, message = _status(db, exc)
        _fresh_key_if_stale(exc, form)
        return _form_page(
            "client_accounts/refund_form.html", db, auth, clock, client_id, form, error=message,
            status_code=status,
        )  # fmt: skip
    if not written.created:
        return _go(client_id, "deja")
    return _go(client_id, "attente" if written.row.needs_approval else "rembourse")


def _payment_of(acc: ca.ClientAccount, payment_id: int) -> ca.Payment:
    found = next((p for p in acc.payments if p.row.id == payment_id), None)
    if found is None:
        raise HTTPException(status_code=404)
    return found


def _cancel_page(
    db: Session,
    auth: AuthContext,
    client_id: int,
    payment_id: int,
    form: dict[str, str] | None,
    *,
    error: str | None = None,
    status_code: int = 200,
) -> Response:
    acc = _account_or_404(db, auth, client_id)
    if isinstance(acc, Response):
        return acc
    return page(
        "client_accounts/cancel_form.html",
        status_code=status_code,
        headers=NO_STORE,
        **shell_context(db, auth, ACTIVE_CLIENTS),
        acc=acc,
        payment=_payment_of(acc, payment_id),
        owed_after=ca.cancellation_leaves_owing(acc, payment_id),
        methods=ca.METHOD_LABELS,
        form=form or {"request_key": new_key()},
        manager=permissions.can_approve_client_correction(auth.user),
        error=error,
    )


@router.get("/{client_id}/payments/{payment_id}/cancel")
def cancel_form(
    client_id: ClientId, payment_id: DbId, request: Request, db: Db, clock: Now, auth: Auth
) -> Response:
    _read(db, request, auth, clock)
    return _cancel_page(db, auth, client_id, payment_id, None)


@router.post("/{client_id}/payments/{payment_id}/cancel")
def cancel(
    client_id: ClientId,
    payment_id: DbId,
    request: Request,
    db: Db,
    clock: Now,
    auth: Auth,
    posted: Posted,
) -> Response:
    _write(db, request, auth, clock)
    form = {name: _text(posted, name) for name in ("reason", "request_key")}
    acc = _account_or_404(db, auth, client_id)
    if isinstance(acc, Response):
        return acc
    _payment_of(acc, payment_id)  # a payment of this account, else 404
    try:
        written = ca.request_cancellation(
            db, auth.user, payment_id, reason=form["reason"], request_key=form["request_key"],
            now=clock(), ip=client_ip(request),
        )  # fmt: skip
        db.commit()
    except (ClientAccountError, DBAPIError) as exc:
        status, message = _status(db, exc)
        _fresh_key_if_stale(exc, form)
        return _cancel_page(
            db, auth, client_id, payment_id, form, error=message, status_code=status
        )
    if not written.created:
        return _go(client_id, "deja")
    return _go(client_id, "attente" if written.row.needs_approval else "annule")


@router.post("/{client_id}/payments/{payment_id}/choices/{sale_id}/withdraw")
def withdraw(
    client_id: ClientId,
    payment_id: DbId,
    sale_id: DbId,
    request: Request,
    db: Db,
    clock: Now,
    auth: Auth,
    posted: Posted,
) -> Response:
    _write(db, request, auth, clock)
    acc = _account_or_404(db, auth, client_id)
    if isinstance(acc, Response):
        return acc
    _payment_of(acc, payment_id)
    try:
        ca.check_request_key(_text(posted, "request_key"))
        ca.withdraw_choice(db, auth.user, payment_id, sale_id, now=clock(), ip=client_ip(request))
        db.commit()
    except (ClientAccountError, DBAPIError) as exc:
        status, message = _status(db, exc)
        return _account_page(db, auth, clock, client_id, error=message, status_code=status)
    return _go(client_id, "retire")


# --- the opening balance (G6) ---------------------------------------------------------------


@router.post("/{client_id}/opening")
def opening_add(
    client_id: ClientId, request: Request, db: Db, clock: Now, auth: Auth, posted: Posted
) -> Response:
    _write(db, request, auth, clock)
    form = {name: _text(posted, name) for name in ("amount", "as_of", "note", "request_key")}
    confirmed = posted.get("confirm_sales") == "1"
    client = _client_or_404(db, auth, client_id)
    if client.merged_into_id is not None:  # point to the client kept, never write here
        return _go(client.merged_into_id, "fusionne")
    try:
        written = co.enter_opening(
            db, auth.user, client.id, amount=form["amount"], as_of=form["as_of"],
            note=form["note"], request_key=form["request_key"], confirmed=confirmed,
            clock=clock, ip=client_ip(request),
        )  # fmt: skip
        db.commit()
    except (ClientAccountError, DBAPIError) as exc:
        status, message = _status(db, exc)
        _fresh_key_if_stale(exc, form)
        if isinstance(exc, co.SalesBefore):
            form["overlap"] = "1"  # the form shows the confirmation tick
        return _account_page(
            db, auth, clock, client_id, error=message, status_code=status, opening_form=form
        )
    if not written.created:
        return _go(client_id, "deja")
    return _go(client_id, "ouv_attente" if written.row.needs_approval else "ouverture")


def _opening_client(db: Session, auth: AuthContext, client_id: int) -> int:
    """The active client whose account the path names (404 for another agency's)."""
    client = _client_or_404(db, auth, client_id)
    return client.merged_into_id or client.id


@router.post("/{client_id}/opening/{opening_id}/decision")
def opening_decide(
    client_id: ClientId,
    opening_id: DbId,
    request: Request,
    db: Db,
    clock: Now,
    auth: Auth,
    posted: Posted,
) -> Response:
    _write(db, request, auth, clock)
    owner = _opening_client(db, auth, client_id)
    back = _text(posted, "back") == "waiting"
    try:
        ca.check_request_key(_text(posted, "request_key"))
        co.decide_opening(
            db, auth.user, opening_id, decision=_text(posted, "decision"),
            note=_text(posted, "note"), client_id=owner, clock=clock, ip=client_ip(request),
        )  # fmt: skip
        db.commit()
    except (ClientAccountError, DBAPIError) as exc:
        status, message = _status(db, exc)
        if back:
            return _waiting_page(db, auth, error=message, status_code=status)
        return _account_page(db, auth, clock, owner, error=message, status_code=status)
    if back:
        return RedirectResponse("/client-accounts/waiting?fait=decide", status_code=303)
    return _go(owner, "decide")


@router.post("/{client_id}/opening/{opening_id}/cancel")
def opening_cancel(
    client_id: ClientId,
    opening_id: DbId,
    request: Request,
    db: Db,
    clock: Now,
    auth: Auth,
    posted: Posted,
) -> Response:
    _write(db, request, auth, clock)
    owner = _opening_client(db, auth, client_id)
    try:
        ca.check_request_key(_text(posted, "request_key"))
        co.cancel_opening(
            db, auth.user, opening_id, reason=_text(posted, "reason"), client_id=owner,
            clock=clock, ip=client_ip(request),
        )  # fmt: skip
        db.commit()
    except (ClientAccountError, DBAPIError) as exc:
        status, message = _status(db, exc)
        return _account_page(db, auth, clock, owner, error=message, status_code=status)
    return _go(owner, "ouv_annule")

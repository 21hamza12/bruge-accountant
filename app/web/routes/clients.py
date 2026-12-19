"""The client pages (phase G, slice G1): « Clients », one client, « Ventes sans client » with
« Rattacher », « Modifier », and « Fusionner » (choose the other client, then confirm).

Manager and accountant only (``permissions.can_manage_clients``); staff get the 403 page and a
``permission_denied`` audit event. The agency is the session's: a client or a sale of another
agency is a 404, like one that does not exist. CSRF on the router; reads count against
``CLIENT_READ_USER``, writes against ``CLIENT_WRITE_USER``.

Names and phones never go into a URL: every search is a POST, and so are its next pages; links
carry ids only. Pages are ``Cache-Control: no-store`` and show the P.B, never the cost or the
profit.

Each listing first lets ``client_links.sweep`` settle the sales that wait for a client (the ones
stored before phase G, the ones changed elsewhere), a few batches per view; when some are left the
page says so.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session
from starlette.responses import RedirectResponse, Response

from app import client_accounts, client_invoices, client_links, clients, partner_book, permissions
from app.auth import ratelimit
from app.clients import ClientConflict, ClientError, ClientForbidden, ClientNotFound
from app.clock import Clock
from app.errors import RETRY_LATER
from app.models import Client
from app.web import sale_forms
from app.web.csrf import csrf_protect
from app.web.deps import AuthContext, client_ip, require_permission
from app.web.pages import page
from app.web.params import ClientId, DbId, parse_db_id
from app.web.sale_pages import Db, Now, Posted, throttle
from app.web.shell import ACTIVE_CLIENTS, shell_context

router = APIRouter(prefix="/clients", dependencies=[Depends(csrf_protect)])

NO_STORE = {"Cache-Control": "no-store"}
MAX_FIELD = 200  # characters kept of any posted text (the service checks the real limits)
MAX_PAGE = 100_000

require_clients = require_permission(permissions.can_manage_clients)
Auth = Annotated[AuthContext, Depends(require_clients)]
PageNo = Annotated[int, Query(alias="page", ge=1, le=MAX_PAGE)]

# What a page says after a write (``?fait=...``): a fixed word in the URL, never data.
DONE = {
    "rattachee": "Vente rattachée.",
    "groupe": "Ventes rattachées.",
    "partiel": "Ventes rattachées ; certaines avaient changé entre-temps et restent à vérifier.",
    "modifie": "Client enregistré.",
    "fusion": "Clients fusionnés.",
    "fusionne": "Le client demandé a été fusionné avec celui-ci.",
    "oublie": "Nom oublié. Les ventes qu'il avait rattachées toutes seules attendent une "
    "vérification dans « Ventes sans client ».",
    "verifier": "Vente remise à vérifier : elle attend dans « Ventes sans client ».",
    "cree": "Client créé. Pour ce qu'il devait avant l'application, ouvrez son compte et "
    "saisissez son solde d'ouverture.",
    "existe": "Ce client existe déjà : le voici. Aucun autre client n'a été créé.",
    "existe_tel": "Ce client existe déjà : le voici. Aucun autre client n'a été créé. Il n'a pas "
    "de téléphone : le numéro saisi n'a pas été enregistré ; ajoutez-le avec « Modifier » s'il "
    "est le sien.",
}
Done = Annotated[str | None, Query(alias="fait", max_length=16)]


def _text(posted: Posted, name: str) -> str:
    raw = posted.get(name)
    return raw[:MAX_FIELD] if isinstance(raw, str) else ""


def _read(db: Session, request: Request, auth: AuthContext, clock: Clock) -> None:
    throttle(db, request, auth, clock, write=False, limit=ratelimit.CLIENT_READ_USER)


def _write(db: Session, request: Request, auth: AuthContext, clock: Clock) -> None:
    throttle(db, request, auth, clock, write=True, limit=ratelimit.CLIENT_WRITE_USER)


def _sweep(db: Session, auth: AuthContext, clock: Clock) -> int:
    return client_links.sweep(db, auth.user.agency_id, clock())


def _problem(db: Session, exc: ClientError | DBAPIError) -> tuple[int, str]:
    """The status and the French message of a refused write, after a rollback. A 404 is raised;
    so is any database error that is not a lock conflict."""
    db.rollback()
    if isinstance(exc, DBAPIError):
        if client_links.lost_lock(exc):  # a deadlock, or the short lock_timeout expired
            return 409, RETRY_LATER
        raise exc
    if isinstance(exc, ClientNotFound):
        raise HTTPException(status_code=404)
    if isinstance(exc, ClientForbidden):
        return 403, str(exc)
    return (409 if isinstance(exc, ClientConflict) else 400), str(exc)


def _go(client_id: int, done: str) -> Response:
    return RedirectResponse(f"/clients/{client_id}?fait={done}", status_code=303)


def _client_or_404(db: Session, auth: AuthContext, client_id: int) -> Client:
    try:
        return clients.get_client(db, auth.user, client_id)
    except ClientNotFound:
        raise HTTPException(status_code=404) from None


# --- the list ---------------------------------------------------------------------------------


def _list_page(
    db: Session,
    auth: AuthContext,
    clock: Clock,
    query: str = "",
    number: int = 1,
    *,
    form: dict[str, str] | None = None,
    error: str | None = None,
    status_code: int = 200,
) -> Response:
    waiting = _sweep(db, auth, clock)
    return page(
        "clients/list.html",
        status_code=status_code,
        headers=NO_STORE,
        **shell_context(db, auth, ACTIVE_CLIENTS),
        found=clients.list_clients(db, auth.user, query, number),
        query=query,
        unattached=clients.unattached_count(db, auth.user),
        waiting=waiting,
        form=form or {"name": "", "phone": ""},
        request_key=partner_book.new_request_key(),
        error=error,
    )


@router.get("")
def client_list(request: Request, db: Db, clock: Now, auth: Auth, number: PageNo = 1) -> Response:
    _read(db, request, auth, clock)
    return _list_page(db, auth, clock, number=number)


@router.post("/search")
def client_search(request: Request, db: Db, clock: Now, auth: Auth, posted: Posted) -> Response:
    _read(db, request, auth, clock)
    number = parse_db_id(posted.get("page")) or 1
    return _list_page(db, auth, clock, _text(posted, "q").strip(), min(number, MAX_PAGE))


@router.post("/new")
def new_client(request: Request, db: Db, clock: Now, auth: Auth, posted: Posted) -> Response:
    """« Nouveau client » (G6): a client with no sale yet, for an opening balance; the client
    with the same identity when one exists."""
    _write(db, request, auth, clock)
    form = {name: _text(posted, name) for name in ("name", "phone")}
    try:
        made = clients.create_client(
            db, auth.user, name=form["name"], phone=form["phone"],
            request_key=_text(posted, "request_key"), now=clock(), ip=client_ip(request),
        )  # fmt: skip
        db.commit()
    except (ClientError, DBAPIError) as exc:
        status, message = _problem(db, exc)
        return _list_page(db, auth, clock, form=form, error=message, status_code=status)
    if made.created:
        return _go(made.client.id, "cree")
    return _go(made.client.id, "existe_tel" if made.phone_dropped else "existe")


# --- sales without a client (before /{client_id}) ---------------------------------------------


def _unattached_page(
    db: Session,
    auth: AuthContext,
    clock: Clock,
    number: int = 1,
    *,
    notice: str | None = None,
    error: str | None = None,
    status_code: int = 200,
) -> Response:
    waiting = _sweep(db, auth, clock)
    found, total = clients.unattached_groups(db, auth.user, number)
    shown = [line.sale_id for group in found.groups for line in group.lines]
    return page(
        "clients/unattached.html",
        status_code=status_code,
        headers=NO_STORE,
        **shell_context(db, auth, ACTIVE_CLIENTS),
        found=found,
        total=total,
        money=client_accounts.money_on_sales(db, auth.user.agency_id, shown),
        payments=sale_forms.PAYMENT_NAME,
        waiting=waiting,
        notice=notice,
        error=error,
    )


@router.get("/unattached")
def unattached(
    request: Request, db: Db, clock: Now, auth: Auth, number: PageNo = 1, fait: Done = None
) -> Response:
    _read(db, request, auth, clock)
    return _unattached_page(db, auth, clock, number, notice=DONE.get(fait or ""))


def _seen_sales(posted: Posted) -> list[tuple[int, int]]:
    """The ``sale`` fields of a group form: ``<sale id>:<version>``, ids only."""
    found: list[tuple[int, int]] = []
    for raw in posted.getlist("sale")[: clients.MAX_BULK]:
        sale_id, _, version = raw.partition(":") if isinstance(raw, str) else ("", "", "")
        a, b = parse_db_id(sale_id), parse_db_id(version)
        if a is not None and b is not None:
            found.append((a, b))
    return found


@router.post("/unattached/attach")
def attach_group(request: Request, db: Db, clock: Now, auth: Auth, posted: Posted) -> Response:
    """Confirm one group of « Ventes sans client » for its suggested client."""
    _write(db, request, auth, clock)
    client_id = parse_db_id(posted.get("client_id")) or 0
    try:
        done, skipped = clients.attach_sales(
            db, auth.user, client_id, _seen_sales(posted),
            status=_text(posted, "status"), remember=posted.get("remember") == "1",
            now=clock(), ip=client_ip(request),
        )  # fmt: skip
        db.commit()
    except (ClientError, DBAPIError) as exc:
        status, message = _problem(db, exc)
        return _unattached_page(db, auth, clock, error=message, status_code=status)
    del done
    return RedirectResponse(
        f"/clients/unattached?fait={'partiel' if skipped else 'groupe'}", status_code=303
    )


def _attach_page(
    db: Session,
    auth: AuthContext,
    sale_id: int,
    *,
    query: str = "",
    form: dict[str, str] | None = None,
    error: str | None = None,
    status_code: int = 200,
) -> Response:
    try:
        line = clients.sale_line(db, auth.user, sale_id)
    except ClientNotFound:
        raise HTTPException(status_code=404) from None
    if query:
        choices = clients.list_clients(db, auth.user, query, size=clients.MAX_CHOICES).rows
    else:
        choices = clients.suggestions(db, auth.user, line)
    reserved = client_links.reserved_phones(db, auth.user.agency_id)
    typed = client_links.identity(line.clt, line.ap, reserved)
    return page(
        "clients/attach.html",
        status_code=status_code,
        headers=NO_STORE,
        **shell_context(db, auth, ACTIVE_CLIENTS),
        line=line,
        money=client_accounts.money_on_sales(db, auth.user.agency_id, [line.sale_id]),
        choices=choices,
        query=query,
        payments=sale_forms.PAYMENT_NAME,
        typed=typed,
        form=form or {"name": "" if typed.placeholder else typed.name, "phone": typed.phone or ""},
        request_key=partner_book.new_request_key(),
        error=error,
    )


@router.get("/sales/{sale_id}/attach")
def attach_form(sale_id: DbId, request: Request, db: Db, clock: Now, auth: Auth) -> Response:
    _read(db, request, auth, clock)
    client_links.link_after_save(db, auth.user.agency_id, sale_id, clock())
    return _attach_page(db, auth, sale_id)


@router.post("/sales/{sale_id}/search")
def attach_search(
    sale_id: DbId, request: Request, db: Db, clock: Now, auth: Auth, posted: Posted
) -> Response:
    _read(db, request, auth, clock)
    return _attach_page(db, auth, sale_id, query=_text(posted, "q").strip())


@router.post("/sales/{sale_id}/attach")
def attach(
    sale_id: DbId, request: Request, db: Db, clock: Now, auth: Auth, posted: Posted
) -> Response:
    """To the client ``client_id`` when the form names one, else to a new one."""
    _write(db, request, auth, clock)
    seen_version = parse_db_id(posted.get("version"))
    seen_client = parse_db_id(posted.get("from_client"))
    form = {name: _text(posted, name) for name in ("name", "phone")}
    existing = "client_id" in posted
    take = [t for t in ("phone", "name") if posted.get(f"take_{t}") == "1"]
    try:
        if existing:
            client = clients.attach_sale(
                db, auth.user, sale_id, parse_db_id(posted.get("client_id")) or 0,
                seen_version=seen_version, seen_client=seen_client,
                now=clock(), ip=client_ip(request), take=take,
            )  # fmt: skip
        else:
            client = clients.attach_sale_to_new(
                db, auth.user, sale_id, name=form["name"], phone=form["phone"],
                request_key=_text(posted, "request_key"),
                seen_version=seen_version, seen_client=seen_client,
                now=clock(), ip=client_ip(request),
            )  # fmt: skip
        db.commit()
    except (ClientError, DBAPIError) as exc:
        status, message = _problem(db, exc)
        return _attach_page(
            db, auth, sale_id, form=None if existing else form, error=message, status_code=status
        )
    return _go(client.id, "rattachee")


@router.post("/sales/{sale_id}/detach")
def detach(
    sale_id: DbId, request: Request, db: Db, clock: Now, auth: Auth, posted: Posted
) -> Response:
    """« Remettre à vérifier »: the sale leaves its client and waits for a person."""
    _write(db, request, auth, clock)
    seen_client = parse_db_id(posted.get("from_client"))
    try:
        former = clients.detach_sale(
            db, auth.user, sale_id, seen_version=parse_db_id(posted.get("version")),
            seen_client=seen_client, now=clock(), ip=client_ip(request),
        )  # fmt: skip
        db.commit()
    except (ClientError, DBAPIError) as exc:
        status, message = _problem(db, exc)
        if seen_client is None:
            return _unattached_page(db, auth, clock, error=message, status_code=status)
        return _detail_page(db, auth, clock, seen_client, error=message, status_code=status)
    return _go(former, "verifier")


# --- one client -------------------------------------------------------------------------------


def _detail_page(
    db: Session,
    auth: AuthContext,
    clock: Clock,
    client_id: int,
    number: int = 1,
    *,
    notice: str | None = None,
    error: str | None = None,
    status_code: int = 200,
) -> Response:
    waiting = _sweep(db, auth, clock)
    client = _client_or_404(db, auth, client_id)
    if client.merged_into_id is not None:  # an old link, an old paper: the client kept
        return _go(client.merged_into_id, "fusionne")
    found = clients.client_sales(db, auth.user, client.id, number)
    return page(
        "clients/detail.html",
        status_code=status_code,
        headers=NO_STORE,
        **shell_context(db, auth, ACTIVE_CLIENTS),
        client=client,
        found=found,
        frozen=client_accounts.frozen_sales(
            db, auth.user.agency_id, [line.sale_id for line in found.rows]
        ),
        money=client_accounts.money_on_sales(
            db, auth.user.agency_id, [line.sale_id for line in found.rows]
        ),
        invoiced=client_invoices.invoiced_sales(
            db, auth.user.agency_id, [line.sale_id for line in found.rows]
        ),
        merged=clients.merged_into(db, auth.user, client.id),
        names=clients.remembered_names(db, auth.user, client.id),
        waiting_from=clients.waiting_from(db, auth.user, client.id),
        payments=sale_forms.PAYMENT_NAME,
        waiting=waiting,
        notice=notice,
        error=error,
    )


@router.get("/{client_id}")
def client_show(
    client_id: ClientId,
    request: Request,
    db: Db,
    clock: Now,
    auth: Auth,
    number: PageNo = 1,
    fait: Done = None,
) -> Response:
    _read(db, request, auth, clock)
    return _detail_page(db, auth, clock, client_id, number, notice=DONE.get(fait or ""))


@router.post("/{client_id}/names/{alias_id}/forget")
def forget(
    client_id: ClientId, alias_id: DbId, request: Request, db: Db, clock: Now, auth: Auth
) -> Response:
    """« Oublier » a remembered name of the client."""
    _write(db, request, auth, clock)
    try:
        clients.forget_name(db, auth.user, client_id, alias_id, now=clock(), ip=client_ip(request))
        db.commit()
    except (ClientError, DBAPIError) as exc:
        status, message = _problem(db, exc)
        return _detail_page(db, auth, clock, client_id, error=message, status_code=status)
    return _go(client_id, "oublie")


def _edit_page(
    db: Session,
    auth: AuthContext,
    client_id: int,
    *,
    form: dict[str, str] | None = None,
    error: str | None = None,
    status_code: int = 200,
) -> Response:
    client = _client_or_404(db, auth, client_id)
    if client.merged_into_id is not None:
        return _go(client.merged_into_id, "fusionne")
    return page(
        "clients/edit.html",
        status_code=status_code,
        headers=NO_STORE,
        **shell_context(db, auth, ACTIVE_CLIENTS),
        client=client,
        form=form or {"name": client.name, "phone": client.phone or ""},
        error=error,
    )


@router.get("/{client_id}/edit")
def edit_form(client_id: ClientId, request: Request, db: Db, clock: Now, auth: Auth) -> Response:
    _read(db, request, auth, clock)
    return _edit_page(db, auth, client_id)


@router.post("/{client_id}/edit")
def edit(
    client_id: ClientId, request: Request, db: Db, clock: Now, auth: Auth, posted: Posted
) -> Response:
    _write(db, request, auth, clock)
    form = {name: _text(posted, name) for name in ("name", "phone")}
    try:
        clients.edit_client(
            db, auth.user, client_id, name=form["name"], phone=form["phone"],
            now=clock(), ip=client_ip(request),
        )  # fmt: skip
        db.commit()
    except (ClientError, DBAPIError) as exc:
        status, message = _problem(db, exc)
        return _edit_page(db, auth, client_id, form=form, error=message, status_code=status)
    return _go(client_id, "modifie")


# --- merging ----------------------------------------------------------------------------------


def _merge_choice(db: Session, auth: AuthContext, client_id: int, query: str = "") -> Response:
    client = _client_or_404(db, auth, client_id)
    if client.merged_into_id is not None:
        return _go(client.merged_into_id, "fusionne")
    rows = (
        clients.list_clients(db, auth.user, query, size=clients.MAX_CHOICES + 1).rows
        if query
        else ()
    )
    return page(
        "clients/merge.html",
        headers=NO_STORE,
        **shell_context(db, auth, ACTIVE_CLIENTS),
        client=client,
        query=query,
        choices=[row for row in rows if row.client.id != client.id],
    )


def _merge_confirm(
    db: Session,
    auth: AuthContext,
    client_id: int,
    other_id: int,
    *,
    error: str | None = None,
    status_code: int = 200,
) -> Response:
    _client_or_404(db, auth, client_id)
    _client_or_404(db, auth, other_id)
    if client_id == other_id:
        raise HTTPException(status_code=404)
    pair = [clients.client_row(db, auth.user, i) for i in (client_id, other_id)]
    for row in pair:
        if row.client.merged_into_id is not None:
            return _go(row.client.merged_into_id, "fusionne")
    return page(
        "clients/merge_confirm.html",
        status_code=status_code,
        headers=NO_STORE,
        **shell_context(db, auth, ACTIVE_CLIENTS),
        client=pair[0].client,
        other=pair[1].client,
        pair=pair,
        error=error,
    )


@router.get("/{client_id}/merge")
def merge_form(client_id: ClientId, request: Request, db: Db, clock: Now, auth: Auth) -> Response:
    _read(db, request, auth, clock)
    return _merge_choice(db, auth, client_id)


@router.post("/{client_id}/merge")
def merge_search(
    client_id: ClientId, request: Request, db: Db, clock: Now, auth: Auth, posted: Posted
) -> Response:
    """Look for the other client. Nothing is merged here."""
    _read(db, request, auth, clock)
    return _merge_choice(db, auth, client_id, _text(posted, "q").strip())


@router.get("/{client_id}/merge/{other_id}")
def merge_confirm(
    client_id: ClientId, other_id: ClientId, request: Request, db: Db, clock: Now, auth: Auth
) -> Response:
    _read(db, request, auth, clock)
    return _merge_confirm(db, auth, client_id, other_id)


@router.post("/{client_id}/merge/{other_id}")
def merge(
    client_id: ClientId,
    other_id: ClientId,
    request: Request,
    db: Db,
    clock: Now,
    auth: Auth,
    posted: Posted,
) -> Response:
    _write(db, request, auth, clock)
    keep = parse_db_id(posted.get("keep"))
    if keep not in (client_id, other_id):
        return _merge_confirm(
            db, auth, client_id, other_id, error="Choisissez le client à garder.", status_code=400
        )
    gone = other_id if keep == client_id else client_id
    try:
        kept = clients.merge_clients(
            db, auth.user, keep_id=keep, merge_id=gone, now=clock(), ip=client_ip(request)
        )
        db.commit()
    except (ClientError, DBAPIError) as exc:
        status, message = _problem(db, exc)
        return _merge_confirm(db, auth, client_id, other_id, error=message, status_code=status)
    return _go(kept.id, "fusion")


__all__ = ["router"]

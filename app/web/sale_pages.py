"""What the sale routes share: how a service error becomes a page, the rate limits, and the page
builders (form, read-back, sale with its history, void confirmation, day list).

``app/web/routes/sale_entry.py`` (new, preview, create, edit) and ``app/web/routes/sales.py``
(list, detail, void) only parse the request, call the service in ``app/sales.py`` and hand the
result to one of the builders here. Every page shows names and money: ``Cache-Control: no-store``.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Annotated

from fastapi import Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.orm import Session
from starlette.datastructures import FormData
from starlette.responses import RedirectResponse, Response

from app import (
    audit,
    cancel_after_close,
    client_links,
    days,
    direct_label,
    partners,
    permissions,
    reasons,
    sales,
)
from app.ai import budget as ai_budget
from app.auth import ratelimit
from app.clock import Clock
from app.errors import UserError
from app.formatting import date_fr
from app.models import DAY_CLOSED, PAX_TYPES, SALE_VOIDED, TICKET_TYPES, Partner, SaleVersion, User
from app.parsing.pnr import MAX_TEXT_BYTES
from app.repository import sign_owners
from app.sales import (
    DuplicateTicket,
    FieldError,
    InvalidReason,
    InvalidSale,
    SaleForbidden,
    SaleNotFound,
    SaleView,
    SaleVoided,
    StaleSale,
    ValidatedSale,
)
from app.sales_rules import MAX_TICKETS_PER_SALE, TicketLine, latest_issue_date, ticket_number
from app.web import sale_forms
from app.web.deps import (
    AuthContext,
    client_ip,
    get_clock,
    get_session,
    require_permission,
)
from app.web.pages import page
from app.web.params import parse_db_id
from app.web.sale_forms import SaleForm
from app.web.shell import ACTIVE_SALE_NEW, ACTIVE_SALES, shell_context

NO_STORE = {"Cache-Control": "no-store"}
require_sales_user = require_permission(permissions.can_use_sales_screens)


async def posted_fields(request: Request) -> FormData:
    """The posted form. ``csrf_protect`` has read it already (the parse is cached on the request),
    so this costs nothing; reading it here keeps every value optional: a missing field is a French
    message, never a 422."""
    return await request.form()


Posted = Annotated[FormData, Depends(posted_fields)]
Db = Annotated[Session, Depends(get_session)]
Now = Annotated[Clock, Depends(get_clock)]
Auth = Annotated[AuthContext, Depends(require_sales_user)]


# --- what went wrong, as a page ---------------------------------------------------------------


@dataclass
class Failure:
    status: int
    message: str = ""
    errors: dict[str, str] = field(default_factory=dict)
    duplicate: DuplicateTicket | None = None


def failure_for(exc: UserError, rows: Sequence[int] = ()) -> Failure:
    """A mistake of the user (or a refusal, or a race lost) as the status, message and per-field
    errors to show; ``rows`` maps the service's ticket index to the form row. A sale that is not
    the actor's is not a mistake: it is a 404."""
    if isinstance(exc, SaleNotFound):
        raise HTTPException(status_code=404)
    if isinstance(exc, InvalidSale):
        return Failure(400, errors=sale_forms.error_map(exc.errors, rows))
    if isinstance(exc, DuplicateTicket):
        return Failure(409, duplicate_message(exc), duplicate=exc)
    if isinstance(exc, SaleForbidden):
        return Failure(403, str(exc))
    if isinstance(exc, days.DayClosed | StaleSale | SaleVoided):
        return Failure(409, str(exc))
    if isinstance(exc, InvalidReason):
        return Failure(400, errors={"reason": str(exc)})
    return Failure(400, str(exc))


def duplicate_message(duplicate: DuplicateTicket) -> str:
    """What the user is told about a ticket already sold. Only when the actor may see that sale
    is there a sale to point at; otherwise nothing but the fact (no agent, client or amount)."""
    if duplicate.sale_id is None:
        return f"Ce billet est déjà enregistré par un autre agent ({duplicate.doc_number})."
    return f"Ce billet est déjà enregistré dans une autre vente ({duplicate.doc_number})."


def stale_or_garbled(form: SaleForm, view: SaleView) -> Failure | None:
    """The form was built on another version of the sale than the one stored now, or carries no
    usable version at all (a missing version is never skipped: it is refused like a garbled one)."""
    version = sale_forms.parse_version(form.version_no)
    if version is None:
        return Failure(400, sale_forms.BAD_VERSION)
    if version != view.version_no:
        return Failure(409, sales.STALE)
    return None


def reason_needed(user: User, sale_day: date, today: date) -> bool:
    """An edit needs a reason from manager and accountant, and from staff for a sale of an
    earlier day (today's own sale is edited without one)."""
    return permissions.can_edit_any_entry(user) or sale_day != today


def reason_problem(user: User, raw: str, sale_day: date, today: date) -> FieldError | None:
    """The reason of an edit: required when ``reason_needed``, optional (but valid when given)
    for staff editing their own sale of today."""
    try:
        if reason_needed(user, sale_day, today):
            reasons.required_reason(raw)
        else:
            reasons.clean_reason(raw)
    except reasons.ReasonError as exc:
        return FieldError("reason", str(exc))
    return None


def screenshot_available(db: Session, user: User) -> bool:
    """The screenshot button exists: the app has a client (a key, AI not switched off: see
    ``create_app``) and the agency has not been switched off with ``ai-budget --disable``. With no
    client this costs no query."""
    return bool(db.info.get("ai_client")) and ai_budget.agency_enabled(db, user.agency_id)


# --- rate limits ------------------------------------------------------------------------------


def _too_many(
    db: Session,
    request: Request,
    auth: AuthContext,
    clock: Clock,
    limit: ratelimit.Limit,
    decision: ratelimit.RateDecision,
) -> HTTPException:
    """The 429. Only the first refusal of a window is a database row."""
    ip = client_ip(request)
    details = {"scope": limit.name}
    if decision.first_rejection:
        audit.record_and_commit(
            db,
            audit.RATE_LIMITED,
            agency_id=auth.user.agency_id,
            actor_user_id=auth.user.id,
            ip=ip,
            details=details,
            now=clock(),
        )
    else:
        audit.log_only(
            audit.RATE_LIMITED,
            agency_id=auth.user.agency_id,
            actor_user_id=auth.user.id,
            ip=ip,
            details=details,
        )
    return HTTPException(status_code=429, headers={"Retry-After": str(decision.retry_after)})


def throttle(
    db: Session,
    request: Request,
    auth: AuthContext,
    clock: Clock,
    *,
    write: bool,
    limit: ratelimit.Limit | None = None,
) -> None:
    """Count this request against the user's budget (committed at once, so a failing request still
    counts) and raise the 429 when it is spent: ``SALE_WRITE_USER`` for a save, edit or void,
    the looser ``SALE_PREVIEW_USER`` for a read-back. The limit is read at call time."""
    if limit is None:
        limit = ratelimit.SALE_WRITE_USER if write else ratelimit.SALE_PREVIEW_USER
    decision = ratelimit.hit(db, limit, str(auth.user.id), clock())
    db.commit()
    if not decision.allowed:
        raise _too_many(db, request, auth, clock, limit, decision)


# --- lookups ----------------------------------------------------------------------------------


def get_sale(db: Session, auth: AuthContext, sale_id: int) -> SaleView:
    """The sale as the actor may see it, else a 404 (it does not exist, is another agency's, or is
    another sign's for staff)."""
    view = sales.get_sale_for(db, auth.user, sale_id)
    if view is None:
        raise HTTPException(status_code=404)
    return view


def go_to(sale_id: int) -> Response:
    return RedirectResponse(f"/sales/{sale_id}", status_code=303)


def _partner_options(db: Session, agency_id: int, today: date, keep: int | None) -> list[Partner]:
    """The partners a sale can name: the active ones, plus the one this sale already has."""
    return [
        row.partner
        for row in partners.list_partners(db, agency_id, today=today)
        if row.partner.is_active or row.partner.id == keep
    ]


def sign_choice(db: Session, user: User) -> tuple[str, list[str]]:
    """How the form asks for the sign: ``free`` (manager, accountant: any sign, with the known ones
    suggested), ``select`` (staff with several), ``fixed`` (staff with one), ``none``."""
    own = sales.visible_signs(db, user)
    if own is None:
        return "free", sorted(sign_owners(db, user.agency_id))
    if not own:
        return "none", []
    return ("fixed" if len(own) == 1 else "select"), own


def _payment(method: str) -> str:
    return sale_forms.PAYMENT_NAME.get(method, method)


def _duplicate_rows(form: SaleForm, duplicate: DuplicateTicket) -> list[int]:
    """The form rows whose ticket number (as the service reads it) is the one already sold."""
    found: list[int] = []
    for index, row in enumerate(form.tickets):
        number, _ = ticket_number(row.doc_number, row.airline.strip().upper())
        if number == duplicate.doc_number:
            found.append(index)
    return found


# --- the agency question of a sale that came from pasted text ---------------------------------


@dataclass(frozen=True)
class AgencyAsk:
    """What the agent is asked about the agency of a pasted booking. ``kind``: ``direct`` (read as
    the agency's direct-sale label), ``partner`` (read as a partner), ``suggest`` (a close name: a
    suggestion only) or ``none`` (nothing recognised). ``exact`` is false for anything but an
    exact match: the block then has the warning style and says why (``reason``)."""

    text: str
    kind: str
    partner_name: str
    fee: Decimal | None
    exact: bool
    reason: str


def _reason(match: str, text: str) -> str:
    if match == "prefix":
        return f"déduit de « {text} »"
    if match == "packed":
        return "nom proche (espaces ou tirets différents)"
    if match == "fp":
        return "déduit de l'indication de paiement"
    if match == "close":
        return "nom proche : ce n'est qu'une suggestion"
    return ""


def agency_ask(db: Session, agency_id: int, today: date, form: SaleForm) -> AgencyAsk:
    """The question block of ``form`` (a form from pasted text). The partner is looked up in the
    agency (an id of another agency finds nothing); the posted values only decide what is asked."""
    text, match, proposed = form.ag_text.strip(), form.ag_match, form.ag_proposed
    exact = match == "exact"
    if proposed == sale_forms.DIRECT:
        return AgencyAsk(text, "direct", "", None, exact, _reason(match, text))
    partner = None
    proposed_id = parse_db_id(proposed)
    if proposed_id is not None:
        partner = partners.get_partner(db, agency_id, proposed_id)
        if partner is not None and not partner.is_active:
            partner = None
    if partner is None:
        return AgencyAsk(text, "none", "", None, False, "")
    fee = partners.fee_on(db, agency_id, partner.id, today)
    kind = "suggest" if match == "close" else "partner"
    return AgencyAsk(
        text, kind, partner.name, fee.fee if fee else None, exact, _reason(match, text)
    )


def _answer_text(form: SaleForm, result: ValidatedSale, label: str) -> str:
    if form.ag_answer == sale_forms.ANSWER_YES:
        return "Oui, c'est bien cette agence."
    if form.ag_answer == sale_forms.ANSWER_DIRECT:
        return f"Vente directe {label}."
    return f"Autre partenaire choisi : {result.ag_label}."


# --- page builders ----------------------------------------------------------------------------


def form_page(
    db: Session,
    auth: AuthContext,
    clock: Clock,
    form: SaleForm,
    *,
    sale: SaleView | None = None,
    failure: Failure | None = None,
    problems: Sequence[FieldError] = (),
    rows: Sequence[int] = (),
    status_code: int = 200,
    paste_error: str = "",
    screenshot_error: str = "",
) -> Response:
    """The entry form (``sale`` None) or the edit form of ``sale``, filled with ``form``.

    ``failure`` is what the service refused (its message goes in the banner; its field errors,
    and a duplicate ticket on the row that holds it, next to the fields); ``problems`` are
    mistakes found before the service ran, with ``rows`` mapping their ticket index to the form
    row. The error summary comes first in the page, each line linking to its input. The status is
    the failure's unless ``status_code`` says otherwise."""
    user = auth.user
    today = clock().date()
    mode, signs = sign_choice(db, user)
    errors = dict(failure.errors) if failure else {}
    errors.update(sale_forms.error_map(problems, rows))
    if failure and failure.duplicate is not None:
        for index in _duplicate_rows(form, failure.duplicate):
            errors.setdefault(f"t{index}.doc_number", failure.message)
    if mode == "fixed" and not form.staff_sign:
        form.staff_sign = signs[0]
    keep = sale.partner_id if sale is not None else None
    ask = agency_ask(db, user.agency_id, today, form) if form.from_paste and sale is None else None
    choose_day = permissions.can_edit_any_entry(user)
    posted_day = sale_forms.parse_day(form.day)[0] if choose_day else None
    sale_day = sale.day if sale is not None else posted_day or form.issue_day or today
    return page(
        "sales/form.html",
        status_code=failure.status if failure and status_code == 200 else status_code,
        headers=NO_STORE,
        **shell_context(db, auth, ACTIVE_SALE_NEW if sale is None else ACTIVE_SALES),
        f=form,
        sale=sale,
        action="/sales/preview" if sale is None else f"/sales/{sale.id}/preview-edit",
        back_url="/sales" if sale is None else f"/sales/{sale.id}",
        errors=errors,
        summary=sale_forms.error_summary(errors),
        banner=failure.message if failure else "",
        paste_error=paste_error,
        screenshot_error=screenshot_error,
        screenshot_enabled=sale is None and screenshot_available(db, user),
        ask=ask,
        paste_limit_kb=MAX_TEXT_BYTES // 1024,
        duplicate=failure.duplicate if failure else None,
        partners=_partner_options(db, user.agency_id, today, keep),
        payments=sale_forms.PAYMENT_LABELS,
        sign_mode=mode,
        signs=signs,
        choose_day=choose_day,
        sale_day=sale_day,
        needs_reason=sale is not None and reason_needed(user, sale.day, today),
        today=today,
        max_tickets=MAX_TICKETS_PER_SALE,
        can_add_row=len(form.tickets) < MAX_TICKETS_PER_SALE,
        pax_types=PAX_TYPES,
        ticket_types=TICKET_TYPES,
    )


IGNORED_PRICE = "Prix saisi ignoré : prix partenaire calculé."


def _typed_price(form: SaleForm) -> bool:
    """A P.B the agent typed, not the RM price the reader put there and the agent left alone (it
    is still posted when the agency answer turns the sale into a partner sale)."""
    typed = re.sub(r"\s", "", form.pb)
    return bool(typed) and typed != re.sub(r"\s", "", form.pb_read)


def readback_page(
    db: Session,
    auth: AuthContext,
    clock: Clock,
    form: SaleForm,
    result: ValidatedSale,
    *,
    sale: SaleView | None = None,
    new_day: date | None = None,
) -> Response:
    """The read-back of a validated sale: what will be stored, priced by the server. Its two forms
    (confirm, and back to the form) carry the posted values in hidden fields, nothing computed.
    ``new_day`` is the day a new sale will be filed under (``sales.filing_day``): the page says it,
    and the confirm carries it back so the server can tell a day changed on the way."""
    user = auth.user
    _, signs = sign_choice(db, user)
    chosen = form.staff_sign.strip().upper()
    if sale is not None:
        sign = chosen or sale.staff_sign
    elif chosen:
        sign = chosen
    else:
        sign = signs[0] if len(signs) == 1 else ""
    day = sale.day if sale is not None else new_day or clock().date()
    notes = list(sales.sign_warnings(db, user, sign)) if sign else []
    issued = form.issue_day
    if sale is None and issued is not None:
        form.day = day.isoformat()  # the confirm carries the day: staff cannot change it on the way
        if day != issued:
            notes.append(
                f"La journée choisie ({date_fr(day)}) n'est pas la date d'émission "
                f"des billets ({date_fr(issued)})."
            )
    ask = (
        agency_ask(db, user.agency_id, clock().date(), form)
        if form.from_paste and sale is None
        else None
    )
    if result.partner_id is not None and _typed_price(form):
        notes.append(IGNORED_PRICE)  # a typed price on a partner sale is not silently dropped
    return page(
        "sales/readback.html",
        headers=NO_STORE,
        **shell_context(db, auth, ACTIVE_SALE_NEW if sale is None else ACTIVE_SALES),
        f=form,
        sale=sale,
        v=result,
        notes=notes,
        ask=ask,
        answer=_answer_text(form, result, direct_label.direct_label(db, user.agency_id))
        if ask is not None
        else "",
        profit=_profit_for(user, result),
        sign=sign,
        day=day,
        payment=_payment(result.payment_method),
        pairs=form.hidden_pairs,
        confirm_action="/sales" if sale is None else f"/sales/{sale.id}",
        back_action="/sales/new" if sale is None else f"/sales/{sale.id}/edit",
    )


@dataclass(frozen=True)
class ProposalTicket:
    doc: str
    pax_type: str
    cost: Decimal | None


def direct_choice(label: str) -> str:
    """The direct sale as a choice: « BRUGE (vente directe) », with the agency's own label."""
    return f"{label} (vente directe)"


def _proposal_agency(form: SaleForm, names: dict[int, str], label: str) -> str:
    """The agency a proposal suggests, in words (the agent confirms it on the form)."""
    if form.ag_proposed == sale_forms.DIRECT:
        return direct_choice(label)
    partner_id = parse_db_id(form.ag_proposed)
    if partner_id is None or partner_id not in names:
        return "à choisir"
    if form.ag_match == "close":
        return f"suggestion : {names[partner_id]}"
    return names[partner_id]


def _row_numbers(form: SaleForm) -> list[str]:
    """The ticket numbers of a form as the service stores them, in row order."""
    found: list[str] = []
    for row in form.tickets:
        if row.is_blank:
            continue
        number, _ = ticket_number(row.doc_number, row.airline.strip().upper())
        if number is not None and number not in found:
            found.append(number)
    return found


def choose_page(
    db: Session,
    auth: AuthContext,
    forms: Sequence[SaleForm],
    reader_warnings: Sequence[str],
    *,
    saved: int | None = None,
) -> Response:
    """Several passengers in one pasted booking: one proposed sale each, to open prefilled.

    A proposal whose tickets are already in an active sale of the agency is « déjà saisie »
    (decided here, from the stored ticket numbers, never from the page) and has no button; the
    sale is linked only when the actor may see it (staff: their own signs). ``saved`` is the sale
    just confirmed from this list."""
    user = auth.user
    names = {p.id: p.name for p in partners.list_active(db, user.agency_id)}
    label = direct_label.direct_label(db, user.agency_id)
    numbers = [_row_numbers(form) for form in forms]
    stored = sales.active_ticket_lookup(db, user.agency_id, [n for row in numbers for n in row])
    visible: dict[int, bool] = {}
    items: list[dict[str, object]] = []
    warned = set(reader_warnings)
    for form, docs in zip(forms, numbers, strict=True):
        done = next((stored[d][0] for d in docs if d in stored), None)
        if done is not None and done not in visible:
            visible[done] = sales.get_sale_for(db, user, done) is not None
        pax = next((row.pax_name for row in form.tickets if row.pax_name.strip()), "")
        items.append(
            {
                "pax": pax,
                "tickets": [
                    ProposalTicket(
                        row.doc_number, row.pax_type, sale_forms.amount_or_none(row.total_doc)
                    )
                    for row in form.tickets
                    if not row.is_blank
                ],
                "day": form.issue_day,
                "agency": _proposal_agency(form, names, label),
                "agency_text": form.ag_text,
                "pb": form.pb_read_amount,
                "warnings": [n for n in form.notices if n not in warned],
                "pairs": form.hidden_pairs,
                "done": done is not None,
                "done_link": done if done is not None and visible[done] else None,
            }
        )
    return page(
        "sales/paste_choose.html",
        headers=NO_STORE,
        **shell_context(db, auth, ACTIVE_SALE_NEW),
        items=items,
        left=sum(1 for item in items if not item["done"]),
        saved=saved,
        reader_warnings=list(reader_warnings),
        batch=forms[0].batch if forms else "",  # once for the page; "" when none could be made
    )


def _profit_for(user: User, sale: SaleView | ValidatedSale) -> Decimal | None:
    """The profit of ``sale`` for a reader who may see it (the manager), else None: for the
    accountant and staff it is not computed, so no page or fragment can carry it."""
    return sales.sale_profit(sale) if permissions.can_see_profit(user) else None


def _actors(db: Session, agency_id: int, ids: set[int]) -> dict[int, tuple[str | None, str]]:
    """``{user id: (display name or None, role)}``. Never a phone number: a person without a
    display name is shown by their role."""
    rows = db.execute(
        select(User.id, User.display_name, User.role).where(
            User.agency_id == agency_id, User.id.in_(ids)
        )
    )
    return {row.id: ((row.display_name or "").strip() or None, row.role) for row in rows}


def detail_page(
    db: Session,
    auth: AuthContext,
    clock: Clock,
    view: SaleView,
    *,
    error: str = "",
    status_code: int = 200,
    cancelled_after_close: bool = False,
) -> Response:
    """A sale with its warnings and its history, newest version first (who, when, what changed,
    why). The edit and void buttons show only when the sale can still be changed; « Annuler après
    clôture » only to the manager, on an active sale of a closed day. ``cancelled_after_close``:
    the page right after that action (a voided sale only), with the way to the client's account
    for the refund of a direct sale paid at the counter, to whoever may record it."""
    user = auth.user
    history = sales.sale_history_for(db, user, view.id)
    previous: dict[int, SaleVersion | None] = {}
    last: SaleVersion | None = None
    for version in history:
        previous[version.version_no] = last
        last = version
    actors = _actors(db, user.agency_id, {v.actor_user_id for v in history})
    report_day = days.get_day(db, user.agency_id, view.day)
    closed = report_day is not None and report_day.status == DAY_CLOSED
    editable = view.status != SALE_VOIDED and not closed
    after_close = cancelled_after_close and view.status == SALE_VOIDED
    refund_client: int | None = None
    if (
        after_close
        and cancel_after_close.counter_paid(view)
        and permissions.can_record_client_payment(user)
    ):
        refund_client = client_links.client_of_sale(db, user.agency_id, view.id)
    return page(
        "sales/detail.html",
        status_code=status_code,
        headers=NO_STORE,
        **shell_context(db, auth, ACTIVE_SALES),
        s=view,
        profit=_profit_for(user, view),
        payment=_payment(view.payment_method),
        warnings=sales.view_warnings(db, user, view) if view.status != SALE_VOIDED else (),
        versions=[
            {
                "v": v,
                "name": actors.get(v.actor_user_id, (None, ""))[0],
                "role": actors.get(v.actor_user_id, (None, ""))[1],
                "changes": sale_forms.changes(previous[v.version_no], v),
                "pay": _payment(v.payment_method),
            }
            for v in reversed(history)
        ],
        editable=editable,
        day_closed=closed,
        can_cancel_after_close=cancel_after_close.offered(user, view, report_day),
        after_close=after_close,
        counter_paid=after_close and cancel_after_close.counter_paid(view),
        refund_client=refund_client,
        error=error,
    )


def cancel_after_close_page(
    db: Session,
    auth: AuthContext,
    view: SaleView,
    *,
    reason: str = "",
    error: str = "",
    errors: dict[str, str] | None = None,
    status_code: int = 200,
) -> Response:
    """The confirmation of « Annuler après clôture »: the sale, what will happen, one reason."""
    return page(
        "sales/cancel_after_close.html",
        status_code=status_code,
        headers=NO_STORE,
        **shell_context(db, auth, ACTIVE_SALES),
        s=view,
        reason=reason,
        error=error,
        errors=errors or {},
        counter_paid=cancel_after_close.counter_paid(view),
    )


def void_page(
    db: Session,
    auth: AuthContext,
    view: SaleView,
    *,
    reason: str = "",
    error: str = "",
    errors: dict[str, str] | None = None,
    status_code: int = 200,
) -> Response:
    return page(
        "sales/void.html",
        status_code=status_code,
        headers=NO_STORE,
        **shell_context(db, auth, ACTIVE_SALES),
        s=view,
        reason=reason,
        error=error,
        errors=errors or {},
    )


def list_page(
    db: Session,
    auth: AuthContext,
    clock: Clock,
    day: date,
    views: Sequence[SaleView],
    sign: str,
) -> Response:
    show_profit = permissions.can_see_profit(auth.user)
    show_totals = permissions.can_see_totals(auth.user)  # not for staff: not even computed
    return page(
        "sales/list.html",
        headers=NO_STORE,
        **shell_context(db, auth, ACTIVE_SALES),
        day=day,
        today=clock().date(),
        rows=[
            {
                "s": v,
                "profit": _profit_for(auth.user, v),
                "payment": _payment(v.payment_method),
                "issued": latest_issue_date(v.tickets),
            }
            for v in views
        ],
        totals=sales.day_totals(views, with_profit=show_profit, with_money=show_totals),
        show_profit=show_profit,
        show_totals=show_totals,
        sign=sign,
        known_signs=(
            sorted(sign_owners(db, auth.user.agency_id))
            if permissions.sees_all_signs(auth.user)
            else []
        ),
    )


def docs_of(form: SaleForm) -> set[str]:
    """The ticket numbers of the non-blank rows of a form, as the service reads them."""
    found: set[str] = set()
    for row in form.tickets:
        if row.is_blank:
            continue
        number, _ = ticket_number(row.doc_number, row.airline.strip().upper())
        if number is not None:
            found.add(number)
    return found


def numbers_of(lines: Sequence[TicketLine]) -> set[str]:
    return {line.doc_number for line in lines}

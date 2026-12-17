"""The comparison flags (B8): ``GET /flags?date=`` lists them, ``POST /flags/run?date=`` runs the
comparison of a day again (manager and accountant). Once the run is committed, the refunds
of partner tickets in the report are proposed in a transaction of their own
(``partner_refunds.propose_after_comparison``); a deadlock or a serialization failure of
the run is a French « réessayez », never a 500.

Any signed-in user may read the list: a staff member sees only the flags of their own signs
(``app/flags.py`` filters, nothing is filtered in the template), a manager or accountant sees
all. The cancelled lines and the partner tickets that are not in the report are information
sections, never flags. Answering and validating (B9) are in ``flag_actions.py``; this page only
shows each flag's buttons and notes. Every page is French, ``Cache-Control: no-store`` (ticket
numbers, names, amounts) and CSRF-protected on the router; no inline style or script.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session
from starlette.responses import RedirectResponse, Response

from app import approvals, days, flags, partner_refunds, permissions
from app.auth import ratelimit
from app.clock import Clock
from app.errors import RETRY_LATER, UserError, is_lock_conflict
from app.formatting import date_fr, money_fr
from app.models import DAY_CLOSED, FLAG_OPEN, ComparisonFlag, FlagDecision
from app.repository import latest_report_date
from app.web.csrf import csrf_protect
from app.web.deps import (
    AuthContext,
    client_ip,
    current_user,
    get_clock,
    get_session,
    require_permission,
)
from app.web.pages import page
from app.web.params import DayParam, parse_day
from app.web.shell import ACTIVE_FLAGS, shell_context

router = APIRouter(prefix="/flags", dependencies=[Depends(csrf_protect)])

NO_STORE = {"Cache-Control": "no-store"}
Db = Annotated[Session, Depends(get_session)]
Now = Annotated[Clock, Depends(get_clock)]
Viewer = Annotated[AuthContext, Depends(current_user)]
Runner = Annotated[AuthContext, Depends(require_permission(permissions.can_run_comparison))]

KIND_LABELS = {
    "different": "Différent",
    "not_sent": "Non envoyé",
    "not_in_amadeus": "Absent d'Amadeus",
    "elsewhere": "Ailleurs",
    "bad_number": "Numéro invalide",
}
FIELD_LABELS = {
    "airline": "Compagnie",
    "total_doc": "Coût (TOTAL DOC)",
    "pax_name": "Nom du passager",
    "pax_type": "Type de passager",
    "staff_sign": "Signe (AS)",
    "rloc": "Réservation (RLOC)",
    "trnc": "Type de billet",
    "doc_number": "Numéro de billet",
}
STATUS_LABELS = {"open": "Ouvert", "answered": "Répondu", "resolved": "Résolu"}
CHOICE_LABELS = {
    "amadeus_right": "Amadeus a raison",
    "mine_right": "Ma valeur est juste",
    "void_entry": "Annulation de la vente",
    "acknowledged": "En attente du prochain rapport",
    "not_a_sale": "Pas une vente",
    "validated": "Validé",
    "rejected": "Rejeté",
}
NOTE_WAITING = "En attente de validation"
NOTE_LATER = "En attente du prochain rapport"
NOTE_SET_ASIDE = "Pas une vente (validé) : {reason}"
ACT_AMADEUS, ACT_MINE, ACT_VOID, ACT_WAIT, ACT_ENTER, ACT_NOT_SALE = (
    "amadeus_right",
    "mine_right",
    "void_entry",
    "acknowledged",
    "enter",
    "not_a_sale",
)
DAY_LABELS = {
    "open": "Ouverte",
    "compared": "Comparée",
    "approved": "Approuvée",
    "closed": "Clôturée",
}
BAD_NUMBER_NOTES = {"unusable": "illisible", "duplicate": "en double"}
NOTHING = "—"


@dataclass(frozen=True)
class FlagRow:
    """One flag as the page prints it."""

    id: int
    kind: str
    field: str
    doc_number: str
    app_value: str
    amadeus_value: str
    sign: str
    status: str
    needs_validation: bool
    actions: tuple[str, ...] = ()  # the buttons: amadeus_right, mine_right, void_entry, ...
    note: str = ""  # where the flag stands (waiting, rejected with the reason, ...)
    hint: str = ""  # why a button is missing


def _money(raw: str) -> str:
    try:
        return money_fr(Decimal(raw))
    except InvalidOperation:
        return raw


def _value(flag: ComparisonFlag, raw: str | None, *, from_app: bool) -> str:
    """A stored value as text. The meaning depends on the kind: for ``elsewhere`` the app value is
    the day the ticket is on; for ``bad_number`` the values are short notes."""
    if not raw:
        return NOTHING
    if flag.kind == "different" and flag.field == "total_doc":
        return _money(raw)
    if flag.kind == "elsewhere" and from_app:
        try:
            return date_fr(date.fromisoformat(raw))
        except ValueError:
            return raw
    if flag.kind == "bad_number":
        return BAD_NUMBER_NOTES.get(raw, raw)
    return raw


def flag_row(
    flag: ComparisonFlag, *, actions: tuple[str, ...] = (), note: str = "", hint: str = ""
) -> FlagRow:
    return FlagRow(
        id=flag.id,
        kind=KIND_LABELS.get(flag.kind, flag.kind),
        field=FIELD_LABELS.get(flag.field or "", "") if flag.field else "",
        doc_number=flag.doc_number or NOTHING,
        app_value=_value(flag, flag.app_value, from_app=True),
        amadeus_value=_value(flag, flag.amadeus_value, from_app=False),
        sign=flag.responsible_sign or NOTHING,
        status=STATUS_LABELS.get(flag.status, flag.status),
        needs_validation=flag.needs_validation,
        actions=actions,
        note=note,
        hint=hint,
    )


def _actions(flag: ComparisonFlag, report_day_status: str) -> tuple[tuple[str, ...], str]:
    """The buttons of a flag for this viewer, and why a button is missing."""
    if report_day_status == DAY_CLOSED or flag.status != FLAG_OPEN:
        return (), ""
    if flag.kind == "different" and flag.field in approvals.SALE_FIELDS:
        return (ACT_AMADEUS, ACT_MINE), ""
    if flag.kind == "not_in_amadeus":
        return (ACT_VOID, ACT_WAIT), ""
    if flag.kind == "not_sent":
        return (ACT_ENTER, ACT_NOT_SALE), ""
    return (), ""


def _note(flag: ComparisonFlag, decisions: list[FlagDecision]) -> str:
    last = decisions[-1] if decisions else None
    if flag.status == "answered":
        return NOTE_WAITING
    if last is None:
        return ""
    agents = [d for d in decisions if d.stage == "agent"]
    if flag.status == "resolved" and agents and agents[-1].choice == ACT_NOT_SALE:
        return NOTE_SET_ASIDE.format(reason=agents[-1].reason or "")
    if flag.status == FLAG_OPEN and last.choice == "rejected":
        return f"Rejeté : {last.reason}"
    if flag.status == FLAG_OPEN and last.choice == "acknowledged":
        return NOTE_LATER
    if flag.status == "resolved":
        return CHOICE_LABELS.get(last.choice, "")
    return ""


def list_page(
    db: Session,
    auth: AuthContext,
    clock: Clock,
    chosen: date,
    *,
    error: str | None = None,
    status_code: int = 200,
) -> Response:
    agency_id = auth.user.agency_id
    report_day = days.get_day(db, agency_id, chosen)
    summary = flags.day_summary(db, auth.user, report_day) if report_day is not None else None
    upload = flags.latest_upload_for_day(db, agency_id, chosen)
    user = auth.user
    shown = list(summary.flags) if summary is not None else []
    decided = approvals.decisions_for(db, user, [f.id for f in shown])
    rows = []
    for f in shown:
        acts, hint = _actions(f, report_day.status if report_day is not None else "")
        rows.append(flag_row(f, actions=acts, note=_note(f, decided.get(f.id, [])), hint=hint))
    can_validate = permissions.can_validate_money(user)
    partner_open = bool(
        can_validate
        and summary is not None
        and summary.partner_not_in_report
        and report_day is not None
        and report_day.status != DAY_CLOSED
        and not approvals.partner_list_seen(db, user, report_day, summary.partner_not_in_report)
    )
    partner_digest = (
        approvals.partner_list(db, user, report_day, summary.partner_not_in_report).digest
        if partner_open and summary is not None and report_day is not None
        else ""
    )
    return page(
        "flags/list.html",
        status_code=status_code,
        headers=NO_STORE,
        day=chosen,
        report_day=report_day,
        day_status=DAY_LABELS.get(report_day.status, report_day.status) if report_day else "",
        summary=summary,
        rows=rows,
        partner_open=partner_open,
        partner_digest=partner_digest,
        has_report=upload is not None,
        can_run=permissions.can_run_comparison(auth.user),
        error=error,
        **shell_context(db, auth, ACTIVE_FLAGS),
    )


@router.get("")
def flag_list(db: Db, clock: Now, auth: Viewer, day: DayParam = None) -> Response:
    chosen = parse_day(day) or latest_report_date(db, auth.user.agency_id) or clock().date()
    return list_page(db, auth, clock, chosen)


def _throttle(db: Session, auth: AuthContext, clock: Clock) -> None:
    limit = ratelimit.COMPARISON_RUN_USER
    decision = ratelimit.hit(db, limit, str(auth.user.id), clock())
    db.commit()
    if not decision.allowed:
        raise HTTPException(status_code=429, headers={"Retry-After": str(decision.retry_after)})


@router.post("/run")
def flag_run(request: Request, db: Db, clock: Now, auth: Runner, day: DayParam = None) -> Response:
    """Run the comparison of the day again (the upload did it already, unless it failed)."""
    chosen = parse_day(day)
    if chosen is None:
        raise HTTPException(status_code=400)
    _throttle(db, auth, clock)
    agency_id = auth.user.agency_id
    now = clock()
    try:
        if flags.latest_upload_for_day(db, agency_id, chosen) is None:
            raise flags.FlagError(flags.MSG_NO_REPORT)
        report_day = days.get_or_open_day(db, auth.user, chosen, now=now, ip=client_ip(request))
        flags.run_comparison(db, auth.user, report_day, now=now, ip=client_ip(request))
        db.commit()
    except UserError as exc:
        db.rollback()
        status = 409 if isinstance(exc, days.DayClosed) else 400
        return list_page(db, auth, clock, chosen, error=str(exc), status_code=status)
    except DBAPIError as exc:
        if not is_lock_conflict(exc):
            raise
        db.rollback()
        return list_page(db, auth, clock, chosen, error=RETRY_LATER, status_code=409)
    partner_refunds.propose_after_comparison(db, auth.user, chosen, now=now, ip=client_ip(request))
    return RedirectResponse(f"/flags?date={chosen.isoformat()}", status_code=303)


__all__ = ["list_page", "router"]

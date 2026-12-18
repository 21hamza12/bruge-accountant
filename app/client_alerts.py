"""Client invoices on the home page (phase G, slice G4; decision 7): how many invoices are overdue
or due within three days, how many are to cancel by a credit note, and how many refunds,
payment cancellations, credit notes and opening balances wait for the manager.

Read for the manager and the accountant only (``permissions.can_record_client_payment``); anyone
else gets ``None`` and the page shows nothing. Counts only, no name. The invoices come from
« Factures impayées » (``client_reports.unpaid_invoices``: today's figures, an invoice to cancel
apart, the lines of a sale waiting for a person left out), read in a fixed number of queries,
one alone when the agency has no live invoice; only the accounts of the clients that have a live
invoice are read, never the agency's whole client accounts. What waits for the manager is one
more query of three counts. An account that cannot be computed, or a statement the database
refuses, leaves the home page without client alerts (logged by the error's type and the agency's
id; the failed transaction rolled back). Nothing here writes; the agency is the actor's.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any, Final

from sqlalchemy import and_, func, select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from app import client_reports, permissions
from app.client_accounts import ClientAccountError
from app.models import (
    ClientAccountDecision,
    ClientCreditNoteDecision,
    ClientCreditNoteRequest,
    ClientOpeningBalance,
    ClientOpeningBalanceDecision,
    ClientPaymentCancellation,
    ClientRefund,
    User,
)
from app.partner_ledger import ZERO
from app.tenancy import bound_tenant, restore_binding

DUE_SOON_DAYS: Final = 3  # decision 7: « due within 3 days »
log = logging.getLogger(__name__)


@dataclass(frozen=True)
class ClientAlerts:
    overdue: int  # live invoices still owing after their due day
    due_soon: int  # due today or within DUE_SOON_DAYS days, not overdue
    to_cancel: int  # live invoices that ask for what their sales no longer owe
    # refunds, payment cancellations, credit notes and opening balances waiting for the manager
    waiting: int
    overdue_amount: Decimal = ZERO  # what the overdue invoices still ask today

    @property
    def any(self) -> bool:
        return bool(self.overdue or self.due_soon or self.to_cancel or self.waiting)


def _pending(model: Any, decision: Any, key: Any, agency_id: int) -> Any:
    return (
        select(func.count(model.id))
        .outerjoin(decision, and_(decision.agency_id == model.agency_id, key == model.id))
        .where(model.agency_id == agency_id, model.needs_approval.is_(True), decision.id.is_(None))
        .scalar_subquery()
    )


def waiting_count(db: Session, agency_id: int) -> int:
    """What waits for the manager on the client accounts: one query of four counts (the
    opening balances since G6)."""
    refunds = _pending(
        ClientRefund, ClientAccountDecision, ClientAccountDecision.refund_id, agency_id
    )
    cancels = _pending(
        ClientPaymentCancellation, ClientAccountDecision, ClientAccountDecision.cancellation_id,
        agency_id,
    )  # fmt: skip
    notes = _pending(
        ClientCreditNoteRequest, ClientCreditNoteDecision, ClientCreditNoteDecision.request_id,
        agency_id,
    )  # fmt: skip
    openings = _pending(
        ClientOpeningBalance, ClientOpeningBalanceDecision, ClientOpeningBalanceDecision.opening_id,
        agency_id,
    )  # fmt: skip
    found = db.execute(select(refunds, cancels, notes, openings)).one()
    return sum(int(n or 0) for n in found)


def _recover(db: Session, previous: int | None) -> None:
    """After a statement the database refused: the binding put back first (it cannot fail),
    then the failed transaction rolled back so the rest of the page can read again (the next
    transaction applies the tenant again). A rollback that fails too is only logged."""
    restore_binding(db, previous)
    try:
        db.rollback()
    except Exception:  # noqa: BLE001 - must not replace the error being handled
        log.warning("rollback failed after client alerts failed")


def client_alerts(db: Session, actor: User, today: date) -> ClientAlerts | None:
    """The alerts of the actor's agency on ``today``; None for a role that may not see client
    accounts (staff), and when a client's account cannot be computed (``ValueError``: a bug
    caught by the arithmetic's own checks; ``ClientAccountError``; ``DBAPIError``: a statement
    the database refused, the transaction then rolled back): the home page must still open.
    That is logged by the error's type and the agency's id only, never a name."""
    if not permissions.can_record_client_payment(actor) or not actor.is_active:
        return None
    agency_id = actor.agency_id  # read now: a rollback below expires the actor
    previous = bound_tenant(db)
    try:
        found = client_reports.unpaid_invoices(db, actor, today=today, details=False)
    except (ValueError, ClientAccountError, DBAPIError) as exc:
        if isinstance(exc, DBAPIError):
            _recover(db, previous)
        log.error(  # noqa: TRY400 - the traceback, or the statement, could carry a name
            "client alerts failed", extra={"error": type(exc).__name__, "agency_id": agency_id}
        )
        return None
    overdue = [r for r in found.rows if r.days_overdue > 0]
    soon = [
        r
        for r in found.rows
        if r.days_overdue == 0 and (r.invoice.due_on - today).days <= DUE_SOON_DAYS
    ]
    return ClientAlerts(
        overdue=len(overdue),
        due_soon=len(soon),
        to_cancel=sum(1 for r, _c in found.apart if r.view.to_cancel),
        waiting=waiting_count(db, actor.agency_id),
        overdue_amount=sum((r.remaining for r in overdue), ZERO),
    )


__all__ = ["DUE_SOON_DAYS", "ClientAlerts", "client_alerts", "waiting_count"]

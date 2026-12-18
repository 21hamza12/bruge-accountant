"""« Encaissements » (phase H, slice H2): the money received over a period, by payment method
and by day. Read only; the manager and the accountant (``permissions.can_see_totals``). P.B and
amounts received only: no cost, no profit, no margin.

**What counts as money received** (every place the application records it):

* **client payments** (``client_payments``, « RG… ») on the day typed as received (``paid_on``);
  a payment whose cancellation counts (a mistake, cancelled by the manager or approved) is left
  out and counted apart;
* **sales paid at the counter**: a direct sale never on « Crédit » in any version (a « counter
  sale », the rule of ``client_accounts``: a credit sale is paid only by recorded payments,
  whatever its method says), active or voided since, counted as the client ledger counts the
  till (``SaleItem.rises``): the first P.B that stood at the end of a day, on the day the sale is
  filed under, then each later increase on the day it was saved, under the sale's method now.
  A price lowered later is not money received again: what went back is a refund at the counter
  (below). A sale of the period now holding a cancelled ticket (decision 31) is counted apart
  too, so its price gets corrected;
* **partner payments** (``partner_payments``) on their day.

**Money given back** is shown on its own column, never netted silently: client refunds that count
(at the counter, or from the credit), on the day typed, under their method. A refund waiting for
the manager is not counted (shown apart). The net is received minus given back.

Not money: an invoice, a partner's ``RFND`` or ``AJUSTEMENT`` line (a change of what the partner
owes), a sale on « Crédit ».

Every breakdown adds up exactly to the grand total (``Decimal``). Five queries whatever the
period, each bounded by the period's dates.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import Any, Final

from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session, aliased

from app.client_accounts import METHOD_LABELS, _ever_on_credit, _histories, _is_to_correct
from app.formatting import date_fr
from app.models import (
    AG_DIRECT,
    DECISION_APPROVE,
    SALE_ACTIVE,
    SALE_VOIDED,
    ClientAccountDecision,
    ClientPayment,
    ClientPaymentCancellation,
    ClientRefund,
    PartnerPayment,
    ReportDay,
    Sale,
    SaleVersion,
)
from app.partner_ledger import ZERO
from app.sales_rules import lines_from_json

CLIENT, COUNTER, PARTNER, GIVEN_BACK = "client", "counter", "partner", "given_back"
COLUMNS: Final = (
    (CLIENT, "Paiements clients"),
    (COUNTER, "Ventes payées au comptoir"),
    (PARTNER, "Paiements partenaires"),
)
GIVEN_BACK_LABEL: Final = "Rendu aux clients"
UNKNOWN_METHOD: Final = "Autre"


def method_label(method: str) -> str:
    return METHOD_LABELS.get(method, UNKNOWN_METHOD)


@dataclass(frozen=True)
class Figures:
    client: Decimal = ZERO
    counter: Decimal = ZERO
    partner: Decimal = ZERO
    given_back: Decimal = ZERO  # positive: what went back out

    @property
    def received(self) -> Decimal:
        return self.client + self.counter + self.partner

    @property
    def net(self) -> Decimal:
        return self.received - self.given_back

    def plus(self, other: Figures) -> Figures:
        return Figures(
            self.client + other.client,
            self.counter + other.counter,
            self.partner + other.partner,
            self.given_back + other.given_back,
        )


@dataclass(frozen=True)
class Line:
    key: str
    label: str
    figures: Figures


@dataclass(frozen=True)
class Apart:
    count: int = 0
    amount: Decimal = ZERO


@dataclass(frozen=True)
class Received:
    start: date
    end: date
    by_method: tuple[Line, ...]
    by_day: tuple[Line, ...]
    total: Figures
    cancelled_payments: Apart  # client payments whose cancellation counts: left out
    pending_refunds: Apart  # refunds waiting for the manager: not counted
    to_correct: Apart  # counter sales of the period now holding a cancelled ticket (decision 31)


def _cancel_counts() -> Any:
    """SQL: the payment has a cancellation that counts (no approval needed, or approved)."""
    return (
        select(ClientPaymentCancellation.id)
        .outerjoin(
            ClientAccountDecision,
            and_(
                ClientAccountDecision.agency_id == ClientPaymentCancellation.agency_id,
                ClientAccountDecision.cancellation_id == ClientPaymentCancellation.id,
            ),
        )
        .where(
            ClientPaymentCancellation.agency_id == ClientPayment.agency_id,
            ClientPaymentCancellation.payment_id == ClientPayment.id,
            or_(
                ClientPaymentCancellation.needs_approval.is_(False),
                ClientAccountDecision.decision == DECISION_APPROVE,
            ),
        )
        .correlate(ClientPayment)
        .exists()
    )


_Current = aliased(SaleVersion)


def money_received(db: Session, agency_id: int, start: date, end: date) -> Received:
    """The money received by ``agency_id`` from ``start`` to ``end`` included."""
    if end < start:
        raise ValueError("the period ends before it starts")
    cells: dict[tuple[str, date], Figures] = defaultdict(Figures)

    def add(method: str, day: date, figures: Figures) -> None:
        cells[(method, day)] = cells[(method, day)].plus(figures)

    cancelled = Apart()
    for day, method, amount, gone in db.execute(
        select(
            ClientPayment.paid_on, ClientPayment.method, ClientPayment.amount, _cancel_counts()
        ).where(
            ClientPayment.agency_id == agency_id,
            ClientPayment.paid_on >= start,
            ClientPayment.paid_on <= end,
        )
    ):
        if gone:
            cancelled = Apart(cancelled.count + 1, cancelled.amount + amount)
        else:
            add(method, day, Figures(client=amount))
    to_correct = Apart()
    for day, method, amount, holds_cancelled in _counter_money(db, agency_id, start, end):
        if holds_cancelled is not None:
            to_correct = Apart(to_correct.count + 1, to_correct.amount + holds_cancelled)
        if amount > 0 and start <= day <= end:
            add(method, day, Figures(counter=amount))
    for day, method, amount in db.execute(
        select(PartnerPayment.paid_on, PartnerPayment.method, PartnerPayment.amount).where(
            PartnerPayment.agency_id == agency_id,
            PartnerPayment.paid_on >= start,
            PartnerPayment.paid_on <= end,
        )
    ):
        add(method, day, Figures(partner=amount))
    pending = Apart()
    for day, method, amount, needs_approval, decision in db.execute(
        select(
            ClientRefund.refunded_on, ClientRefund.method, ClientRefund.amount,
            ClientRefund.needs_approval, ClientAccountDecision.decision,
        )
        .outerjoin(
            ClientAccountDecision,
            and_(
                ClientAccountDecision.agency_id == ClientRefund.agency_id,
                ClientAccountDecision.refund_id == ClientRefund.id,
            ),
        )
        .where(
            ClientRefund.agency_id == agency_id,
            ClientRefund.refunded_on >= start,
            ClientRefund.refunded_on <= end,
        )
    ):  # fmt: skip
        if not needs_approval or decision == DECISION_APPROVE:
            add(method, day, Figures(given_back=amount))
        elif decision is None:
            pending = Apart(pending.count + 1, pending.amount + amount)
    methods: dict[str, Figures] = defaultdict(Figures)
    days: dict[date, Figures] = defaultdict(Figures)
    total = Figures()
    for (method, day), figures in cells.items():
        methods[method] = methods[method].plus(figures)
        days[day] = days[day].plus(figures)
        total = total.plus(figures)
    order = {m: i for i, m in enumerate(METHOD_LABELS)}
    by_method = tuple(
        Line(m, method_label(m), methods[m])
        for m in sorted(methods, key=lambda m: (order.get(m, len(order)), m))
    )
    by_day = tuple(Line(d.isoformat(), date_fr(d), days[d]) for d in _days(start, end) if d in days)
    return Received(start, end, by_method, by_day, total, cancelled, pending, to_correct)


def _counter_money(
    db: Session, agency_id: int, start: date, end: date
) -> list[tuple[date, str, Decimal, Decimal | None]]:
    """``(day, method, amount, P.B when it now holds a cancelled ticket)`` of the cash the
    counter sales received, as the client ledger counts it (``SaleItem.rises``): the first P.B
    of the till on the day the sale is filed under, then each later increase of the till on
    the day it was saved. Only the price that stood at the end of a day counts, a voided sale
    or one holding a cancelled ticket received what its till says. Two queries: the sales of
    the period, or with a version saved in it, then their versions."""
    since = datetime.combine(start, time.min, tzinfo=UTC)
    saved_since = (
        select(SaleVersion.id)
        .where(
            SaleVersion.agency_id == Sale.agency_id,
            SaleVersion.sale_id == Sale.id,
            SaleVersion.created_at >= since,
        )
        .correlate(Sale)
        .exists()
    )
    query = (
        select(Sale.id, ReportDay.day, Sale.status, _Current.payment_method, _Current.pb,
               _Current.tickets)
        .select_from(Sale)
        .join(
            _Current,
            and_(
                _Current.agency_id == Sale.agency_id,
                _Current.sale_id == Sale.id,
                _Current.version_no == Sale.current_version,
            ),
        )
        .join(
            ReportDay,
            and_(ReportDay.agency_id == Sale.agency_id, ReportDay.id == Sale.report_day_id),
        )
        .where(
            Sale.agency_id == agency_id,
            Sale.status.in_((SALE_ACTIVE, SALE_VOIDED)),
            _Current.ag_kind == AG_DIRECT,
            ~_ever_on_credit(),
            ReportDay.day <= end,
            or_(ReportDay.day >= start, saved_since),
        )
    )  # fmt: skip
    histories = _histories(db, agency_id, query.with_only_columns(Sale.id))
    out: list[tuple[date, str, Decimal, Decimal | None]] = []
    for sale_id, day, status, method, pb, tickets in db.execute(query.order_by(Sale.id)):
        flagged = pb if status == SALE_ACTIVE and _is_to_correct(lines_from_json(tickets)) else None
        if flagged is not None and not start <= day <= end:
            flagged = None
        till = [v for v in histories.get(int(sale_id), ()) if v.direct and v.counts]
        if not till:
            if flagged is not None:
                out.append((day, method, ZERO, flagged))
            continue
        out.append((day, method, till[0].pb, flagged))
        for before, after in zip(till, till[1:], strict=False):
            if after.pb > before.pb:
                out.append((max(after.day, day), method, after.pb - before.pb, None))
    return out


def _days(start: date, end: date) -> list[date]:
    return [start + timedelta(days=n) for n in range((end - start).days + 1)]


__all__ = ["COLUMNS", "Figures", "Line", "Received", "method_label", "money_received"]

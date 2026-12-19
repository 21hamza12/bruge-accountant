"""« Encaissements » (phase H, slice H2): the money received over a period, by payment method
and by day. Read only; the manager and the accountant (``permissions.can_see_totals``). P.B and
amounts received only: no cost, no profit, no margin.

**What counts as money received** (every place the application records it):

* **client payments** (``client_payments``, « RG… ») on the day typed as received (``paid_on``);
  a payment whose cancellation counts (a mistake, cancelled by the manager or approved) is left
  out and counted apart;
* **sales paid at the counter**: a direct sale never on « Crédit » in any version (a « counter
  sale », the rule of ``client_accounts``: a credit sale is paid only by recorded payments,
  whatever its method says), under the sale's method now. **How much** follows the client
  ledger, read through its own ``SaleItem`` (``SaleRow.item``, as every account reads the sale),
  over the sale's whole history whatever the period asked: ``keeps + min(counter_given,
  allowed)`` (``counter_total``): what the sale keeps now plus the counted cash given back on it
  at the counter that the ledger allows (``allowed = rises − keeps``). **On which day**
  (``receipts``): from the prices of its till (``Version.counts``: the price that stood at the
  end of a day, ``SaleItem.till``), the first price on the day the sale is filed under, then each
  price rise on the day it was saved, oldest first, until that total is spent; a rise it does
  not reach receives nothing. So 1 000 → 800 → 1 000 with nothing given back receives 1 000;
  with 200 given back (before or after the raise, within the limit or by the manager beyond
  it) 1 000 then 200 on the day of the raise, 200 given back: net 1 000, and the ledger owes
  nothing either way. A price lowered with nothing given back yet receives the lower price (the
  difference is what may still go back at the counter, ``counter_room``). A sale of the period
  now holding a cancelled ticket (decision 31) is counted apart too, so its price gets
  corrected; while it waits, it receives at most what its till shows (the ledger counts it
  only once corrected);
* a **voided counter sale** (or one whose every ticket is cancelled: it keeps nothing) thus
  counts in the totals ``min(counter_given, allowed)`` (``allowed`` is then its price rises),
  its oldest receipts first: « received 1 000, gave back 1 000 » shows both. What its till
  received day by day beyond that is not shown as received: it is listed apart, « Ventes
  annulées sans remboursement » (the sales and the amount dated in the period);
* **partner payments** (``partner_payments``) on their day. A partner payment typed wrongly is
  corrected by an ``AJUSTEMENT`` line, which is not money: the payment stays in the totals, and
  the period's approved ``AJUSTEMENT`` lines are listed apart by sign (« Ajustements
  partenaires à vérifier »), never netted.

**Money given back** is shown on its own column, never netted silently: client refunds that count
(at the counter, or from the credit), on the day typed, under their method. A refund waiting for
the manager is not counted (shown apart). The net is received minus given back.

**How the two pages reconcile**, per counter sale: received − given back at the counter =
``keeps − max(0, counter_given − allowed)``. The last term is the ledger's counter debt
(``SaleItem.counter_owed``, on « Créances » and the client's account): cash given back beyond
what the sale allows is given back here and owed there, so the net here plus the debt there
is what the sale keeps. The exceptions, documented: a voided sale is on no account (its debt,
were cash ever given back beyond its price rises, shows as a negative net here only); a sale
waiting for its price counts nothing on the ledger until corrected; a counter sale later put
on « Crédit » leaves this page while what went back on it stays (the only negative).

Not money: an invoice, a partner's ``RFND`` or ``AJUSTEMENT`` line (a change of what the partner
owes), a sale on « Crédit ». Everything is read as the sales stand today: a counter sale later
put on « Crédit » leaves the day it was received.

Every breakdown adds up exactly to the grand total (``Decimal``). Seven queries whatever the
period, each bounded by the period's dates (or by the sales those select).
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import Any, Final

from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session, aliased

from app.client_accounts import (
    METHOD_LABELS,
    STATE_COUNTED,
    SaleRow,
    Version,
    _counter_refunds,
    _ever_on_credit,
    _histories,
    _is_all_cancelled,
    _is_to_correct,
)
from app.client_ledger import SaleItem
from app.formatting import date_fr
from app.models import (
    AG_DIRECT,
    DECISION_APPROVE,
    ENTRY_AJUSTEMENT,
    SALE_ACTIVE,
    SALE_VOIDED,
    ClientAccountDecision,
    ClientPayment,
    ClientPaymentCancellation,
    ClientRefund,
    PartnerEntry,
    PartnerEntryDecision,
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
    # voided counter sales: what they received in the period beyond the cash given back on them
    voided_unrefunded: Apart = Apart()
    # the period's approved partner AJUSTEMENT lines, by sign (amounts positive): not money
    adjust_more: Apart = Apart()  # the partner owes more
    adjust_less: Apart = Apart()  # in the partner's favour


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
    counter = _counter_money(db, agency_id, start, end)
    for day, method, amount in counter.receipts:
        add(method, day, Figures(counter=amount))
    for day, method, amount in db.execute(
        select(PartnerPayment.paid_on, PartnerPayment.method, PartnerPayment.amount).where(
            PartnerPayment.agency_id == agency_id,
            PartnerPayment.paid_on >= start,
            PartnerPayment.paid_on <= end,
        )
    ):
        add(method, day, Figures(partner=amount))
    more, less = _adjustments(db, agency_id, start, end)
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
    return Received(
        start, end, by_method, by_day, total, cancelled, pending, counter.to_correct,
        voided_unrefunded=counter.voided, adjust_more=more, adjust_less=less,
    )  # fmt: skip


def _adjustments(db: Session, agency_id: int, start: date, end: date) -> tuple[Apart, Apart]:
    """The approved partner ``AJUSTEMENT`` lines dated in the period: (the partner owes more,
    in its favour), amounts positive. One query."""
    more, less = Apart(), Apart()
    for (amount,) in db.execute(
        select(PartnerEntry.amount)
        .join(
            PartnerEntryDecision,
            and_(
                PartnerEntryDecision.agency_id == PartnerEntry.agency_id,
                PartnerEntryDecision.entry_id == PartnerEntry.id,
            ),
        )
        .where(
            PartnerEntry.agency_id == agency_id,
            PartnerEntry.kind == ENTRY_AJUSTEMENT,
            PartnerEntry.entry_date >= start,
            PartnerEntry.entry_date <= end,
            PartnerEntryDecision.decision == DECISION_APPROVE,
        )
    ):
        if amount > 0:
            more = Apart(more.count + 1, more.amount + amount)
        else:
            less = Apart(less.count + 1, less.amount - amount)
    return more, less


@dataclass(frozen=True)
class _Counter:
    receipts: list[tuple[date, str, Decimal]]  # (day, method, amount) received in the period
    to_correct: Apart
    voided: Apart


def receipts(till: Sequence[Version], filed_on: date, total: Decimal) -> list[tuple[date, Decimal]]:
    """``(day, amount)`` of ``total``, the cash a counter sale received, spread on the days of
    its till (oldest first): the first price on the day the sale is filed under, then each
    price rise on the day it was saved (never before the sale's day), oldest first, each at
    most the rise, until ``total`` is spent. A rise ``total`` does not reach receives nothing;
    ``total`` beyond the sum of the rises is not spread (it has no day in the till)."""
    out: list[tuple[date, Decimal]] = []
    left = total
    for n, version in enumerate(till):
        step = version.pb if n == 0 else max(ZERO, version.pb - till[n - 1].pb)
        take = min(step, left)
        if take > 0:
            out.append((filed_on if n == 0 else max(version.day, filed_on), take))
            left -= take
    return out


def counter_total(item: SaleItem) -> Decimal:
    """What a counter sale received over its whole history, as the client ledger has it:
    what it keeps plus the counted cash given back on it at the counter that it allows
    (``keeps + min(counter_given, allowed)``). So, per sale, received minus given back at the
    counter is ``keeps - max(0, counter_given - allowed)``, the last term being the ledger's
    counter debt (``SaleItem.counter_owed``) whenever the ledger counts the sale."""
    return item.keeps + min(item.counter_given, item.allowed)


def _counter_money(db: Session, agency_id: int, start: date, end: date) -> _Counter:
    """The cash the counter sales received in the period (``counter_total`` spread by
    ``receipts``), the sales of the period holding a cancelled ticket, and what sales that keep
    nothing (voided, or every ticket cancelled) received day by day beyond that (left out of the
    totals). Three queries: the sales of the period, or with a version saved in it, then their
    versions, then the cash given back on them."""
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
        select(Sale.id, ReportDay.day, Sale.status, _Current.version_no,
               _Current.payment_method, _Current.pb, _Current.tickets)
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
    ids = query.with_only_columns(Sale.id)
    histories = _histories(db, agency_id, ids)
    given: dict[int, Decimal] = defaultdict(lambda: ZERO)
    for sale_id, amount, state, _day, _client, _counted in _counter_refunds(db, agency_id, ids):
        if sale_id is not None and state == STATE_COUNTED:
            given[int(sale_id)] += amount
    found: list[tuple[date, str, Decimal]] = []
    to_correct, voided = Apart(), Apart()
    for sale_id, day, status, number, method, pb, tickets in db.execute(query.order_by(Sale.id)):
        lines = lines_from_json(tickets)
        history = histories.get(int(sale_id), ())
        in_period = start <= day <= end
        if in_period and status == SALE_ACTIVE and _is_to_correct(lines):
            to_correct = Apart(to_correct.count + 1, to_correct.amount + pb)
        # the ledger's own reading of the sale (``SaleRow.item``, as every account reads it)
        item = SaleRow(
            sale_id=int(sale_id), version_no=number, day=day, tickets=(), pb=pb,
            payment_method=method, on_credit=False, to_correct=_is_to_correct(lines),
            owner=None, linked=False, waiting=None, all_cancelled=_is_all_cancelled(lines),
            voided=status == SALE_VOIDED, history=history, counter_given=given[int(sale_id)],
        ).item()  # fmt: skip
        till = [v for v in history if v.direct and v.counts]
        if tuple(v.pb for v in till) != item.till:
            raise ValueError("the till does not match the ledger's")  # a bug, never a wrong sum
        got = receipts(till, day, counter_total(item))
        found.extend((d, method, a) for d, a in got if start <= d <= end)
        if item.keeps == 0:  # voided or every ticket cancelled: the rest is listed apart
            full = receipts(till, day, item.rises)
            left_out = sum((a for d, a in full if start <= d <= end), ZERO) - sum(
                (a for d, a in got if start <= d <= end), ZERO
            )
            if left_out > 0:
                voided = Apart(voided.count + 1, voided.amount + left_out)
    return _Counter(found, to_correct, voided)


def _days(start: date, end: date) -> list[date]:
    return [start + timedelta(days=n) for n in range((end - start).days + 1)]


__all__ = ["COLUMNS", "Figures", "Line", "Received", "method_label", "money_received"]

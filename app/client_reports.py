"""The two documents the agency uses today (phase G, slice G4): « Factures impayées » and
« Situation de client ». Read only; the manager and the accountant only
(``permissions.can_record_client_payment``, the rule of G2 and G3: staff get ``AccountForbidden``
and a ``permission_denied`` audit event). P.B only, never a cost or a profit.

**« Factures impayées »** (``unpaid_invoices``): the live invoices of the agency that still ask
for money today, per client. What is owed is **today's** figure from the client's account
(``InvoiceView.remaining_today``, from the account's lines), never the printed total; the line of
a sale counted there only because it waits for a person (``provisional``) is left out, and a
sale said paid at the counter (``said_paid``) prints « Dite payée au comptoir ». An invoice to
cancel by a credit note (``InvoiceView.to_cancel``: it asks for what its sales no longer owe), or
whose cancellation waits for the manager, is shown apart under its own heading, out of every
total and of anything that looks like a reminder. A row asking more than its invoice printed
says so (``UnpaidRow.owes_more``), and « prix modifié » when the invoice's comparison with its
sales says a P.B changed. A fixed number of queries (``client_invoices.agency_invoices``, live
only: the accounts of the clients that have one, then the clients; those clients are read
once, with the invoices, and passed on as one bound value (``sql_ids.among``), never a list of
bound values; three more for the invoices asking more than printed, when there is one).

**« Situation de client »** (``client_situation``): one client's statement (its group: the
clients merged into it) over a period, from ``client_situation.situation``: the balance before,
every sale, payment, money given back and cancellation in date order with the running balance,
the balance after, and the client's live invoices. The balance always agrees with the account
(``compute_account``) as it is today, cut at the same date; today it is the account page's
balance (past periods are recomputed from the sales as they are now: ``RECOMPUTED_NOTE``). At
most ``MAX_LINES`` lines. A fixed number of queries.

Every query filters on the agency explicitly, on top of row-level security. Nothing here writes.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app import client_accounts as ca
from app import client_invoices as ci
from app.client_accounts import STATE_CANCELLED, STATE_COUNTED, ClientAccountError
from app.client_ledger import KIND_SALE, AccountTotals, PaymentItem
from app.client_situation import (
    MOVE_AT_COUNTER,
    MOVE_CANCELLATION,
    MOVE_COUNTER_DEBT,
    MOVE_OPENING,
    MOVE_OPENING_CANCELLED,
    MOVE_PAYMENT,
    MOVE_REFUND,
    MOVE_SALE,
    Entries,
    Movement,
    OpeningEntry,
    PaymentEntry,
    RefundEntry,
    SaleEntry,
    Situation,
    first_day,
    movements,
    situation,
)
from app.clock import utc_now
from app.formatting import date_fr
from app.models import CLIENT_DATE_FLOOR, Client, ClientInvoice, User
from app.partner_ledger import ZERO
from app.sql_ids import among

BAD_PERIOD = "La période se termine avant de commencer : choisissez d'autres dates."
FUTURE_END = "La fin de la période ne peut pas être après aujourd'hui."
MAX_LINES = 2000  # lines of one statement, on the page, the print and the Excel file
TOO_LONG = (
    "Plus de 2 000 lignes sur cette période : choisissez une période plus courte "
    "(une date de début plus récente)."
)
RECOMPUTED_NOTE = (
    "Les périodes passées sont recalculées à partir des ventes telles qu'elles sont "
    "aujourd'hui : un prix corrigé, une vente annulée ou déplacée plus tard change aussi les "
    "périodes d'avant."
)
_FLOOR = date.fromisoformat(CLIENT_DATE_FLOOR)
OWES_MORE = "reste plus élevé que sur la facture"
PRICE_CHANGED = "prix modifié"
# how ``client_invoices.differences`` starts the line of a sale whose P.B changed
_PRICE_DIFF = ci.DIFF_PRICE.split("{", 1)[0]
SAID_PAID = "Dite payée au comptoir : enregistrez le paiement reçu"


# --- « Factures impayées » ----------------------------------------------------------------------


@dataclass(frozen=True)
class UnpaidRow:
    """A live invoice as « Factures impayées » shows it, from the account today."""

    view: ci.InvoiceView
    paid: Decimal  # on its sales today (at the sale and by payments since)
    remaining: Decimal  # still owed on them today, the provisional lines left out
    days_overdue: int
    said_paid: bool  # a sale of it is said paid at the counter, nothing recorded
    provisional: int  # sales of it left out: counted there only while they wait

    @property
    def invoice(self) -> ClientInvoice:
        return self.view.invoice

    @property
    def owes_more(self) -> bool:
        """It asks today for more than the invoice printed as remaining: a price raised since,
        a payment it had counted cancelled, or an older credit sale linked to the client since
        that took a payment first (payments go to the oldest first). The totals use today's
        figure; the row says « reste plus élevé que sur la facture »."""
        return self.remaining > self.invoice.remaining

    @property
    def price_changed(self) -> bool:
        """The invoice's own comparison with its sales (``InvoiceView.differences``, read when
        the view carries its lines) says the P.B of one of them changed: « prix modifié »."""
        return any(d.startswith(_PRICE_DIFF) for _s, d in self.view.differences)

    @property
    def notes(self) -> tuple[str, ...]:
        """What the row says, in French (the Excel file; the pages say the same)."""
        out = [SAID_PAID] if self.said_paid else []
        if self.owes_more:
            out.append(OWES_MORE)
        if self.price_changed:
            out.append(PRICE_CHANGED)
        if self.provisional:
            out.append(
                "1 vente en attente de vérification non comptée"
                if self.provisional == 1
                else f"{self.provisional} ventes en attente de vérification non comptées"
            )
        return tuple(out)


@dataclass(frozen=True)
class UnpaidGroup:
    client: Client
    rows: tuple[UnpaidRow, ...]  # the oldest due first

    @property
    def total(self) -> Decimal:
        return sum((r.invoice.total for r in self.rows), ZERO)

    @property
    def paid(self) -> Decimal:
        return sum((r.paid for r in self.rows), ZERO)

    @property
    def remaining(self) -> Decimal:
        return sum((r.remaining for r in self.rows), ZERO)


@dataclass(frozen=True)
class UnpaidList:
    groups: tuple[UnpaidGroup, ...]  # by client name
    apart: tuple[tuple[UnpaidRow, Client], ...]  # to cancel, or a cancellation pending
    today: date

    @property
    def rows(self) -> tuple[UnpaidRow, ...]:
        return tuple(r for g in self.groups for r in g.rows)

    @property
    def total(self) -> Decimal:
        return sum((g.total for g in self.groups), ZERO)

    @property
    def paid(self) -> Decimal:
        return sum((g.paid for g in self.groups), ZERO)

    @property
    def remaining(self) -> Decimal:
        return sum((g.remaining for g in self.groups), ZERO)

    @property
    def overdue(self) -> int:
        return sum(1 for r in self.rows if r.days_overdue > 0)


def row_today(view: ci.InvoiceView, totals: AccountTotals | None, today: date) -> UnpaidRow:
    paid = remaining = ZERO
    said_paid = False
    skipped = 0
    for sale_id in view.sale_ids:
        line = None if totals is None else totals.line(KIND_SALE, sale_id)
        if line is None or not line.counted:
            continue
        if line.provisional:
            skipped += 1
            continue
        paid += line.at_sale + line.paid
        remaining += line.remaining
        said_paid = said_paid or line.said_paid
    # an invoice to cancel, or whose credit note waits, is never late: it must not be chased
    late = (today - view.invoice.due_on).days if view.overdue(today) else 0
    return UnpaidRow(view, paid, remaining, late, said_paid, skipped)


def is_apart(view: ci.InvoiceView) -> bool:
    """Not a reminder: to cancel by a credit note, or its cancellation waits for the manager."""
    return view.to_cancel or view.pending is not None


def _clients(db: Session, agency_id: int, owners: Iterable[int]) -> dict[int, Client]:
    """The clients ``owners`` (those that have a live invoice, read with the invoices): one
    query, their ids sent as one bound value (``sql_ids.among``), never a list of bound values
    that would grow with the agency's history."""
    return {
        c.id: c
        for c in db.scalars(
            select(Client).where(Client.agency_id == agency_id, among(Client.id, owners))
        )
    }


def _compared(
    db: Session,
    agency_id: int,
    live: list[ci.InvoiceView],
    accounts: Mapping[int, AccountTotals],
    day: date,
) -> list[ci.InvoiceView]:
    """``live``, the invoices that ask for more than they printed compared with their sales
    (``InvoiceView.differences``: « prix modifié »). Three queries when there is one (their
    lines, then their sales: every one counts on the account, so ``_sales_now`` never needs its
    query for a sale gone), none otherwise; only those invoices are read (a handful, whatever
    the history)."""
    wanted = [
        v for v in live if not is_apart(v) and row_today(v, accounts.get(v.owner), day).owes_more
    ]
    if not wanted:
        return live
    found = {v.invoice.id: v for v in ci._detailed(db, agency_id, wanted)}
    return [found.get(v.invoice.id, v) for v in live]


def unpaid_invoices(
    db: Session, actor: User, *, today: date | None = None, details: bool = True
) -> UnpaidList:
    """« Factures impayées » of the actor's agency on ``today``. ``details``: an invoice that
    asks for more than it printed is compared with its sales, to say « prix modifié » when a
    P.B changed (the page, the print and the Excel file); the home page and the chat show no
    flag and pass False."""
    ca._require(db, actor, "client_unpaid_invoices", utc_now(), None)
    agency_id = actor.agency_id
    day = today or utc_now().date()
    views, accounts = ci.agency_invoices(db, agency_id, live_only=True)
    live = [v for v in views if v.live]
    if details:
        live = _compared(db, agency_id, live, accounts, day)
    clients = _clients(db, agency_id, {v.owner for v in live}) if live else {}
    by_client: dict[int, list[UnpaidRow]] = defaultdict(list)
    apart: list[tuple[UnpaidRow, Client]] = []
    for v in live:
        client = clients.get(v.owner)
        if client is None:  # pragma: no cover - every invoice has a client of the agency
            continue
        row = row_today(v, accounts.get(v.owner), day)
        if is_apart(v):
            apart.append((row, client))
        elif row.remaining > 0:
            by_client[v.owner].append(row)
    groups = [
        UnpaidGroup(
            clients[owner], tuple(sorted(rows, key=lambda r: (r.invoice.due_on, r.invoice.seq)))
        )
        for owner, rows in by_client.items()
    ]
    groups.sort(key=lambda g: (g.client.name.casefold(), g.client.id))
    apart.sort(key=lambda x: (x[1].name.casefold(), x[0].invoice.seq))
    return UnpaidList(tuple(groups), tuple(apart), day)


# --- « Situation de client » ----------------------------------------------------------------------


@dataclass(frozen=True)
class SituationPage:
    acc: ca.ClientAccount
    situation: Situation
    invoices: tuple[ci.InvoiceView, ...]  # the live ones, newest first
    payments: Mapping[int, ca.Payment]
    refunds: Mapping[int, ca.Refund]
    today: date
    # no start was asked and the whole history holds more than MAX_LINES lines: the period
    # starts late enough to hold them
    narrowed: bool = False

    @property
    def client(self) -> Client:
        return self.acc.client

    def sale(self, sale_id: int) -> ca.SaleRow | None:
        return self.acc.sale(sale_id)

    @property
    def to_correct(self) -> tuple[ca.SaleRow, ...]:
        """Sales holding a cancelled ticket: no line until their price is corrected."""
        return tuple(s for s in self.acc.sales if s.to_correct)


def _day(moment: datetime) -> date:
    return moment.astimezone(UTC).date() if moment.tzinfo is not None else moment.date()


def _cancelled_on(payment: ca.Payment) -> date | None:
    """The day the payment's cancellation counted (the manager's decision, or the manager's
    own cancellation): None while the payment counts."""
    days = [
        _day(c.decision.created_at if c.decision is not None else c.row.created_at)
        for c in payment.cancellations
        if c.state == STATE_COUNTED
    ]
    return min(days) if days else None


def entries_of(acc: ca.ClientAccount) -> Entries:
    """The account as ``client_situation`` reads it: the very items of ``compute_account``."""
    payments = tuple(
        PaymentEntry(PaymentItem(p.row.id, p.row.paid_on, p.row.amount, p.chosen, p.counted,
                                 p.row.created_at),
                     _cancelled_on(p))
        for p in acc.payments
    )  # fmt: skip
    return Entries(
        sales=tuple(SaleEntry(s.item(), s.counter_refunds) for s in acc.sales),
        payments=payments,
        refunds=tuple(
            RefundEntry(item, r.counted_on)
            for r, item in zip(acc.refunds, ca._refund_items(acc.refunds), strict=True)
        ),
        openings=tuple(
            OpeningEntry(o.item(), o.cancelled_on, o.counted_on or o.row.as_of)
            for o in acc.openings
            if o.state in (STATE_COUNTED, STATE_CANCELLED)  # a cancelled one had counted
        ),
    )


def period(
    start: date | None, end: date | None, first: date | None, today: date
) -> tuple[date, date]:
    """The period asked for: by default from the first line of the account to today."""
    last = end or today
    if last > today:
        raise ClientAccountError(FUTURE_END)
    begin = max(start or min(first or last, last), _FLOOR)  # nothing is dated before the floor
    if begin > last:
        raise ClientAccountError(BAD_PERIOD)
    return begin, last


def client_situation(
    db: Session,
    actor: User,
    client_id: int,
    *,
    start: date | None = None,
    end: date | None = None,
    today: date | None = None,
) -> SituationPage:
    """« Situation de client » of an active client (``AccountConflict`` for a merged one, as
    the account page), over ``start`` to ``end`` (by default its whole history to today, or its
    last ``MAX_LINES`` lines when it holds more). A period asked with more than ``MAX_LINES``
    lines is refused (``TOO_LONG``)."""
    day = today or utc_now().date()
    acc = ca.get_account(db, actor, client_id)
    entries = entries_of(acc)
    begin, last = period(start, end, first_day(entries), day)
    narrowed = False
    if start is None:
        inside = [m for m in movements(entries) if begin <= m.day <= last]
        if len(inside) > MAX_LINES:  # start the day after the line before the last MAX_LINES
            # (the last day alone if it holds more: a default period is always shown)
            begin = min(inside[-MAX_LINES - 1].day + timedelta(days=1), inside[-1].day)
            narrowed = True
    found = situation(entries, begin, last)
    if len(found.movements) > MAX_LINES and not narrowed:
        raise ClientAccountError(TOO_LONG)
    live = tuple(v for v in ci.invoices_of(db, actor, acc) if v.live)
    return SituationPage(
        acc=acc,
        situation=found,
        invoices=live,
        payments={p.row.id: p for p in acc.payments},
        refunds={r.row.id: r for r in acc.refunds},
        today=day,
        narrowed=narrowed,
    )


def period_text(s: Situation) -> str:
    return f"du {date_fr(s.start)} au {date_fr(s.end)}"


MOVE_LABELS = {
    MOVE_SALE: "Vente",
    MOVE_AT_COUNTER: "Payé au comptoir le jour de la vente",
    MOVE_COUNTER_DEBT: "Rendu au comptoir au-delà de ce que la vente permet",
    MOVE_REFUND: "Remboursement (crédit rendu au client)",
    MOVE_PAYMENT: "Paiement reçu",
    MOVE_CANCELLATION: "Annulation du paiement",
    MOVE_OPENING: "Solde d'ouverture",
    MOVE_OPENING_CANCELLED: "Annulation du solde d'ouverture",
}
NOTE_PROVISIONAL = "provisoire : vente en attente de vérification"
NOTE_SAID_PAID = SAID_PAID
TO_CHECK = "vente à vérifier"  # in place of the tickets of a provisional sale, on a document


@dataclass(frozen=True)
class StatementLine:
    """One line of « Situation de client » as the page, the print and the Excel show it. The
    ``reference`` of a payment is its number, its method and what the person typed."""

    move: Movement
    label: str
    reference: str
    tickets: tuple[tuple[str, str], ...]  # (ticket number, passenger) of a sale's line
    sale_id: int | None
    notes: tuple[str, ...]
    to_check: bool = False  # a provisional sale on a document: « vente à vérifier », no ticket


def statement_lines(found: SituationPage, *, for_client: bool = False) -> list[StatementLine]:
    """The lines of the statement. ``for_client``: the printable page and the Excel file, which
    the client may receive: a provisional sale (waiting for a person to confirm its client, it
    may be someone else's) keeps its line and its amount, the balance must agree, but shows
    « vente à vérifier » instead of its tickets and passengers."""
    out: list[StatementLine] = []
    for m in found.situation.movements:
        notes = (*((NOTE_PROVISIONAL,) if m.provisional else ()),
                 *((NOTE_SAID_PAID,) if m.said_paid else ()))  # fmt: skip
        reference = ""
        tickets: tuple[tuple[str, str], ...] = ()
        sale_id: int | None = None
        hidden = False
        if m.kind in (MOVE_SALE, MOVE_AT_COUNTER, MOVE_COUNTER_DEBT):
            sale = found.sale(m.ref)
            hidden = for_client and m.provisional
            tickets = () if sale is None or hidden else sale.tickets
            sale_id = m.ref
        elif m.kind in (MOVE_PAYMENT, MOVE_CANCELLATION):
            p = found.payments.get(m.ref)
            if p is not None:
                method = ca.METHOD_LABELS.get(p.row.method, p.row.method)
                reference = " · ".join(x for x in (p.row.number, method, p.row.reference) if x)
        elif m.kind == MOVE_REFUND:
            r = found.refunds.get(m.ref)
            if r is not None:
                reference = ca.METHOD_LABELS.get(r.row.method, r.row.method)
        label = MOVE_LABELS[m.kind]
        if m.kind in (MOVE_OPENING, MOVE_OPENING_CANCELLED):
            opening = next((o for o in found.acc.openings if o.row.id == m.ref), None)
            if opening is not None:
                label = f"{label} au {date_fr(opening.row.as_of)}"
                if not for_client and opening.row.note:
                    reference = opening.row.note  # an internal note: never on a document
        out.append(StatementLine(m, label, reference, tickets, sale_id, notes, hidden))
    return out


__all__ = [
    "MAX_LINES",
    "OWES_MORE",
    "PRICE_CHANGED",
    "RECOMPUTED_NOTE",
    "TOO_LONG",
    "SituationPage",
    "StatementLine",
    "UnpaidGroup",
    "UnpaidList",
    "UnpaidRow",
    "client_situation",
    "entries_of",
    "is_apart",
    "period",
    "period_text",
    "row_today",
    "statement_lines",
    "unpaid_invoices",
]

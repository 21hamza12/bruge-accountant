"""« Ce qu'on nous doit, par ancienneté » (phase H, slice H2): what clients and partners owe the
agency on a day ``au``, spread by the age of each debt (0–15, 16–30, 31–60, over 60 days).
Read only; the manager and the accountant (``permissions.can_see_totals``: amounts owed are not
profit). P.B only: no cost, no profit, no margin.

**Clients.** Nothing is recomputed here: the accounts are those of « Comptes clients »
(``client_accounts._load`` over the whole agency, six queries), each one cut at ``au`` exactly as
« Situation de client » cuts it (``client_situation.as_of``), then ``client_ledger.compute_account``
spreads the payments as the account page does. Each open line (``Line.remaining``: a sale, the
cash given back at the counter beyond what a sale allows, money given back from the credit and
owed again) is aged from its own day. A client owing money has no credit (the ledger never keeps a
debt beside a credit), so its bands add up exactly to its balance; a client **in credit** is not
in the bands but listed apart (« Clients en crédit »: what the agency owes back). A merged client
counts on the client kept. A sale counted only because it waits for a person (``provisional``)
counts, as on the account page. « Dettes sans nom » (active credit sales with no client) is one
row, its sales aged from their day, as « Comptes clients » totals them.

**Partners.** The account of each partner (``partner_book``: closed periods from their snapshot,
open ones live). What the partner owes is the balance at the end of ``au``: the opening line
(when dated on or before ``au``), every sale, counted line and payment dated on or before it. The
ledger does not allocate payments, so the rule is first in, first out, as ``oldest_unpaid`` does:
the payments and the lines in the agency's favour pay the oldest debts first, so what is still
owed is the newest debts, each aged from its day (a sale's day, a line's day, the opening's day).
A partner whose balance is negative (the agency owes it) is not in the bands: it is listed apart
(« Ce que l'agence doit aux partenaires »), never netted. A line still waiting for a decision
counts for nothing, as on the account.

``Decimal`` only. A fixed number of queries whatever the number of clients and partners.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any, Final

from sqlalchemy import select
from sqlalchemy.orm import Session

from app import client_accounts as ca
from app import partner_book
from app.client_ledger import PaymentItem, compute_account
from app.client_reports import _cancelled_on
from app.client_situation import Entries, PaymentEntry, RefundEntry, SaleEntry, as_of
from app.models import Client, Partner
from app.partner_ledger import ZERO

BANDS: Final = (
    ("0-15", "0 à 15 jours", 0, 15),
    ("16-30", "16 à 30 jours", 16, 30),
    ("31-60", "31 à 60 jours", 31, 60),
    ("60+", "Plus de 60 jours", 61, None),
)
UNNAMED_LABEL: Final = "Dettes sans nom"
UNKNOWN_PARTNER: Final = "Partenaire inconnu"
UNKNOWN_CLIENT: Final = "Client inconnu"


def band_of(age_days: int) -> int:
    """The index in ``BANDS`` of a debt ``age_days`` old (0 on its own day)."""
    if age_days < 0:
        raise ValueError("a debt dated after the day asked is not owed yet")
    for i, (_key, _label, low, high) in enumerate(BANDS):
        if age_days >= low and (high is None or age_days <= high):
            return i
    raise AssertionError("unreachable")  # pragma: no cover


@dataclass(frozen=True)
class AgedRow:
    """One debtor: its amounts by band (in the order of ``BANDS``) and their total."""

    kind: str  # "client", "unnamed" or "partner"
    ref: int | None  # the client or partner id (None: « Dettes sans nom »)
    label: str
    code: str
    bands: tuple[Decimal, ...]
    oldest: date | None

    @property
    def total(self) -> Decimal:
        return sum(self.bands, ZERO)


@dataclass(frozen=True)
class Apart:
    """What the agency owes back (a client in credit, a partner whose balance is negative)."""

    ref: int
    label: str
    code: str
    amount: Decimal  # positive: what the agency owes


@dataclass(frozen=True)
class Table:
    rows: tuple[AgedRow, ...]
    apart: tuple[Apart, ...]

    @property
    def totals(self) -> tuple[Decimal, ...]:
        return tuple(sum((r.bands[i] for r in self.rows), ZERO) for i in range(len(BANDS)))

    @property
    def total(self) -> Decimal:
        return sum(self.totals, ZERO)

    @property
    def apart_total(self) -> Decimal:
        return sum((a.amount for a in self.apart), ZERO)


@dataclass(frozen=True)
class OwedReport:
    au: date
    today: date
    clients: Table
    partners: Table
    notes: tuple[str, ...] = field(default=())


def _spread(au: date, debts: Iterable[tuple[date, Decimal]]) -> tuple[tuple[Decimal, ...], date]:
    bands = [ZERO] * len(BANDS)
    days: list[date] = []
    for day, amount in debts:
        if amount <= 0:
            continue
        bands[band_of((au - day).days)] += amount
        days.append(day)
    return tuple(b.quantize(ZERO) for b in bands), min(days)


# --- clients ----------------------------------------------------------------------------------


def _entries(
    sales: Sequence[ca.SaleRow], payments: Sequence[ca.Payment], refunds: Sequence[ca.Refund]
) -> Entries:
    """The account as ``client_situation`` reads it (``client_reports.entries_of``, from the
    rows of the whole agency instead of one account)."""
    return Entries(
        sales=tuple(SaleEntry(s.item(), s.counter_refunds) for s in sales),
        payments=tuple(
            PaymentEntry(
                PaymentItem(p.row.id, p.row.paid_on, p.row.amount, p.chosen, p.counted),
                _cancelled_on(p),
            )
            for p in payments
        ),
        refunds=tuple(
            RefundEntry(item, r.counted_on)
            for r, item in zip(refunds, ca._refund_items(refunds), strict=True)
        ),
    )


def _client_table(db: Session, agency_id: int, au: date) -> Table:
    loaded = ca._load(db, agency_id, None)
    sales: dict[int | None, list[ca.SaleRow]] = defaultdict(list)
    for s in loaded.sales:
        sales[s.owner].append(s)
    payments: dict[int, list[ca.Payment]] = defaultdict(list)
    for p in loaded.payments:
        payments[p.owner].append(p)
    refunds: dict[int, list[ca.Refund]] = defaultdict(list)
    for r in loaded.refunds:
        refunds[r.owner].append(r)
    owners = {o for o in sales if o is not None} | set(payments) | set(refunds)
    owing: dict[int, tuple[tuple[Decimal, ...], date]] = {}
    credit: dict[int, Decimal] = {}
    for owner in owners:
        entries = _entries(sales.get(owner, []), payments.get(owner, []), refunds.get(owner, []))
        totals = compute_account(*as_of(entries, au))
        if totals.balance > 0:
            spread = _spread(au, ((x.day, x.remaining) for x in totals.lines if x.counted))
            if sum(spread[0], ZERO) != totals.balance:  # a bug, never a wrong report
                raise ValueError("the bands of a client do not add up to its balance")
            owing[owner] = spread
        elif totals.credit > 0:
            credit[owner] = totals.credit
    # every active client of the agency: one query, never a list of ids (it would grow)
    names = {
        int(i): (name, code)
        for i, name, code in db.execute(
            select(Client.id, Client.name, Client.code).where(
                Client.agency_id == agency_id, Client.merged_into_id.is_(None)
            )
        )
    }
    rows = [
        AgedRow("client", k, *names.get(k, (UNKNOWN_CLIENT, "")), bands=b, oldest=oldest)
        for k, (b, oldest) in owing.items()
    ]
    nameless = [(s.day, s.pb) for s in sales.get(None, []) if s.credit_sale and not s.to_correct]
    nameless = [(d, a) for d, a in nameless if d <= au and a > 0]
    if nameless:
        bands, oldest = _spread(au, nameless)
        rows.append(AgedRow("unnamed", None, UNNAMED_LABEL, "", bands, oldest))
    apart = tuple(
        sorted(
            (Apart(k, *names.get(k, (UNKNOWN_CLIENT, "")), amount=v) for k, v in credit.items()),
            key=lambda a: (-a.amount, a.label, a.ref),
        )
    )
    return Table(tuple(sorted(rows, key=_rank)), apart)


def _rank(row: AgedRow) -> tuple[Any, ...]:
    return (row.oldest or date.max, -row.total, row.label, row.ref or 0)


# --- partners ---------------------------------------------------------------------------------


def _money(raw: object) -> Decimal:
    return Decimal(str(raw))


def _movements(acc: partner_book.Account) -> tuple[list[tuple[date, Decimal]], Decimal]:
    """Every dated amount of the account: debts of the partner positive, payments and lines in
    its favour negative (the opening line on its day). Closed periods from their snapshot."""
    out: list[tuple[date, Decimal]] = []
    if acc.opening_entry is not None:
        out.append((acc.opening_entry.entry_date, acc.opening_entry.amount))
    for period in acc.periods:
        if period.closed:
            row = period.row
            snap: dict[str, Any] | None = None if row is None else row.snapshot
            if not snap:
                raise ValueError("a closed partner period has no snapshot")
            out += [(date.fromisoformat(s["day"]), _money(s["pb"])) for s in snap["sales"]]
            out += [
                (date.fromisoformat(e["date"]), _money(e["amount"]))
                for e in snap["entries"]
                if e.get("counted", True)
            ]
            out += [(date.fromisoformat(p["date"]), -_money(p["amount"])) for p in snap["payments"]]
            continue
        out += [(s.day, s.pb) for s in period.sales]
        out += [(e.entry.entry_date, e.entry.amount) for e in period.entries if e.counted]
        out += [(p.paid_on, -p.amount) for p in period.payments]
    return out, acc.balance


def partner_position(
    acc: partner_book.Account, au: date
) -> tuple[Decimal, list[tuple[date, Decimal]]]:
    """The balance of the account at the end of ``au`` and, when the partner owes, the debts
    still open (first in, first out: the newest debts, the oldest one cut to what remains)."""
    moves, _today_balance = _movements(acc)
    upto = [(d, a) for d, a in moves if d <= au]
    balance = sum((a for _d, a in upto), ZERO)
    if balance <= 0:
        return balance, []
    left = balance
    open_debts: list[tuple[date, Decimal]] = []
    for day, amount in sorted((m for m in upto if m[1] > 0), key=lambda m: m[0], reverse=True):
        take = min(left, amount)
        open_debts.append((day, take))
        left -= take
        if left == 0:
            break
    if left != 0:  # the debts always cover a positive balance: a bug, never a wrong report
        raise ValueError("the debts of a partner do not cover its balance")
    return balance, open_debts


def _partner_table(db: Session, agency_id: int, au: date, today: date) -> Table:
    found = list(
        db.scalars(
            select(Partner)
            .where(Partner.agency_id == agency_id)
            .order_by(Partner.name_key, Partner.id)
        )
    )
    loaded = partner_book._load(db, agency_id, [p.id for p in found], today, snapshots=True)
    rows: list[AgedRow] = []
    apart: list[Apart] = []
    for partner in found:
        acc = partner_book._assemble(partner, loaded, today)
        balance, debts = partner_position(acc, au)
        label = partner.name or UNKNOWN_PARTNER
        if balance > 0:
            bands, oldest = _spread(au, debts)
            rows.append(AgedRow("partner", partner.id, label, "", bands, oldest))
        elif balance < 0:
            apart.append(Apart(partner.id, label, "", -balance))
    apart.sort(key=lambda a: (-a.amount, a.label, a.ref))
    return Table(tuple(sorted(rows, key=_rank)), tuple(apart))


def owed_report(db: Session, agency_id: int, au: date, today: date) -> OwedReport:
    """The report of ``agency_id`` on ``au`` (today or earlier: the caller checks it)."""
    if au > today:
        raise ValueError("the day asked is after today")
    return OwedReport(
        au=au,
        today=today,
        clients=_client_table(db, agency_id, au),
        partners=_partner_table(db, agency_id, au, today),
    )


__all__ = ["BANDS", "AgedRow", "Apart", "OwedReport", "Table", "band_of", "owed_report"]

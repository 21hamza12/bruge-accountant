"""« Situation de client » (phase G, slice G4): one client's statement over a period. Pure
functions, no database.

**What it must agree with.** The balance of ``client_ledger.compute_account``: at any date ``D``
the statement's running balance is the account computed over what was there on ``D`` (``as_of``):
the sales of a day up to ``D``, the cash given back at the counter on them that counted by ``D``,
the payments received up to ``D`` (a payment counts until its cancellation counted), the money
given back from the credit that counted by ``D``. Money given back counts, as a cancellation
does, on the day it counted: the manager's approval when it needed one, else the day it was
entered (never before its own typed day); so a statement of a closed period printed before an
approval, or before money given back was entered with a past date, and one printed after agree.
Today,
that is the account page's balance. ``situation`` checks both ends of the period against it and
raises on a mismatch (a bug, never a wrong statement).

**What it does not freeze.** The sales are read as they are today: a price corrected, a sale
cancelled or moved to another client later changes the periods before it too (the pages say
so). The statement agrees with the account as it is now, at every date; it is not a copy of
what an earlier print showed.

**Why the running balance works.** The account's balance is a sum, whatever the spread of the
payments (``owed - paid at the sale - payments``), so each line of the statement moves it by
its own amount:

* a **sale**: its P.B (debit), and for a counter sale the same P.B paid at the sale (credit);
* **cash given back at the counter** beyond what the sale allows (``SaleItem.counter_owed``):
  each counted refund on the sale, on any client, moves the debt from what was given back before
  it to what is given back after it (debit); within what the sale allows it moves nothing and is
  not a line;
* money **given back from the credit** (debit), on the day it counted;
* a **payment** (credit), and its **cancellation** on the day it counted (debit);
* an **opening balance** (G6, decision 32: what the client owed before the application, one
  total; « Solde d'ouverture au <as_of> ») on the day it started to count (debit), never before
  ``as_of``: the manager's entry, or the manager's approval of the accountant's, as a refund
  (``OpeningEntry.day``), so a period already printed never changes when it is approved; the
  first line of that day; when the manager cancels
  it, « Annulation du solde d'ouverture » on the day of the cancellation (credit), the last line
  of that day. A period starting after ``as_of`` carries it in the balance before, like any
  other line, so it is never counted twice. Only an opening balance that counts or counted is
  here: one waiting for the manager, or refused, counts for nothing.

A sale holding a cancelled ticket (decision 31) counts nothing until its price is corrected: it
is no line here (the page lists it apart). A sale counted only because it waits for a person is
``provisional``; a credit sale said paid at the counter carries ``said_paid``.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date, timedelta
from decimal import Decimal
from typing import Final

from app.client_ledger import OpeningItem, PaymentItem, RefundItem, SaleItem, compute_account
from app.partner_ledger import ZERO

MOVE_SALE: Final = "sale"
MOVE_AT_COUNTER: Final = "at_counter"  # a counter sale paid that day
MOVE_COUNTER_DEBT: Final = "counter_debt"  # cash given back beyond what the sale allows
MOVE_REFUND: Final = "refund"  # given back from the credit
MOVE_PAYMENT: Final = "payment"
MOVE_CANCELLATION: Final = "cancellation"  # of a payment
MOVE_OPENING: Final = "opening"  # an opening balance (G6)
MOVE_OPENING_CANCELLED: Final = "opening_cancelled"  # the manager cancelled it
_ORDER = {
    MOVE_OPENING: -1,  # what was owed before: first on its day
    MOVE_SALE: 0,
    MOVE_AT_COUNTER: 1,
    MOVE_COUNTER_DEBT: 2,
    MOVE_PAYMENT: 3,  # before the money given back from the credit on the same day: the
    MOVE_REFUND: 4,  # running balance never shows a debt the client did not have
    MOVE_CANCELLATION: 5,
    MOVE_OPENING_CANCELLED: 6,
}


@dataclass(frozen=True)
class SaleEntry:
    """A sale of the account (``item`` as ``compute_account`` takes it today) and the counted
    cash given back at the counter on it, on any client: ``(the day it counted, amount)``."""

    item: SaleItem
    counter: tuple[tuple[date, Decimal], ...] = ()


@dataclass(frozen=True)
class PaymentEntry:
    """A payment and the day its cancellation counted (None: it counts today)."""

    item: PaymentItem
    cancelled_on: date | None = None


@dataclass(frozen=True)
class RefundEntry:
    """Money given back (``item`` as ``compute_account`` takes it today) and the day it counted:
    the manager's approval when it needed one, else the day it was entered
    (``client_accounts.counted_day``; None: its own day)."""

    item: RefundItem
    counted_on: date | None = None

    @property
    def day(self) -> date:
        """The day it counts from (never before its own day)."""
        return max(self.counted_on or self.item.day, self.item.day)


@dataclass(frozen=True)
class OpeningEntry:
    """An opening balance that counts or counted, the day its cancellation counted (None: it
    counts today) and the day it started to count (``client_accounts.Opening.counted_on``;
    None: its own day ``as_of``). Its debt keeps the age of ``as_of`` everywhere else."""

    item: OpeningItem
    cancelled_on: date | None = None
    counted_on: date | None = None

    @property
    def day(self) -> date:
        """The day it counts from on the statement (never before ``as_of``)."""
        return max(self.counted_on or self.item.day, self.item.day)


@dataclass(frozen=True)
class Entries:
    sales: tuple[SaleEntry, ...]
    payments: tuple[PaymentEntry, ...]
    refunds: tuple[RefundEntry, ...]  # as the account counts them today
    openings: tuple[OpeningEntry, ...] = ()


@dataclass(frozen=True)
class Movement:
    day: date
    kind: str
    ref: int  # the sale, payment, refund or opening balance id
    debit: Decimal = ZERO  # what it adds to the debt
    credit: Decimal = ZERO
    balance: Decimal = ZERO  # the running balance after it (positive: the client owes)
    provisional: bool = False
    said_paid: bool = False

    @property
    def order(self) -> tuple[date, int, int]:
        return self.day, _ORDER[self.kind], self.ref


@dataclass(frozen=True)
class Situation:
    start: date
    end: date
    opening: Decimal  # the balance at the end of the day before ``start``
    movements: tuple[Movement, ...]  # of the period, in date order
    closing: Decimal  # the balance at the end of ``end``
    debits: Decimal
    credits: Decimal


def as_of(
    entries: Entries, day: date
) -> tuple[list[SaleItem], list[PaymentItem], list[RefundItem]]:
    """What ``compute_account`` reads for the account as it stood at the end of ``day``."""
    sales = [
        replace(
            s.item,
            counter_given=sum((a for d, a in s.counter if d <= day), ZERO),
        )
        for s in entries.sales
        if s.item.day <= day
    ]
    payments = [
        p.item if p.cancelled_on is None else replace(p.item, counted=p.cancelled_on > day)
        for p in entries.payments
        if p.item.day <= day
    ]
    refunds = [
        replace(r.item, counted=r.item.counted and r.day <= day)
        for r in entries.refunds
        if r.item.day <= day
    ]
    return sales, payments, refunds


def openings_as_of(entries: Entries, day: date) -> list[OpeningItem]:
    """The opening balances that counted at the end of ``day``."""
    return [
        o.item
        for o in entries.openings
        if o.day <= day and (o.cancelled_on is None or o.cancelled_on > day)
    ]


def balance_at(entries: Entries, day: date) -> Decimal:
    """The account's balance at the end of ``day`` (``compute_account`` over ``as_of``)."""
    return compute_account(*as_of(entries, day), openings=openings_as_of(entries, day)).balance


def _sale_moves(entry: SaleEntry) -> list[Movement]:
    s = entry.item
    if not s.counted:
        return []  # its price waits (decision 31): it counts nothing
    mark = Movement(s.day, MOVE_SALE, s.sale_id, provisional=s.provisional, said_paid=s.said_paid)
    out = [replace(mark, debit=s.pb)]
    if not s.credit_sale:
        out.append(replace(mark, kind=MOVE_AT_COUNTER, credit=s.pb))
    given = ZERO
    for day, amount in sorted(entry.counter):
        before = max(ZERO, given - s.allowed)
        given += amount
        opened = max(ZERO, given - s.allowed) - before
        if opened > 0:
            out.append(replace(mark, day=max(day, s.day), kind=MOVE_COUNTER_DEBT, debit=opened))
    return out


def movements(entries: Entries) -> list[Movement]:
    """Every line of the account's history, in date order (no running balance)."""
    out: list[Movement] = []
    for entry in entries.sales:
        out += _sale_moves(entry)
    for p in entries.payments:
        if not p.item.counted and p.cancelled_on is None:
            continue  # not counted and no day of cancellation: never counted
        out.append(Movement(p.item.day, MOVE_PAYMENT, p.item.payment_id, credit=p.item.amount))
        if p.cancelled_on is not None:
            day = max(p.cancelled_on, p.item.day)
            out.append(Movement(day, MOVE_CANCELLATION, p.item.payment_id, debit=p.item.amount))
    for r in entries.refunds:
        if r.item.counted and not r.item.at_counter:
            out.append(Movement(r.day, MOVE_REFUND, r.item.refund_id, debit=r.item.amount))
    for o in entries.openings:
        out.append(Movement(o.day, MOVE_OPENING, o.item.opening_id, debit=o.item.amount))
        if o.cancelled_on is not None:
            day = max(o.cancelled_on, o.day)
            out.append(
                Movement(day, MOVE_OPENING_CANCELLED, o.item.opening_id, credit=o.item.amount)
            )
    return sorted(out, key=lambda m: m.order)


def first_day(entries: Entries) -> date | None:
    found = movements(entries)
    return found[0].day if found else None


def situation(entries: Entries, start: date, end: date) -> Situation:
    """The statement of the period ``start`` to ``end`` (both included): the balance before,
    every line with the running balance, the balance after. Checked against
    ``compute_account`` at both ends (``ValueError`` on a mismatch)."""
    if start > end:
        raise ValueError("the period ends before it starts")
    every = movements(entries)
    opening = sum((m.debit - m.credit for m in every if m.day < start), ZERO)
    running = opening
    shown: list[Movement] = []
    for m in every:
        if start <= m.day <= end:
            running += m.debit - m.credit
            shown.append(replace(m, balance=running.quantize(ZERO)))
    closing = running.quantize(ZERO)
    if opening != balance_at(entries, start - timedelta(days=1)) or closing != balance_at(
        entries, end
    ):
        raise ValueError("the statement does not add up")  # a bug, never a wrong statement
    return Situation(
        start=start,
        end=end,
        opening=opening.quantize(ZERO),
        movements=tuple(shown),
        closing=closing,
        debits=sum((m.debit for m in shown), ZERO).quantize(ZERO),
        credits=sum((m.credit for m in shown), ZERO).quantize(ZERO),
    )


__all__ = [
    "MOVE_AT_COUNTER",
    "MOVE_CANCELLATION",
    "MOVE_COUNTER_DEBT",
    "MOVE_OPENING",
    "MOVE_OPENING_CANCELLED",
    "MOVE_PAYMENT",
    "MOVE_REFUND",
    "MOVE_SALE",
    "Entries",
    "Movement",
    "OpeningEntry",
    "PaymentEntry",
    "RefundEntry",
    "SaleEntry",
    "Situation",
    "as_of",
    "balance_at",
    "first_day",
    "movements",
    "openings_as_of",
    "situation",
]

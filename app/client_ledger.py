"""A client's account (phase G, slice G2): the arithmetic. Pure functions, no database.

**Two kinds of sale**, decided from all its direct versions (``SaleItem.history``):

* **a counter sale**: never on « Crédit ». It is paid in full at the sale (``at_sale``): it never
  waits for money and never takes any;
* **a credit sale**: on « Crédit » in at least one version, whatever its method now. It is owed
  at its current P.B and paid only by recorded payments: its method never counts as money. If
  its method is now not « Crédit » (``SaleItem.said_paid``), the sale says it was paid at the
  counter but nothing was recorded: its line is flagged and ``provisional`` (a reminder leaves
  it out), and it still counts in the balance until a payment is recorded or the sale is
  corrected.

**What is owed** (positive = the client owes the agency): every counted sale at its P.B; an
**opening line** (G5: the old software's unpaid invoices on the switch-over day), owed like the
oldest sale; money **given back from the credit** (``RefundItem``, counted once approved), owed
back like a sale, so it takes the credit it gives back. Cash given back **at the counter** for a
counter sale (``at_counter``) is a record: it moves no balance.

**What may be given back** (checked when it is asked and again when the manager approves):

* at the counter, for a counter sale (``counter_room``): the highest P.B it ever had, minus
  what it keeps (``SaleItem.keeps``: its current P.B; nothing once voided or once every ticket
  is cancelled, decision 31), minus everything already given back on it or waiting. The manager
  alone may go beyond, up to the sum of every price rise it ever had (``SaleItem.rises``: its
  first P.B plus each later increase), for a price that went down, up and down again. A credit
  sale gives nothing back at the counter;
* from the credit (``refundable_credit``): the credit, less the refunds still waiting, less
  what a credit sale waiting for its price could still take (``AccountTotals.held_for_prices``:
  at most its P.B, since its corrected price is at most that).

A sale counted on this account only because it **waits** for a person (its former or suggested
client) is ``provisional``, and so is its line.

A **sale holding a cancelled ticket** (decision 31: the agency gives the client the money back,
and one P.B covers every ticket) is ``to_correct``: it counts nothing at all until its price is
corrected, and it is listed apart so it is never lost (``KEEP_PRICE_WITH_CANCELLED`` is the one
place of that rule).

**The spread.** Payments are taken in order (date, then id). First every payment pays the sales
the accountant ticked on it (oldest first among them, each up to what it still owes); then
whatever every payment has left pays the oldest unpaid lines first. What is left after that is
the **credit**. So a choice only says which sales are paid first, never how much is paid, and a
credit and a debt never stand side by side.

The balance is ``owed - paid at the sale - payments``; it always equals the sum of what every
line still owes minus the credit (checked: a mismatch raises, it would be a bug).

Amounts are ``Decimal`` with at most two decimals, never ``float``: anything else raises
(``TypeError`` for a wrong type, ``ValueError`` for a wrong value).
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from datetime import date
from decimal import Decimal
from typing import Final

from app.partner_ledger import ZERO, _money

KIND_OPENING: Final = "opening"
KIND_SALE: Final = "sale"
KIND_REFUND: Final = "refund"
_RANK = {KIND_OPENING: 0, KIND_SALE: 1, KIND_REFUND: 2}  # the same day: oldest kind first
# Decision 31 for the client account: False leaves a direct sale holding a cancelled ticket out
# of the balance until its price is corrected (as the reports do); True would count its P.B as
# typed.
KEEP_PRICE_WITH_CANCELLED: Final = False


@dataclass(frozen=True)
class SaleItem:
    """A direct sale of the account, its current version, and its earlier direct versions."""

    sale_id: int
    day: date
    pb: Decimal
    on_credit: bool  # its payment method now is « Crédit »
    to_correct: bool = False  # it holds a cancelled ticket (decision 31)
    provisional: bool = False  # counted here only because it waits (former/suggested client)
    all_cancelled: bool = False  # every ticket of it is cancelled (decision 31)
    voided: bool = False  # for ``counter_room`` only: a voided sale is on no account
    # (P.B, on « Crédit ») of each earlier version while it was direct, oldest first
    before: tuple[tuple[Decimal, bool], ...] = ()

    @property
    def history(self) -> tuple[tuple[Decimal, bool], ...]:
        return (*self.before, (self.pb, self.on_credit))

    @property
    def credit_sale(self) -> bool:
        """On « Crédit » in at least one version: paid only by recorded payments."""
        return any(on_credit for _pb, on_credit in self.history)

    @property
    def said_paid(self) -> bool:
        """A credit sale whose method now says it was paid at the counter: nothing recorded."""
        return self.credit_sale and not self.on_credit

    @property
    def counted(self) -> bool:
        return not self.voided and (KEEP_PRICE_WITH_CANCELLED or not self.to_correct)

    @property
    def highest(self) -> Decimal:
        """The highest P.B it ever had."""
        return max(pb for pb, _c in self.history)

    @property
    def rises(self) -> Decimal:
        """Its first P.B plus every later increase: the most it can ever have been paid."""
        prices = [pb for pb, _c in self.history]
        ups = (max(ZERO, b - a) for a, b in zip(prices, prices[1:], strict=False))
        return prices[0] + sum(ups, ZERO)

    @property
    def keeps(self) -> Decimal:
        """What it still keeps: nothing once voided or once every ticket is cancelled, else its
        P.B (also while its price waits: the P.B covers every ticket)."""
        return ZERO if self.voided or self.all_cancelled else self.pb


@dataclass(frozen=True)
class OpeningItem:
    """An unpaid invoice of the old software on the switch-over day (G5)."""

    opening_id: int
    day: date
    amount: Decimal


@dataclass(frozen=True)
class PaymentItem:
    payment_id: int
    day: date
    amount: Decimal
    chosen: tuple[int, ...] = ()  # the sales ticked, not withdrawn
    counted: bool = True  # False once its cancellation counts


@dataclass(frozen=True)
class RefundItem:
    refund_id: int
    day: date
    amount: Decimal
    counted: bool = True  # False while it waits for the manager, or once rejected
    at_counter: bool = False  # given back for a counter sale: moves nothing
    sale_id: int | None = None


@dataclass(frozen=True)
class Line:
    """One thing owed: its price, what was paid at the sale, what payments paid since, and what
    is still owed (``at_sale + paid + remaining == price`` for a counted line)."""

    kind: str
    item_id: int
    day: date
    price: Decimal
    at_sale: Decimal
    paid: Decimal
    remaining: Decimal
    counted: bool = True
    refunded_at_counter: Decimal = ZERO
    # counted here only because the sale waits for a person, or it says it was paid at the
    # counter while nothing was recorded: a reminder leaves it out
    provisional: bool = False
    said_paid: bool = False  # « Dite payée au comptoir : enregistrez le paiement reçu »

    @property
    def key(self) -> tuple[str, int]:
        return self.kind, self.item_id


@dataclass(frozen=True)
class Allocation:
    payment_id: int
    kind: str
    item_id: int
    amount: Decimal
    chosen: bool  # paid because it was ticked


@dataclass(frozen=True)
class AccountTotals:
    lines: tuple[Line, ...]  # oldest first, the sales to correct included (not counted)
    allocations: tuple[Allocation, ...]
    unspent: dict[int, Decimal] = field(default_factory=dict)  # payment id: what it has left
    owed_total: Decimal = ZERO
    at_sale_total: Decimal = ZERO
    payments_total: Decimal = ZERO
    counter_refunds_total: Decimal = ZERO
    remaining_total: Decimal = ZERO
    credit: Decimal = ZERO
    balance: Decimal = ZERO
    oldest_unpaid: date | None = None
    # the part of the credit a credit sale waiting for its price could still take
    held_for_prices: Decimal = ZERO

    @property
    def to_correct(self) -> tuple[Line, ...]:
        return tuple(x for x in self.lines if not x.counted)

    @property
    def said_paid(self) -> tuple[Line, ...]:
        return tuple(x for x in self.lines if x.said_paid and x.counted)

    def line(self, kind: str, item_id: int) -> Line | None:
        return next((x for x in self.lines if x.key == (kind, item_id)), None)


@dataclass
class _Open:
    kind: str
    item_id: int
    day: date
    price: Decimal
    at_sale: Decimal
    counted: bool
    paid: Decimal = ZERO
    counter: Decimal = ZERO
    provisional: bool = False
    said_paid: bool = False

    @property
    def remaining(self) -> Decimal:
        return self.price - self.at_sale - self.paid if self.counted else ZERO

    @property
    def order(self) -> tuple[date, int, int]:
        return self.day, _RANK[self.kind], self.item_id


def _unique(ids: Iterable[int], what: str) -> None:
    seen: set[int] = set()
    for item_id in ids:
        if item_id in seen:
            raise ValueError(f"{what} {item_id} is given twice")
        seen.add(item_id)


def _positive(value: Decimal, what: str) -> Decimal:
    if _money(value, what) <= 0:
        raise ValueError(f"{what} must be positive")
    return value


def _check_sale(sale: SaleItem) -> None:
    for pb, _c in sale.history:
        if _money(pb, "a sale's P.B") < 0:
            raise ValueError("a sale's P.B cannot be negative")


def counter_room(sale: SaleItem, given_back: Decimal, *, beyond: bool = False) -> Decimal:
    """What may still be given back at the counter for ``sale`` once ``given_back`` (counted and
    waiting together, on every account) is: its highest P.B minus what it keeps minus what was
    given back; ``beyond`` (the manager, confirming): up to the sum of its price rises instead.
    Nothing for a credit sale."""
    _money(given_back, "what was given back")
    _check_sale(sale)
    if sale.credit_sale:
        return ZERO
    ceiling = sale.rises if beyond else sale.highest
    return max(ZERO, ceiling - sale.keeps - given_back)


def refundable_credit(totals: AccountTotals, waiting: Decimal) -> Decimal:
    """The credit that may be given back, once the refunds from the credit that ``waiting``
    for the manager are counted, and less what a credit sale waiting for its price could still
    take (``AccountTotals.held_for_prices``)."""
    _money(waiting, "what waits")
    return max(ZERO, totals.credit - totals.held_for_prices - waiting)


def _lines(
    sales: list[SaleItem], openings: list[OpeningItem], refunds: list[RefundItem]
) -> list[_Open]:
    _unique((s.sale_id for s in sales), "the sale")
    _unique((o.opening_id for o in openings), "the opening line")
    _unique((r.refund_id for r in refunds), "the refund")
    given: dict[int, Decimal] = {}
    for r in refunds:
        _positive(r.amount, "a refund")
        if r.counted and r.at_counter and r.sale_id is not None:
            given[r.sale_id] = given.get(r.sale_id, ZERO) + r.amount
    lines: list[_Open] = []
    for s in sales:
        if s.voided:
            raise ValueError("a voided sale is on no account")
        _check_sale(s)
        at_sale = s.pb if s.counted and not s.credit_sale else ZERO
        lines.append(
            _Open(
                KIND_SALE, s.sale_id, s.day, s.pb, at_sale, s.counted,
                counter=given.get(s.sale_id, ZERO), provisional=s.provisional or s.said_paid,
                said_paid=s.said_paid,
            )
        )  # fmt: skip
    for o in openings:
        amount = _positive(o.amount, "an opening line")
        lines.append(_Open(KIND_OPENING, o.opening_id, o.day, amount, ZERO, True))
    for r in refunds:
        if r.counted and not r.at_counter:
            lines.append(_Open(KIND_REFUND, r.refund_id, r.day, r.amount, ZERO, True))
    lines.sort(key=lambda x: x.order)
    return lines


def compute_account(
    sales: Iterable[SaleItem],
    payments: Iterable[PaymentItem],
    refunds: Iterable[RefundItem],
    *,
    openings: Iterable[OpeningItem] = (),
) -> AccountTotals:
    """The account of one client (or of the clients merged into one): see the module docstring.
    The order of the rows given changes nothing."""
    sale_rows, payment_rows, refund_rows = list(sales), list(payments), list(refunds)
    lines = _lines(sale_rows, list(openings), refund_rows)
    by_key = {(x.kind, x.item_id): x for x in lines}
    counter_total = sum((r.amount for r in refund_rows if r.counted and r.at_counter), ZERO)
    _unique((p.payment_id for p in payment_rows), "the payment")
    for p in payment_rows:
        _positive(p.amount, "a payment")
    counted = sorted((p for p in payment_rows if p.counted), key=lambda p: (p.day, p.payment_id))
    left = {p.payment_id: p.amount for p in counted}
    allocations: list[Allocation] = []

    def take(p: PaymentItem, target: _Open, chosen: bool) -> None:
        amount = min(left[p.payment_id], target.remaining)
        if amount <= 0:
            return
        target.paid += amount
        left[p.payment_id] -= amount
        allocations.append(Allocation(p.payment_id, target.kind, target.item_id, amount, chosen))

    for p in counted:  # the sales ticked first
        ticked = (by_key.get((KIND_SALE, sale_id)) for sale_id in set(p.chosen))
        for target in sorted((t for t in ticked if t is not None), key=lambda x: x.order):
            take(p, target, True)
    cursor = 0  # then the oldest unpaid lines, with what every payment has left
    for p in counted:
        while left[p.payment_id] > 0 and cursor < len(lines):
            if lines[cursor].remaining <= 0:
                cursor += 1
                continue
            take(p, lines[cursor], False)
    totals = _totals(lines, allocations, left, counted, counter_total)
    # A credit sale waiting for its price may still take, once corrected, at most its P.B.
    waits = sum((s.pb for s in sale_rows if s.credit_sale and not s.counted), ZERO)
    return replace(totals, held_for_prices=min(totals.credit, waits).quantize(ZERO))


def _totals(
    lines: list[_Open],
    allocations: list[Allocation],
    left: dict[int, Decimal],
    counted: list[PaymentItem],
    counter_total: Decimal,
) -> AccountTotals:
    owed = sum((x.price for x in lines if x.counted), ZERO)
    at_sale = sum((x.at_sale for x in lines), ZERO)
    paid = sum((p.amount for p in counted), ZERO)
    remaining = sum((x.remaining for x in lines), ZERO)
    credit = sum(left.values(), ZERO)
    balance = owed - at_sale - paid
    if balance != remaining - credit or (credit > 0 and remaining > 0):
        raise ValueError("the client account does not add up")  # a bug, never a wrong balance
    unpaid = [x.day for x in lines if x.remaining > 0]
    frozen = tuple(
        Line(
            kind=x.kind, item_id=x.item_id, day=x.day, price=x.price, at_sale=x.at_sale,
            paid=x.paid, remaining=x.remaining, counted=x.counted, refunded_at_counter=x.counter,
            provisional=x.provisional, said_paid=x.said_paid,
        )
        for x in lines
    )  # fmt: skip
    return AccountTotals(
        lines=frozen,
        allocations=tuple(allocations),
        unspent={pid: amount.quantize(ZERO) for pid, amount in left.items() if amount > 0},
        owed_total=owed.quantize(ZERO),
        at_sale_total=at_sale.quantize(ZERO),
        payments_total=paid.quantize(ZERO),
        counter_refunds_total=counter_total.quantize(ZERO),
        remaining_total=remaining.quantize(ZERO),
        credit=credit.quantize(ZERO),
        balance=balance.quantize(ZERO),
        oldest_unpaid=min(unpaid) if unpaid else None,
    )

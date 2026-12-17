"""A client's account (phase G, slice G2): the arithmetic. Pure functions, no database.

**What is owed** (plan 17, §3; positive = the client owes the agency):

* every counted **sale**, at its P.B. A sale whose payment method is not « Crédit » is paid in
  full that day (``at_sale``): it never waits for money and never takes any;
* an **opening line** (G5: the old software's unpaid invoices on the switch-over day), owed like
  the oldest sale;
* money **given back** to the client from the account (``RefundItem``, counted once approved):
  it is owed back like a sale, so it takes the credit it gives back. Money given back **at the
  counter** for a sale paid there (``at_counter``) moves nothing: the cash was paid at the sale
  and the corrected P.B already says what is kept. It is shown on that sale.

A **sale holding a cancelled ticket** (decision 31: the agency gives the client the money back,
and one P.B covers every ticket, so the application cannot know what is still owed) is
``to_correct``: it counts nothing at all (neither its P.B nor what was paid at the sale) until
its price is corrected, and it is listed apart so it is never lost (``KEEP_PRICE_WITH_CANCELLED``
is the one place of that rule).

**The spread.** Payments are taken in order (date, then id). First every payment pays the sales
the accountant ticked on it (oldest first among them, each up to what it still owes); then
whatever every payment has left pays the oldest unpaid lines first. What is left after that is
the **credit**. So a choice only says which sales are paid first, never how much is paid; a
sale corrected, voided or moved away rebalances the account by itself (a choice on a sale no
longer counted is ignored), and a credit and a debt never stand side by side.

The balance is ``owed - paid at the sale - payments``; it always equals the sum of what every
line still owes minus the credit (checked: a mismatch raises, it would be a bug).

Amounts are ``Decimal`` with at most two decimals, never ``float``: anything else raises
(``TypeError`` for a wrong type, ``ValueError`` for a wrong value).
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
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
    """An active direct sale of the account, its current version."""

    sale_id: int
    day: date
    pb: Decimal
    on_credit: bool  # payment method « Crédit »: owed until paid
    to_correct: bool = False  # it holds a cancelled ticket (decision 31)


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
    at_counter: bool = False  # given back for a sale paid at the counter: moves nothing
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

    @property
    def to_correct(self) -> tuple[Line, ...]:
        return tuple(x for x in self.lines if not x.counted)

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


def _lines(
    sales: Iterable[SaleItem], openings: Iterable[OpeningItem], refunds: Iterable[RefundItem]
) -> tuple[list[_Open], list[RefundItem]]:
    sale_rows, opening_rows, refund_rows = list(sales), list(openings), list(refunds)
    _unique((s.sale_id for s in sale_rows), "the sale")
    _unique((o.opening_id for o in opening_rows), "the opening line")
    _unique((r.refund_id for r in refund_rows), "the refund")
    lines: list[_Open] = []
    for s in sale_rows:
        if _money(s.pb, "a sale's P.B") < 0:
            raise ValueError("a sale's P.B cannot be negative")
        counted = KEEP_PRICE_WITH_CANCELLED or not s.to_correct
        at_sale = s.pb if counted and not s.on_credit else ZERO
        lines.append(_Open(KIND_SALE, s.sale_id, s.day, s.pb, at_sale, counted))
    for o in opening_rows:
        amount = _positive(o.amount, "an opening line")
        lines.append(_Open(KIND_OPENING, o.opening_id, o.day, amount, ZERO, True))
    for r in refund_rows:
        _positive(r.amount, "a refund")
        if r.counted and not r.at_counter:
            lines.append(_Open(KIND_REFUND, r.refund_id, r.day, r.amount, ZERO, True))
    lines.sort(key=lambda x: x.order)
    return lines, refund_rows


def compute_account(
    sales: Iterable[SaleItem],
    payments: Iterable[PaymentItem],
    refunds: Iterable[RefundItem],
    *,
    openings: Iterable[OpeningItem] = (),
) -> AccountTotals:
    """The account of one client (or of the clients merged into one): see the module docstring.
    The order of the rows given changes nothing."""
    lines, refund_rows = _lines(sales, openings, refunds)
    by_key = {(x.kind, x.item_id): x for x in lines}
    counter_total = ZERO
    for r in refund_rows:
        if r.counted and r.at_counter:
            counter_total += r.amount
            target = by_key.get((KIND_SALE, r.sale_id)) if r.sale_id is not None else None
            if target is not None:
                target.counter += r.amount
    payment_rows = list(payments)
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
    return _totals(lines, allocations, left, counted, counter_total)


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

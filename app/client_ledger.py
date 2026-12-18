"""A client's account (phase G, slice G2): the arithmetic. Pure functions, no database.

**What is owed** (plan 17, §3; positive = the client owes the agency):

* every counted **sale**, at its P.B. A sale whose payment method is not « Crédit » is paid in
  full that day (``at_sale``): it never waits for money and never takes any;
* an **opening line** (G5: the old software's unpaid invoices on the switch-over day), owed like
  the oldest sale;
* money **given back** to the client from the account (``RefundItem``, counted once approved):
  it is owed back like a sale, so it takes the credit it gives back. Money given back **at the
  counter** for a sale paid there (``at_counter``) moves nothing as long as it stays within what
  was really received on that sale and is no longer due (``counter_room``).

**When a sale's history contradicts itself** (review 2). The application does not know what
cash really crossed the counter; it only knows what the sale said at each moment. Two cases
(``counter_doubt``), shown with their amounts and never turned into a debt on their own:

* ``DOUBT_CREDIT``: a sale now on « Crédit » that was paid at the counter before (a version of
  it said so: ``SaleItem.counter_received``), with or without cash given back since;
* ``DOUBT_RAISED``: a sale paid at the counter whose P.B went back up after cash was given back
  on it, beyond what it says was received (``CounterDoubt.excess``).

Until a person answers, the line counts what the sale says now (on « Crédit »: its whole P.B
owed, nothing paid at the counter; paid at the counter: paid in full), what was given back is
no debt, and the line is ``provisional`` (a reminder leaves it out). A person's answer
(``CounterAnswer``, recorded and audited) settles it while the figures it was given on hold
(the kind, what was received, what was given back, the P.B; anything else changed, the doubt is
back): ``ANSWER_RECEIVED`` (the cash was received: on « Crédit » it counts as paid at the sale,
less what was given back; a raised P.B was paid at the counter) or ``ANSWER_OWED`` (nothing
was received: the P.B is owed, and what was given back is owed back, a refund line; a raised
P.B is owed: ``Line.counter_excess``, taken off what was paid at the sale).

**What may be given back** (checked when it is asked and again when the manager approves):

* at the counter, for one sale: ``counter_room``, what the sale said was received at the
  counter minus what it still keeps and what was given back. It keeps its P.B; nothing once
  voided or once every ticket is cancelled (decision 31: the agency gives the money back); at
  most its current P.B while its price waits with a live ticket left (the share of the live
  tickets is unknown, never more than the P.B that covers them all). A sale on « Crédit »
  gives nothing back unless a person answered that its cash was received;
* from the credit: ``refundable_credit``, the credit less the part a sale waiting for its price
  could still take (``AccountTotals.held_for_prices``: the account computed with every such
  sale counted at its P.B, since its corrected price is at most that).

A sale counted on this account only because it **waits** for a person (its former or suggested
client) is ``provisional``, and so is its line: it counts, but a reminder leaves it out.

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
DOUBT_CREDIT: Final = "credit"  # on « Crédit » now, paid at the counter before
DOUBT_RAISED: Final = "raised"  # paid at the counter, P.B raised after cash went back
DOUBTS: Final = (DOUBT_CREDIT, DOUBT_RAISED)
ANSWER_RECEIVED: Final = "received"  # the cash was received / the new price was paid
ANSWER_OWED: Final = "owed"  # nothing was received / the excess is really owed
ANSWERS: Final = (ANSWER_RECEIVED, ANSWER_OWED)


@dataclass(frozen=True)
class CounterAnswer:
    """A person's answer on a sale's counter doubt, with the figures it was given on: it holds
    only while the doubt shows exactly these."""

    answer: str  # ANSWER_RECEIVED or ANSWER_OWED
    kind: str  # DOUBT_CREDIT or DOUBT_RAISED
    received: Decimal
    given: Decimal
    pb: Decimal


@dataclass(frozen=True)
class CounterDoubt:
    """What a sale's counter history leaves unknown, and the answer that holds (None: waits)."""

    kind: str
    received: Decimal  # what the sale said was received at the counter (its highest P.B there)
    given: Decimal  # given back at the counter on it (counted)
    pb: Decimal  # its P.B now
    excess: Decimal  # what the answer ANSWER_OWED adds to what is owed
    answer: str | None = None

    @property
    def seen(self) -> str:
        """The figures a page showed, posted back with an answer (refused if they changed)."""
        return f"{self.kind}:{self.received}:{self.given}:{self.pb}"

    @property
    def owed_if_received(self) -> Decimal:
        """What the sale owes on the answer « the cash was received »."""
        if self.kind == DOUBT_CREDIT:
            return max(ZERO, self.pb - max(ZERO, self.received - self.given))
        return ZERO

    @property
    def owed_if_not(self) -> Decimal:
        """What the sale owes on the answer « nothing was received / it is owed »."""
        return self.pb + self.given if self.kind == DOUBT_CREDIT else self.excess

    def holds(self, answer: CounterAnswer) -> bool:
        """Whether ``answer`` was given on exactly these figures."""
        seen = (answer.kind, answer.received, answer.given, answer.pb)
        return seen == (self.kind, self.received, self.given, self.pb)


@dataclass(frozen=True)
class SaleItem:
    """An active direct sale of the account, its current version."""

    sale_id: int
    day: date
    pb: Decimal
    on_credit: bool  # payment method « Crédit »: owed until paid
    to_correct: bool = False  # it holds a cancelled ticket (decision 31)
    # the highest P.B of its versions that were direct and not on « Crédit » (paid at the
    # counter); never taken below the current P.B of a sale paid at the counter
    counter_received: Decimal = ZERO
    provisional: bool = False  # counted here only because it waits (former/suggested client)
    all_cancelled: bool = False  # every ticket of it is cancelled (decision 31)
    voided: bool = False  # for ``counter_room`` only: a voided sale is on no account
    answer: CounterAnswer | None = None  # a person's last answer on its counter doubt

    @property
    def counted(self) -> bool:
        return not self.voided and (KEEP_PRICE_WITH_CANCELLED or not self.to_correct)

    @property
    def received_at_counter(self) -> Decimal:
        """What was really received on it at the counter, at most."""
        current = self.pb if not self.on_credit else ZERO
        return max(self.counter_received, current)

    @property
    def kept_at_counter(self) -> Decimal:
        """What the sale, as it is now, says was paid at the counter and is still due."""
        return self.pb if self.counted and not self.on_credit else ZERO

    @property
    def keeps(self) -> Decimal:
        """At most what the sale still keeps of what it received: nothing once voided or once
        every ticket is cancelled, else its P.B (also while its price waits: the P.B covers
        every ticket, so the live ones never take more)."""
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
    # given back at the counter beyond what was received and no longer due: owed by the client
    counter_excess: Decimal = ZERO
    # counted here only because the sale waits for a person, or its counter history
    # contradicts itself and nobody answered yet: a reminder leaves it out
    provisional: bool = False
    counter_doubt: CounterDoubt | None = None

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
    # the part of the credit a sale waiting for its price could still take
    held_for_prices: Decimal = ZERO

    @property
    def to_correct(self) -> tuple[Line, ...]:
        return tuple(x for x in self.lines if not x.counted)

    @property
    def doubts(self) -> tuple[Line, ...]:
        """The lines whose counter doubt waits for a person's answer."""
        return tuple(
            x for x in self.lines if x.counter_doubt is not None and x.counter_doubt.answer is None
        )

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
    excess: Decimal = ZERO
    provisional: bool = False
    doubt: CounterDoubt | None = None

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


def counter_doubt(sale: SaleItem, given: Decimal) -> CounterDoubt | None:
    """What ``sale``'s counter history leaves unknown once ``given`` (counted) went back at the
    counter on it, with the answer that holds; None when its history is plain. Only a sale
    counted on an account has one."""
    _money(given, "what was given back")
    if not sale.counted:
        return None
    received = sale.received_at_counter
    if sale.on_credit:
        if received <= 0 and given <= 0:
            return None
        doubt = CounterDoubt(DOUBT_CREDIT, received, given, sale.pb, given)
    else:
        excess = min(sale.pb, max(ZERO, given - (received - sale.pb)))
        if excess <= 0:
            return None
        doubt = CounterDoubt(DOUBT_RAISED, received, given, sale.pb, excess)
    said = sale.answer
    if said is not None and doubt.holds(said):
        return replace(doubt, answer=said.answer)
    return doubt


def counter_room(sale: SaleItem, given_back: Decimal, counted: Decimal | None = None) -> Decimal:
    """What may still be given back at the counter for ``sale``, once ``given_back`` (counted
    and waiting together; ``counted``: the counted part, for its answer, by default all) is:
    what the sale said was received at the counter minus what it still keeps
    (``SaleItem.keeps``) minus what was given back. A sale on « Crédit » says nothing was paid
    at the counter: nothing, unless a person answered that its cash was received."""
    _money(given_back, "what was given back")
    if sale.on_credit:
        doubt = counter_doubt(sale, given_back if counted is None else counted)
        if doubt is None or doubt.answer != ANSWER_RECEIVED:
            return ZERO
    return max(ZERO, sale.received_at_counter - sale.keeps - given_back)


def refundable_credit(totals: AccountTotals, waiting: Decimal) -> Decimal:
    """The credit that may be given back, once the refunds from the credit that ``waiting``
    for the manager are counted, and less what a sale waiting for its price could still take
    (``AccountTotals.held_for_prices``)."""
    _money(waiting, "what waits")
    return max(ZERO, totals.credit - totals.held_for_prices - waiting)


def _lines(
    sales: Iterable[SaleItem], openings: Iterable[OpeningItem], refunds: Iterable[RefundItem]
) -> tuple[list[_Open], list[RefundItem]]:
    sale_rows, opening_rows, refund_rows = list(sales), list(openings), list(refunds)
    _unique((s.sale_id for s in sale_rows), "the sale")
    _unique((o.opening_id for o in opening_rows), "the opening line")
    _unique((r.refund_id for r in refund_rows), "the refund")
    given: dict[int, Decimal] = {}
    for r in refund_rows:
        _positive(r.amount, "a refund")
        if r.counted and r.at_counter and r.sale_id is not None:
            given[r.sale_id] = given.get(r.sale_id, ZERO) + r.amount
    lines: list[_Open] = []
    owed_back: set[int] = set()  # sales whose cash given back is owed (a person said so)
    for s in sale_rows:
        if s.voided:
            raise ValueError("a voided sale is on no account")
        if _money(s.pb, "a sale's P.B") < 0:
            raise ValueError("a sale's P.B cannot be negative")
        if _money(s.counter_received, "what was received at the counter") < 0:
            raise ValueError("what was received at the counter cannot be negative")
        back = given.get(s.sale_id, ZERO)
        doubt = counter_doubt(s, back)
        answer = None if doubt is None else doubt.answer
        at_sale, excess = s.kept_at_counter, ZERO
        if doubt is not None and doubt.kind == DOUBT_CREDIT:
            if answer == ANSWER_RECEIVED:  # paid at the counter after all, less what went back
                at_sale = min(s.pb, max(ZERO, doubt.received - back))
            elif answer == ANSWER_OWED:  # nothing was received: what went back is owed back
                owed_back.add(s.sale_id)
                excess = back
        elif doubt is not None and answer == ANSWER_OWED:  # the raised P.B is really owed
            at_sale, excess = s.pb - doubt.excess, doubt.excess
        lines.append(
            _Open(
                KIND_SALE, s.sale_id, s.day, s.pb, at_sale, s.counted, counter=back,
                excess=excess, provisional=s.provisional or (doubt is not None and answer is None),
                doubt=doubt,
            )
        )  # fmt: skip
    for o in opening_rows:
        amount = _positive(o.amount, "an opening line")
        lines.append(_Open(KIND_OPENING, o.opening_id, o.day, amount, ZERO, True))
    for r in refund_rows:
        if r.counted and (not r.at_counter or r.sale_id in owed_back):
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
    sale_rows, payment_rows, refund_rows, opening_rows = (
        list(sales), list(payments), list(refunds), list(openings)
    )  # fmt: skip
    totals = _compute(sale_rows, payment_rows, refund_rows, opening_rows)
    waits = [s for s in sale_rows if s.to_correct and not s.counted]
    if not waits or totals.credit <= 0:
        return totals
    # Each sale waiting for its price counted at its P.B: the most it could still take.
    priced = [replace(s, to_correct=False) if s in waits else s for s in sale_rows]
    shadow = _compute(priced, payment_rows, refund_rows, opening_rows)
    return replace(totals, held_for_prices=max(ZERO, totals.credit - shadow.credit))


def _compute(
    sales: list[SaleItem],
    payment_rows: list[PaymentItem],
    refunds: list[RefundItem],
    openings: list[OpeningItem],
) -> AccountTotals:
    lines, refund_rows = _lines(sales, openings, refunds)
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
            counter_excess=x.excess, provisional=x.provisional, counter_doubt=x.doubt,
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

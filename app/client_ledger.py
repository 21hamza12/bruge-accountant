"""A client's account (phase G, slice G2): the arithmetic. Pure functions, no database.

**Two kinds of sale**, decided from all its direct versions (``SaleItem.history``):

* **a counter sale**: never on « Crédit ». It is paid in full at the sale (``at_sale``): it never
  waits for money and never takes any;
* **a credit sale**: on « Crédit » in at least one version, whatever its method now. It is owed
  at its current P.B and paid only by recorded payments: its method never counts as money. If
  its method is now not « Crédit » (``SaleItem.said_paid``), the sale says it was paid at the
  counter but nothing was recorded: its line carries the flag (``Line.said_paid``, « Dite payée
  au comptoir : enregistrez le paiement reçu », which a reminder prints), and it counts in the
  balance like any debt until a payment is recorded or the sale is corrected. It is not
  ``provisional``: one edit of the method must not take a debt out of the reminders.

**The till.** A price that lasted less than a day is no evidence of cash: the till is counted
on the price that stood at the end of the day. So the limit and the manager's cap below read
the sale's direct versions reduced to the last one of each day (``standing``,
``SaleItem.till``); a version corrected the same day is a typo and does not count (the price
history on the forms marks it). A cancellation is not a typo: a version voided or holding a
cancelled ticket never lowers what its day received (it only says what the sale keeps now), so
the price of a day is that of its last version still a live sale; a day with none adds
nothing. Whether a sale is a credit sale reads every version.

**What is owed** (positive = the client owes the agency): every counted sale at its P.B; an
**opening balance** (G6, decision 32: what the client owed before the application, one total
and its day ``as_of``), owed like the oldest debt from the moment it **starts to count**
(``OpeningItem.counts_from``, see the spread); money **given back from the credit**
(``RefundItem``, counted once approved), owed back like a sale, so it takes the credit it gives
back; and **cash given back at the counter
beyond what the sale allows now** (``SaleItem.counter_owed``, one rule, the arithmetic of the
limit): the counted cash given back on the sale at the counter, on every account
(``SaleItem.counter_given``), minus what it allows (``SaleItem.allowed``: for a counter sale,
the sum of its price rises minus what it keeps; for a credit sale, nothing), owed by its client
when positive, on the sale's own line (``Line.counter_owed``). So a ticket restored after its
cash went back, a price corrected the same day, or a sale put on « Crédit » after cash went
back on it, shows the debt (a price raised on a later day is taken as cash paid again); if the
cash was really received again, the accountant records the payment. A refund that only waits
for the manager is not owed. Otherwise cash given back at the counter moves no balance.

**What may be given back** (checked when it is asked and again when the manager approves):

* at the counter, for a counter sale (``counter_room``): the highest P.B of the till, minus
  what it keeps (``SaleItem.keeps``: its current P.B; nothing once voided or once every ticket
  is cancelled, decision 31), minus everything already given back on it or waiting. The manager
  alone may go beyond, up to the sum of every price rise of the till (``SaleItem.rises``: its
  first P.B plus each later increase), for a price that went down, up and down again: within
  that cap nothing is owed. A credit sale gives nothing back at the counter;
* from the credit (``refundable_credit``): the credit, less the refunds still waiting, less
  what a sale waiting for its price could still take once corrected
  (``AccountTotals.held_for_prices``, ``SaleItem.could_take``: its corrected price is at most
  its P.B).

A sale counted on this account only because it **waits** for a person (its former or suggested
client) is ``provisional``, and so is its line.

A **sale holding a cancelled ticket** (decision 31: the agency gives the client the money back,
and one P.B covers every ticket) is ``to_correct``: it counts nothing at all until its price is
corrected, and it is listed apart so it is never lost (``KEEP_PRICE_WITH_CANCELLED`` is the one
place of that rule).

**The spread.** Payments are taken in order (date, then id). First every payment pays the sales
the accountant ticked on it (oldest first among them, each up to what it still owes); then
whatever every payment has left pays the oldest unpaid lines first. **An opening balance is
served last by a payment recorded before it started to count** (``PaymentItem.recorded_at`` at
or before ``OpeningItem.counts_from``: the moment the row was written, never the day typed, so
a payment typed later with a past date pays it first like any payment recorded after): such a
payment first pays the other lines exactly as it did before the opening balance existed (a sale
shown paid stays paid), and only then does what it still has left pay the opening balances,
oldest first. A payment recorded after pays the oldest debt first, the opening balance
included. What is left after that is the **credit**. So a choice, or the moment a payment was
recorded, only says which lines are paid first, never how much is paid, and a credit and a
debt never stand side by side (checked: it would be a bug). An account with no opening balance
computes exactly as it did before G6.

The balance is ``owed - paid at the sale - payments``; it always equals the sum of what every
line still owes minus the credit (checked: a mismatch raises, it would be a bug). Every counted
line is ``at_sale + paid + remaining == price + counter_owed``.

Amounts are ``Decimal`` with at most two decimals, never ``float``: anything else raises
(``TypeError`` for a wrong type, ``ValueError`` for a wrong value).
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, datetime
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
    # the P.B of the earlier direct versions that stood at the end of their day (``standing``:
    # the last one of the day still a live sale), oldest first; None: every earlier version of
    # ``before`` (each saved on its own day, each a live sale)
    till_before: tuple[Decimal, ...] | None = None
    # the cash given back at the counter on it, counted (not waiting, not rejected), whatever
    # client it was entered on
    counter_given: Decimal = ZERO
    # the lowest P.B a version voided or holding a cancelled ticket gave, the same day, to a
    # price of the till (another one, not zero): « prix corrigé avec l'annulation ». Without the
    # manager's confirmation, the cash given back on the sale stays within it (``counter_room``)
    cancel_price: Decimal | None = None

    @property
    def history(self) -> tuple[tuple[Decimal, bool], ...]:
        return (*self.before, (self.pb, self.on_credit))

    @property
    def live(self) -> bool:
        """Its current version is still a live sale: not voided, no cancelled ticket."""
        return not self.voided and not self.to_correct

    @property
    def till(self) -> tuple[Decimal, ...]:
        """The P.B the till was counted on, oldest first: the last direct version of each day
        still a live sale, the current one last if it is one (it is the last of its day)."""
        earlier = [pb for pb, _c in self.before] if self.till_before is None else self.till_before
        return (*earlier, self.pb) if self.live else tuple(earlier)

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
        """The highest P.B of the till (nothing if no version was ever a live sale)."""
        return max(self.till, default=ZERO)

    @property
    def rises(self) -> Decimal:
        """The first P.B of the till plus every later increase: the most it can ever have been
        paid at the counter."""
        return _rises(self.till)

    @property
    def keeps(self) -> Decimal:
        """What it still keeps: nothing once voided or once every ticket is cancelled, else its
        P.B (also while its price waits: the P.B covers every ticket)."""
        return ZERO if self.voided or self.all_cancelled else self.pb

    @property
    def allowed(self) -> Decimal:
        """What may have been given back at the counter on it without a debt: for a counter
        sale, what it received (its price rises) minus what it keeps; nothing for a credit sale
        (its money is only ever the recorded payments)."""
        return ZERO if self.credit_sale else max(ZERO, self.rises - self.keeps)

    @property
    def counter_owed(self) -> Decimal:
        """The cash given back at the counter beyond what it allows now, owed by its client
        (nothing while it does not count: voided, or its price waits)."""
        if not self.counted:
            return ZERO
        return max(ZERO, self.counter_given - self.allowed)

    @property
    def could_take(self) -> Decimal:
        """While its price waits: the most it could take of the credit once corrected (at most
        its P.B), its counter debt included. Nothing once it counts."""
        if self.counted or self.voided:
            return ZERO
        if self.credit_sale:
            return self.pb + self.counter_given
        # corrected to a P.B of at most this one, at worst the same day as the last price of
        # its till (which it then replaces), it allows at least this much
        least = max(ZERO, _rises((*self.till[:-1], self.pb)) - self.pb)
        return max(ZERO, self.counter_given - least)


@dataclass(frozen=True)
class OpeningItem:
    """An opening balance (G6): what the client owed on ``day`` before the application."""

    opening_id: int
    day: date
    amount: Decimal
    # the moment it started to count (entered by the manager, or approved): a payment recorded
    # at or before it pays it only with what it has left once every other line is paid; None:
    # like any line
    counts_from: datetime | None = None


@dataclass(frozen=True)
class PaymentItem:
    payment_id: int
    day: date
    amount: Decimal
    chosen: tuple[int, ...] = ()  # the sales ticked, not withdrawn
    counted: bool = True  # False once its cancellation counts
    # when it was recorded (the row written, not ``day``): None pays any opening balance as it
    # pays any line
    recorded_at: datetime | None = None


@dataclass(frozen=True)
class RefundItem:
    refund_id: int
    day: date
    amount: Decimal
    counted: bool = True  # False while it waits for the manager, or once rejected
    # cash given back at the counter on ``sale_id``: a record here (the total of the counter
    # refunds of the account); the sale's ``counter_given`` carries it, from every account
    at_counter: bool = False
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
    refunded_at_counter: Decimal = ZERO  # cash given back at the counter on the sale, counted
    counter_owed: Decimal = ZERO  # the part of it the sale does not allow: owed, in ``remaining``
    # counted here only because the sale waits for a person: a reminder leaves it out
    provisional: bool = False
    # « Dite payée au comptoir : enregistrez le paiement reçu »: a credit sale whose method says
    # cash while nothing was recorded; still owed, and a reminder prints the flag
    said_paid: bool = False

    @property
    def key(self) -> tuple[str, int]:
        return self.kind, self.item_id

    @property
    def owed(self) -> Decimal:
        """What the line asks of the client: its price and the counter cash it does not allow."""
        return self.price + self.counter_owed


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
    counter_owed: Decimal = ZERO
    provisional: bool = False
    said_paid: bool = False
    counts_from: datetime | None = None  # an opening balance: see ``OpeningItem``

    def takes(self, payment: PaymentItem) -> bool:
        """Whether ``payment`` pays this line in its turn, oldest first: not an opening balance
        it was recorded before (that one it pays last, with what it has left)."""
        if self.counts_from is None or payment.recorded_at is None:
            return True
        return payment.recorded_at > self.counts_from

    @property
    def owed(self) -> Decimal:
        return self.price + self.counter_owed if self.counted else ZERO

    @property
    def remaining(self) -> Decimal:
        return self.owed - self.at_sale - self.paid if self.counted else ZERO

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
    for pb in (*(pb for pb, _c in sale.history), *sale.till):
        if _money(pb, "a sale's P.B") < 0:
            raise ValueError("a sale's P.B cannot be negative")
    if _money(sale.counter_given, "what was given back at the counter") < 0:
        raise ValueError("what was given back at the counter cannot be negative")
    if sale.cancel_price is not None and _money(sale.cancel_price, "a corrected P.B") < 0:
        raise ValueError("a sale's P.B cannot be negative")


def _rises(prices: Sequence[Decimal]) -> Decimal:
    ups = (max(ZERO, b - a) for a, b in zip(prices, prices[1:], strict=False))
    return (prices[0] if prices else ZERO) + sum(ups, ZERO)


def standing(days: Sequence[date], gone: Sequence[bool] | None = None) -> tuple[bool, ...]:
    """For versions saved on ``days`` (oldest first): True for the last one of each day that is
    not ``gone`` (voided, or holding a cancelled ticket; none when ``gone`` is None), the price
    that stood when the till was counted. False for one corrected the same day (a typo), and for
    every version gone: a cancellation never lowers what its day received."""
    skip = [False] * len(days) if gone is None else list(gone)
    last = {d: i for i, (d, out) in enumerate(zip(days, skip, strict=True)) if not out}
    return tuple(last.get(d) == i for i, d in enumerate(days))


def counter_room(sale: SaleItem, given_back: Decimal, *, beyond: bool = False) -> Decimal:
    """What may still be given back at the counter for ``sale`` once ``given_back`` (counted and
    waiting together, on every account) is: its highest P.B minus what it keeps minus what was
    given back; ``beyond`` (the manager, confirming): up to the sum of its price rises instead.
    Without ``beyond``, a sale whose price was corrected with its cancellation the same day
    (``SaleItem.cancel_price``) gives back at most that later P.B in all. Nothing for a credit
    sale. Both read the till (``SaleItem.till``)."""
    _money(given_back, "what was given back")
    _check_sale(sale)
    if sale.credit_sale:
        return ZERO
    ceiling = sale.rises if beyond else sale.highest
    room = max(ZERO, ceiling - sale.keeps - given_back)
    if beyond or sale.cancel_price is None:
        return room
    # a price corrected with its cancellation: beyond that later P.B, only the manager, confirming
    return min(room, max(ZERO, sale.cancel_price - given_back))


def refundable_credit(totals: AccountTotals, waiting: Decimal) -> Decimal:
    """The credit that may be given back, once what ``waiting`` for the manager is counted (the
    refunds from the credit, and the opening balances entered by the accountant: once approved
    they would take the credit), less what a credit sale waiting for its price could still take
    (``AccountTotals.held_for_prices``). A counted opening balance needs nothing here: a credit
    never stands beside a debt."""
    _money(waiting, "what waits")
    return max(ZERO, totals.credit - totals.held_for_prices - waiting)


def _lines(
    sales: list[SaleItem], openings: list[OpeningItem], refunds: list[RefundItem]
) -> list[_Open]:
    _unique((s.sale_id for s in sales), "the sale")
    _unique((o.opening_id for o in openings), "the opening line")
    _unique((r.refund_id for r in refunds), "the refund")
    for r in refunds:
        _positive(r.amount, "a refund")
    lines: list[_Open] = []
    for s in sales:
        if s.voided:
            raise ValueError("a voided sale is on no account")
        _check_sale(s)
        at_sale = s.pb if s.counted and not s.credit_sale else ZERO
        lines.append(
            _Open(
                KIND_SALE, s.sale_id, s.day, s.pb, at_sale, s.counted,
                counter=s.counter_given, counter_owed=s.counter_owed, provisional=s.provisional,
                said_paid=s.said_paid,
            )
        )  # fmt: skip
    for o in openings:
        amount = _positive(o.amount, "an opening line")
        lines.append(
            _Open(KIND_OPENING, o.opening_id, o.day, amount, ZERO, True, counts_from=o.counts_from)
        )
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
    # then the oldest unpaid lines, with what every payment has left; one cursor per set of
    # opening balances a payment may not pay (a single one, empty, without opening balances):
    # before it, every line is paid or not for those payments
    timed = [i for i, x in enumerate(lines) if x.counts_from is not None]
    cursors: dict[frozenset[int], int] = {}
    for p in counted:
        barred = frozenset(i for i in timed if not lines[i].takes(p))
        cursor = cursors.get(barred, 0)
        while left[p.payment_id] > 0 and cursor < len(lines):
            if lines[cursor].remaining <= 0 or cursor in barred:
                cursor += 1
                continue
            take(p, lines[cursor], False)
        cursors[barred] = cursor
    # what a payment still has left pays the opening balances it was served last, oldest first:
    # never money idle beside a debt
    for p in counted:
        for i in timed:
            if left[p.payment_id] <= 0:
                break
            take(p, lines[i], False)
    if any(left.values()) and any(x.remaining > 0 for x in lines):
        raise ValueError("the client account does not add up")  # a bug: credit beside a debt
    totals = _totals(lines, allocations, left, counted, counter_total)
    # A sale waiting for its price may still take, once corrected, at most ``could_take``.
    waits = sum((s.could_take for s in sale_rows), ZERO)
    return replace(totals, held_for_prices=min(totals.credit, waits).quantize(ZERO))


def _totals(
    lines: list[_Open],
    allocations: list[Allocation],
    left: dict[int, Decimal],
    counted: list[PaymentItem],
    counter_total: Decimal,
) -> AccountTotals:
    owed = sum((x.owed for x in lines), ZERO)
    at_sale = sum((x.at_sale for x in lines), ZERO)
    paid = sum((p.amount for p in counted), ZERO)
    remaining = sum((x.remaining for x in lines), ZERO)
    credit = sum(left.values(), ZERO)
    balance = owed - at_sale - paid
    if balance != remaining - credit:
        raise ValueError("the client account does not add up")  # a bug, never a wrong balance
    unpaid = [x.day for x in lines if x.remaining > 0]
    frozen = tuple(
        Line(
            kind=x.kind, item_id=x.item_id, day=x.day, price=x.price, at_sale=x.at_sale,
            paid=x.paid, remaining=x.remaining, counted=x.counted, refunded_at_counter=x.counter,
            counter_owed=x.counter_owed, provisional=x.provisional, said_paid=x.said_paid,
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


# --- an invoice (G3) ---------------------------------------------------------------------------


@dataclass(frozen=True)
class InvoiceLine:
    """One sale of an invoice, at the moment of issue: its P.B, what was paid on it (at the sale
    and by payments since) and what remained (``paid + remaining == amount``)."""

    sale_id: int
    day: date
    amount: Decimal
    paid: Decimal
    remaining: Decimal


@dataclass(frozen=True)
class InvoiceFigures:
    lines: tuple[InvoiceLine, ...]  # oldest first, as on the account
    total: Decimal
    paid: Decimal
    remaining: Decimal


def invoice_figures(totals: AccountTotals, sale_ids: Iterable[int]) -> InvoiceFigures:
    """What an invoice of the sales ``sale_ids`` says, read from the account ``totals`` at the
    moment of issue: the same lines, so the invoice and the account always agree. Every sale
    must be a counted sale line of the account that still owes something and carries no counter
    debt (cash given back is not a ticket's price): anything else raises ``ValueError`` (the
    service says why before, in French). An invoice never moves the account: nothing here is
    fed back into ``compute_account``."""
    wanted = list(sale_ids)
    _unique(wanted, "the sale")
    if not wanted:
        raise ValueError("an invoice needs a sale")
    found: list[InvoiceLine] = []
    for x in totals.lines:
        if x.kind != KIND_SALE or x.item_id not in wanted:
            continue
        if not x.counted or x.counter_owed > 0 or x.remaining <= 0:
            raise ValueError(f"the sale {x.item_id} cannot be invoiced")
        paid = x.at_sale + x.paid
        if paid + x.remaining != x.price:
            raise ValueError("an invoice line does not add up")  # a bug, never a wrong invoice
        found.append(InvoiceLine(x.item_id, x.day, x.price, paid, x.remaining))
    if len(found) != len(wanted):
        raise ValueError("a sale is not on the account")
    lines = tuple(found)
    total = sum((x.amount for x in lines), ZERO).quantize(ZERO)
    paid = sum((x.paid for x in lines), ZERO).quantize(ZERO)
    remaining = sum((x.remaining for x in lines), ZERO).quantize(ZERO)
    if paid + remaining != total:
        raise ValueError("the invoice does not add up")
    return InvoiceFigures(lines, total, paid, remaining)


def share(amount: Decimal, tickets: int) -> tuple[Decimal, ...]:
    """A sale's one price on its tickets (decision 21): all of it on the first, 0 on the
    others; one line even without a ticket."""
    _money(amount, "a price")
    return (amount, *(ZERO for _ in range(max(0, tickets - 1))))

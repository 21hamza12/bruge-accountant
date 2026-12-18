"""« Situation de client » (phase G4), the arithmetic: hand-checked statements, and over random
histories the running balance equals ``compute_account`` over what stood at every date, the
opening of a period is the closing of the day before, and the statement of today is the
account's balance. Pure: no database."""

from __future__ import annotations

import random
from datetime import date, timedelta
from decimal import Decimal

import pytest

from app.client_ledger import PaymentItem, RefundItem, SaleItem, compute_account
from app.client_situation import (
    MOVE_AT_COUNTER,
    MOVE_CANCELLATION,
    MOVE_COUNTER_DEBT,
    MOVE_PAYMENT,
    MOVE_REFUND,
    MOVE_SALE,
    Entries,
    PaymentEntry,
    RefundEntry,
    SaleEntry,
    as_of,
    balance_at,
    movements,
    situation,
)

D = Decimal
D1 = date(2026, 11, 1)


def day(n: int) -> date:
    return D1 + timedelta(days=n)


def credit(
    sale_id: int,
    n: int,
    pb: str,
    *,
    counter: tuple[tuple[date, Decimal], ...] = (),
    to_correct: bool = False,
    provisional: bool = False,
) -> SaleEntry:
    given = sum((a for _d, a in counter), D(0))
    item = SaleItem(
        sale_id, day(n), D(pb), True, to_correct=to_correct, provisional=provisional,
        counter_given=given,
    )  # fmt: skip
    return SaleEntry(item, counter)


def counter_sale(sale_id: int, n: int, pb: str) -> SaleEntry:
    return SaleEntry(SaleItem(sale_id, day(n), D(pb), False))


def payment(pid: int, n: int, amount: str, cancelled: int | None = None) -> PaymentEntry:
    item = PaymentItem(pid, day(n), D(amount), counted=cancelled is None)
    return PaymentEntry(item, None if cancelled is None else day(cancelled))


def test_a_hand_checked_statement() -> None:
    """Credit sale 10 000 (1 Nov), counter sale 3 000 (2 Nov), payment 4 000 (5 Nov) cancelled
    on 8 Nov, payment 6 000 (9 Nov), credit refund 500 (10 Nov), credit sale 2 000 (12 Nov).
    Period 5 to 10 Nov: opening 10 000, closing 4 500; the whole history closes at 6 500."""
    entries = Entries(
        sales=(credit(1, 0, "10000"), counter_sale(2, 1, "3000"), credit(3, 11, "2000")),
        payments=(payment(10, 4, "4000", cancelled=7), payment(11, 8, "6000")),
        refunds=(RefundEntry(RefundItem(20, day(9), D(500))),),
    )
    s = situation(entries, day(4), day(9))
    assert s.opening == D(10000)
    assert [(m.kind, m.debit, m.credit, m.balance) for m in s.movements] == [
        (MOVE_PAYMENT, D(0), D(4000), D(6000)),
        (MOVE_CANCELLATION, D(4000), D(0), D(10000)),
        (MOVE_PAYMENT, D(0), D(6000), D(4000)),
        (MOVE_REFUND, D(500), D(0), D(4500)),
    ]
    assert (s.closing, s.debits, s.credits) == (D(4500), D(4500), D(10000))
    whole = situation(entries, day(0), day(30))
    assert whole.opening == 0 and whole.closing == D(6500)
    assert [m.kind for m in whole.movements[:3]] == [MOVE_SALE, MOVE_SALE, MOVE_AT_COUNTER]
    sales = [e.item for e in entries.sales]
    pays = [p.item for p in entries.payments]
    refunds = [r.item for r in entries.refunds]
    assert whole.closing == compute_account(sales, pays, refunds).balance


def test_cash_given_back_beyond_what_a_credit_sale_allows_is_a_line_on_its_day() -> None:
    """A credit sale allows nothing back at the counter: 300 on 3 Nov then 200 on 6 Nov are
    owed, each on its day."""
    entries = Entries(
        sales=(credit(1, 0, "1000", counter=((day(2), D(300)), (day(5), D(200)))),),
        payments=(),
        refunds=(),
    )
    moves = movements(entries)
    assert [(m.kind, m.day, m.debit) for m in moves] == [
        (MOVE_SALE, day(0), D(1000)),
        (MOVE_COUNTER_DEBT, day(2), D(300)),
        (MOVE_COUNTER_DEBT, day(5), D(200)),
    ]
    assert balance_at(entries, day(3)) == D(1300) and balance_at(entries, day(9)) == D(1500)
    assert situation(entries, day(3), day(9)).opening == D(1300)


def test_a_sale_waiting_for_its_price_is_no_line_and_flags_travel() -> None:
    entries = Entries(
        sales=(
            credit(1, 0, "1000", to_correct=True),
            credit(2, 1, "700", provisional=True),
            SaleEntry(SaleItem(3, day(2), D(500), False, before=((D(500), True),))),
        ),
        payments=(),
        refunds=(),
    )
    moves = movements(entries)
    assert [(m.ref, m.provisional, m.said_paid) for m in moves] == [
        (2, True, False),
        (3, False, True),
    ]
    assert situation(entries, day(0), day(5)).closing == D(1200)


def test_a_refund_counts_on_the_day_it_counted_as_a_cancellation_does() -> None:
    """Credit sale 1 000 (1 Nov), 3 000 paid (2 Nov), 500 given back from the credit on 3 Nov
    that the manager approves on 7 Nov. Printed before the approval or after it, the statement
    of 1 to 5 Nov is the same; the refund is a line of 7 Nov."""
    sales = (credit(1, 0, "1000"),)
    pays = (payment(10, 1, "3000"),)
    before = Entries(sales, pays, (RefundEntry(RefundItem(20, day(2), D(500), counted=False)),))
    after = Entries(sales, pays, (RefundEntry(RefundItem(20, day(2), D(500)), day(6)),))
    closed = [situation(e, day(0), day(4)) for e in (before, after)]
    assert closed[0] == closed[1] and closed[1].closing == D(-2000)
    assert [(m.kind, m.day) for m in movements(after)][-1] == (MOVE_REFUND, day(6))
    assert balance_at(after, day(5)) == D(-2000) and balance_at(after, day(6)) == D(-1500)
    assert situation(after, day(0), day(9)).closing == D(-1500)


def test_cash_given_back_from_the_credit_comes_after_a_payment_of_the_same_day() -> None:
    """A payment and a refund from the credit of the same day: the running balance never shows
    a debt the client did not have."""
    entries = Entries(
        sales=(),
        payments=(payment(10, 1, "1000"),),
        refunds=(RefundEntry(RefundItem(5, day(1), D(400))),),
    )
    lines = situation(entries, day(0), day(3)).movements
    assert [(m.kind, m.balance) for m in lines] == [
        (MOVE_PAYMENT, D(-1000)),
        (MOVE_REFUND, D(-600)),
    ]


def test_a_period_that_ends_before_it_starts_is_refused() -> None:
    with pytest.raises(ValueError, match="ends before"):
        situation(Entries((), (), ()), day(5), day(4))


# --- random histories -----------------------------------------------------------------------------


def _amount(rng: random.Random) -> Decimal:
    cents = rng.choice(["", ".50", ".25"]) if rng.random() < 0.3 else ""
    return D(f"{rng.randint(1, 50) * 100}{cents}")


def _random_entries(rng: random.Random) -> Entries:
    sales = []
    for sale_id in range(1, rng.randint(1, 8) + 1):
        n = rng.randint(0, 40)
        on_credit = rng.random() < 0.6
        before = tuple((_amount(rng), rng.random() < 0.4) for _ in range(rng.randint(0, 2)))
        counter = tuple((day(rng.randint(0, 45)), _amount(rng)) for _ in range(rng.randint(0, 2)))
        item = SaleItem(
            sale_id, day(n), _amount(rng), on_credit,
            to_correct=rng.random() < 0.1, provisional=rng.random() < 0.2, before=before,
            counter_given=sum((a for _d, a in counter), D(0)),
        )  # fmt: skip
        sales.append(SaleEntry(item, counter))
    payments = []
    for pid in range(100, 100 + rng.randint(0, 6)):
        n = rng.randint(0, 40)
        cancelled = n + rng.randint(-1, 10) if rng.random() < 0.25 else None
        payments.append(payment(pid, n, str(_amount(rng)), cancelled))
    refunds = []
    for i in range(rng.randint(0, 3)):
        n = rng.randint(0, 45)
        given = RefundItem(
            200 + i, day(n), _amount(rng), counted=rng.random() < 0.8,
            at_counter=rng.random() < 0.3,
        )  # fmt: skip
        # the day it counted: approved later, or entered later than its typed day with no
        # approval (the later of the two); never before its typed day
        later = day(n + rng.randint(0, 5))
        refunds.append(RefundEntry(given, later if given.counted else None))
    return Entries(tuple(sales), tuple(payments), tuple(refunds))


@pytest.mark.parametrize("seed", range(60))
def test_the_running_balance_is_the_account_at_every_date(seed: int) -> None:
    rng = random.Random(seed)  # noqa: S311 - test data, not security
    entries = _random_entries(rng)
    whole = situation(entries, day(-3), day(50))
    by_day = {m.day: m.balance for m in whole.movements}
    for n in range(-3, 51):
        if day(n) in by_day:
            assert by_day[day(n)] == compute_account(*as_of(entries, day(n))).balance
    start, end = sorted((day(rng.randint(0, 45)), day(rng.randint(0, 45))))
    part = situation(entries, start, end)  # it checks both ends itself, and raises if not
    assert part.opening == balance_at(entries, start - timedelta(days=1))
    assert part.closing == part.opening + part.debits - part.credits
    today = compute_account(
        [e.item for e in entries.sales],
        [p.item for p in entries.payments],
        [r.item for r in entries.refunds],
    )
    assert whole.closing == today.balance

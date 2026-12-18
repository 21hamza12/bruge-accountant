"""The arithmetic of a client's account (phase G, slice G2): pure, no database.

Hand-checked examples first (the spread, the two kinds of sale, what may be given back), then
properties: over random accounts the parts always add up to the balance, nothing is paid twice,
nothing is owed below zero, a credit and a debt never stand side by side, merging two accounts
adds their balances, the order the rows come in changes nothing; and over random histories of
versions, payments, refunds and approvals, no more money is ever given back than the recorded
payments plus what counter sales lost in price, cash given back at the counter on a sale never
exceeds what it allows without the excess being owed, and a credit sale is never paid by its
method."""

from __future__ import annotations

import random
from dataclasses import dataclass, field, replace
from datetime import date, timedelta
from decimal import Decimal

import pytest

from app.client_ledger import (
    KIND_OPENING,
    KIND_REFUND,
    KIND_SALE,
    AccountTotals,
    OpeningItem,
    PaymentItem,
    RefundItem,
    SaleItem,
    compute_account,
    counter_room,
    refundable_credit,
    standing,
)

D = Decimal
DEC = date(2026, 12, 1)


def day(n: int) -> date:
    return DEC + timedelta(days=n - 1)


def sale(sale_id: int, n: int, pb: str, *, credit: bool = True, fix: bool = False) -> SaleItem:
    return SaleItem(sale_id=sale_id, day=day(n), pb=D(pb), on_credit=credit, to_correct=fix)


def pay(pid: int, n: int, amount: str, *chosen: int, counted: bool = True) -> PaymentItem:
    return PaymentItem(payment_id=pid, day=day(n), amount=D(amount), chosen=chosen, counted=counted)


def line(acc: AccountTotals, sale_id: int) -> tuple[object, ...]:
    found = next(x for x in acc.lines if x.kind == KIND_SALE and x.item_id == sale_id)
    return found.price, found.at_sale + found.paid, found.remaining


def versions(*steps: tuple[str, bool]) -> tuple[tuple[Decimal, bool], ...]:
    return tuple((D(pb), on_credit) for pb, on_credit in steps)


def history(sale_id: int, *steps: tuple[str, bool], **kw: object) -> SaleItem:
    """A sale whose direct versions were ``steps`` (P.B, on « Crédit »), oldest first."""
    *before, (pb, on_credit) = versions(*steps)
    return SaleItem(sale_id, day(1), pb, on_credit, before=tuple(before), **kw)  # type: ignore[arg-type]


# --- hand-checked examples --------------------------------------------------------------------

A, B, C = 1, 2, 3
SALES = (sale(A, 1, "10000"), sale(B, 5, "5000"), sale(C, 3, "7000", credit=False))


def test_nothing_paid_yet_the_credit_sales_are_owed_the_others_paid_that_day() -> None:
    acc = compute_account(SALES, (), ())
    assert acc.balance == D("15000.00") and acc.credit == 0
    assert line(acc, A) == (D("10000"), 0, D("10000"))
    assert line(acc, C) == (D("7000"), D("7000"), 0)  # « Espèces »: paid in full at the sale
    assert acc.oldest_unpaid == day(1)


def test_a_payment_goes_to_the_oldest_unpaid_sales_first() -> None:
    acc = compute_account(SALES, (pay(1, 10, "12000"),), ())
    assert line(acc, A) == (D("10000"), D("10000"), 0)
    assert line(acc, B) == (D("5000"), D("2000"), D("3000"))  # a part payment leaves the rest
    assert acc.balance == D("3000.00") and acc.oldest_unpaid == day(5)
    assert sum(a.amount for a in acc.allocations) == D("12000")


def test_the_sales_ticked_are_paid_first_and_the_rest_follows_the_oldest() -> None:
    acc = compute_account(SALES, (pay(1, 10, "12000", B),), ())
    assert line(acc, B) == (D("5000"), D("5000"), 0)
    assert line(acc, A) == (D("10000"), D("7000"), D("3000"))
    assert acc.balance == D("3000.00") and acc.oldest_unpaid == day(1)
    chosen = [(a.item_id, a.amount, a.chosen) for a in acc.allocations]
    assert chosen == [(B, D("5000"), True), (A, D("7000"), False)]


def test_money_paid_in_excess_stays_as_a_credit() -> None:
    acc = compute_account(SALES, (pay(1, 10, "20000"),), ())
    assert acc.balance == D("-5000.00") and acc.credit == D("5000.00")
    assert acc.remaining_total == 0 and acc.oldest_unpaid is None
    assert acc.unspent == {1: D("5000.00")}


def test_money_given_back_uses_the_credit() -> None:
    refund = RefundItem(refund_id=1, day=day(12), amount=D("5000"))
    acc = compute_account(SALES, (pay(1, 10, "20000"),), (refund,))
    assert acc.balance == 0 and acc.credit == 0
    back = next(x for x in acc.lines if x.kind == KIND_REFUND)
    assert (back.price, back.paid, back.remaining) == (D("5000"), D("5000"), D(0))


def test_a_refund_waiting_for_the_manager_counts_nothing() -> None:
    refund = RefundItem(refund_id=1, day=day(12), amount=D("5000"), counted=False)
    acc = compute_account(SALES, (pay(1, 10, "20000"),), (refund,))
    assert acc.balance == D("-5000.00")
    assert not any(x.kind == KIND_REFUND for x in acc.lines)


def test_money_given_back_at_the_counter_within_what_the_sale_allows_moves_nothing() -> None:
    """The cash was paid at the sale (10 000); the corrected P.B (7 000) says what is kept."""
    given = history(C, ("10000", False), ("7000", False), counter_given=D("3000"))
    refund = RefundItem(refund_id=1, day=day(4), amount=D("3000"), at_counter=True, sale_id=C)
    acc = compute_account((SALES[0], SALES[1], given), (), (refund,))
    assert acc.balance == D("15000.00")
    paid_at_counter = next(x for x in acc.lines if x.item_id == C)
    assert paid_at_counter.refunded_at_counter == D("3000") and paid_at_counter.counter_owed == 0
    assert acc.counter_refunds_total == D("3000.00")
    assert [x.kind for x in acc.lines] == [KIND_SALE, KIND_SALE, KIND_SALE]


def test_cash_given_back_beyond_what_the_sale_allows_now_is_owed() -> None:
    """Review 4: the counter refund was within the limit when it was given, then the sale
    stopped justifying it. The excess is owed on the sale's line."""
    # its only ticket cancelled, 1 000 back, the ticket restored: it keeps 1 000 again
    restored = history(C, ("1000", False), ("1000", False), counter_given=D(1000))
    acc = compute_account((restored,), (), ())
    found = acc.line(KIND_SALE, C)
    assert found is not None and (found.at_sale, found.counter_owed) == (D(1000), D(1000))
    assert found.remaining == D(1000) == acc.balance and found.owed == D(2000)
    # two tickets cancelled, 1 000 back, one restored at 500: it allows 500
    half = history(C, ("1000", False), ("1000", False), ("500", False), counter_given=D(1000))
    assert compute_account((half,), (), ()).balance == D(500)
    # a credit sale allows nothing at the counter: all of it is owed, on top of its P.B
    credit = history(C, ("1000", False), ("600", False), ("600", True), ("600", False))
    credit = replace(credit, counter_given=D(400))
    acc = compute_account((credit, sale(A, 1, "300")), (pay(1, 2, "1000", C),), ())
    assert acc.line(KIND_SALE, C).counter_owed == D(400)  # type: ignore[union-attr]
    assert acc.balance == D("300.00") and acc.credit == 0  # paid 1 000, got 400 back: owes 300
    # its price waits: it counts nothing yet, and holds what it could take once corrected
    waits = replace(restored, to_correct=True)
    held = compute_account((waits,), (pay(1, 2, "5000"),), ())
    assert held.line(KIND_SALE, C).counter_owed == 0 and held.held_for_prices == D(1000)  # type: ignore[union-attr]


def test_only_the_price_that_stood_at_the_end_of_a_day_counts_for_the_till() -> None:
    first, second = date(2026, 12, 1), date(2026, 12, 2)
    assert standing([first, first, second, second, second]) == (False, True, False, False, True)
    assert standing([]) == () and standing([first]) == (True,)
    # a cancellation (voided, or a cancelled ticket) never lowers what its day received
    assert standing([first, first, second], [False, True, True]) == (True, False, False)
    assert standing([first, first, first], [False, True, False]) == (False, False, True)
    # 100 000 typed and corrected to 1 000 the same day: the till was counted on 1 000
    typo = SaleItem(C, day(1), D(1000), False, before=((D(100000), False),), till_before=())
    assert typo.till == (D(1000),) and counter_room(typo, D(0), beyond=True) == 0
    # whether it is a credit sale reads every version, also one corrected the same day
    briefly = SaleItem(C, day(1), D(1000), False, before=((D(1000), True),), till_before=())
    assert briefly.credit_sale


def test_a_credit_sale_is_owed_whatever_its_method_now() -> None:
    """Rule 2: once on « Crédit », a sale is paid only by recorded payments. Now « Espèces »,
    it says it was paid at the counter: flagged, still owed."""
    said = history(A, ("1000", True), ("1000", False))
    acc = compute_account((said,), (), ())
    found = acc.line(KIND_SALE, A)
    assert found is not None and found.at_sale == 0 and found.remaining == D(1000)
    # flagged, but not provisional: one edit of the method never hides a debt from reminders
    assert found.said_paid and not found.provisional and acc.balance == D("1000.00")
    assert acc.said_paid == (found,)
    paid = compute_account((said,), (pay(1, 2, "1000"),), ())  # a payment recorded: settled
    assert paid.balance == 0 and paid.line(KIND_SALE, A).remaining == 0  # type: ignore[union-attr]


def test_cash_typed_by_mistake_then_corrected_to_credit_is_a_plain_debt() -> None:
    fixed = history(A, ("1000", False), ("1000", True))
    acc = compute_account((fixed,), (), ())
    found = acc.line(KIND_SALE, A)
    assert acc.balance == D("1000.00") and found is not None
    assert not found.provisional and not found.said_paid and found.at_sale == 0


def test_the_highest_price_and_the_price_rises() -> None:
    down_up_down = history(C, ("1000", False), ("600", False), ("1000", False), ("600", False))
    assert (down_up_down.highest, down_up_down.rises, down_up_down.keeps) == (
        D(1000), D(1400), D(600),
    )  # fmt: skip
    assert history(C, ("500", False), ("800", False), ("700", False)).rises == D(800)


def test_what_may_be_given_back_at_the_counter() -> None:
    cash = history(C, ("7000", False))
    assert counter_room(cash, D(0)) == 0  # it keeps all: correct the P.B first
    corrected = history(C, ("7000", False), ("3000", False))
    assert counter_room(corrected, D(0)) == D(4000)
    assert counter_room(corrected, D(4000)) == 0  # counted and waiting together
    # its price waits with a live ticket left: it keeps its current P.B
    waits = replace(corrected, to_correct=True)
    assert counter_room(waits, D(0)) == D(4000)
    # every ticket cancelled, or the sale voided (a version of its own): it keeps nothing
    again = history(C, ("7000", False), ("7000", False))
    assert counter_room(replace(again, to_correct=True, all_cancelled=True), D(0)) == D(7000)
    assert counter_room(replace(again, voided=True), D(2000)) == D(5000)
    # a cancellation lowers nothing: cancelled at P.B 0, voided at P.B 0, 7 000 may go back
    for gone in ({"to_correct": True, "all_cancelled": True}, {"voided": True}):
        at_zero = replace(history(C, ("7000", False), ("0", False)), **gone)  # type: ignore[arg-type]
        assert at_zero.till == (D(7000),) and counter_room(at_zero, D(0)) == D(7000)
    # never a live sale: nothing was received
    assert counter_room(replace(cash, to_correct=True, all_cancelled=True), D(0)) == 0
    # a credit sale, whatever its method now: nothing at the counter, even for the manager
    for credit in (
        history(C, ("7000", True)),
        history(C, ("7000", False), ("3000", True)),
        history(C, ("7000", True), ("3000", False)),
        replace(history(C, ("7000", True), ("7000", False)), voided=True),
    ):
        assert counter_room(credit, D(0)) == 0 == counter_room(credit, D(0), beyond=True)


def test_the_manager_may_go_beyond_the_limit_up_to_the_price_rises_only() -> None:
    """1 000 cash, 600 (400 back), 1 000 again (the client paid 400 more), 600 again: 400 is
    really due back, beyond the highest P.B rule; never more than the rises allow."""
    sale_ = history(C, ("1000", False), ("600", False), ("1000", False), ("600", False))
    assert counter_room(sale_, D(400)) == 0
    assert counter_room(sale_, D(400), beyond=True) == D(400)
    assert counter_room(sale_, D(800), beyond=True) == 0
    typo = history(C, ("10000", False), ("1000", False))  # a typed-then-corrected price
    assert counter_room(typo, D(0)) == D(9000) == counter_room(typo, D(0), beyond=True)
    assert counter_room(typo, D(9000), beyond=True) == 0  # it can go back only once


def test_a_price_waiting_holds_only_the_credit_its_pb_could_take() -> None:
    held = (sale(A, 1, "40000", fix=True),)
    acc = compute_account(held, (pay(1, 2, "40000"),), ())
    assert acc.credit == D("40000.00")  # it looks like credit...
    assert refundable_credit(acc, D(0)) == 0  # ...but the sale may still owe all of it
    part = compute_account((sale(A, 1, "30000", fix=True),), (pay(1, 2, "40000"),), ())
    assert part.held_for_prices == D("30000.00") and refundable_credit(part, D(0)) == D(10000)
    free = compute_account((sale(A, 1, "30000"),), (pay(1, 2, "40000"),), ())
    assert free.held_for_prices == 0
    assert refundable_credit(free, D(0)) == D(10000)
    assert refundable_credit(free, D(4000)) == D(6000)
    assert refundable_credit(free, D(12000)) == 0
    # a counter sale waiting for its price takes no money: it holds nothing
    cash = compute_account((sale(A, 1, "30000", credit=False, fix=True),), (pay(1, 2, "500"),), ())
    assert cash.held_for_prices == 0 and refundable_credit(cash, D(0)) == D(500)


def test_a_waiting_sale_is_marked_provisional() -> None:
    acc = compute_account((SaleItem(A, day(1), D("5000"), True, provisional=True),), (), ())
    found = acc.line(KIND_SALE, A)
    assert found is not None and found.provisional and found.remaining == D(5000)


def test_a_cancelled_payment_counts_nothing() -> None:
    acc = compute_account(SALES, (pay(1, 10, "12000", counted=False),), ())
    assert acc.balance == D("15000.00") and acc.allocations == ()


def test_a_sale_corrected_after_payment_rebalances_the_account_by_itself() -> None:
    corrected = (sale(A, 1, "8000"), SALES[1], SALES[2])
    acc = compute_account(corrected, (pay(1, 10, "12000"),), ())
    assert line(acc, A) == (D("8000"), D("8000"), 0)
    assert line(acc, B) == (D("5000"), D("4000"), D("1000"))
    assert acc.balance == D("1000.00")


def test_a_sale_voided_after_its_choice_lets_the_money_flow_on() -> None:
    acc = compute_account((SALES[0], SALES[2]), (pay(1, 10, "5000", B),), ())
    assert line(acc, A) == (D("10000"), D("5000"), D("5000"))
    assert acc.balance == D("5000.00")


def test_a_sale_holding_a_cancelled_ticket_counts_nothing_until_its_price_is_corrected() -> None:
    held = (sale(A, 1, "10000", fix=True), SALES[1])
    acc = compute_account(held, (pay(1, 10, "3000", A),), ())
    assert acc.balance == D("2000.00")  # B only; the money ticked on A went to B
    fixed = next(x for x in acc.lines if x.item_id == A)
    assert not fixed.counted and fixed.paid == 0 and fixed.remaining == 0
    assert acc.to_correct == (fixed,)
    assert line(acc, B) == (D("5000"), D("3000"), D("2000"))


def test_an_opening_line_is_owed_like_the_oldest_sale() -> None:
    opening = OpeningItem(opening_id=1, day=day(1), amount=D("4000"))
    acc = compute_account(SALES, (pay(1, 10, "4000"),), (), openings=(opening,))
    first = acc.lines[0]
    assert first.kind == KIND_OPENING and first.remaining == 0
    assert acc.balance == D("15000.00")


def test_several_payments_in_order() -> None:
    acc = compute_account(SALES, (pay(2, 11, "6000"), pay(1, 10, "6000", B)), ())
    # P1 (the older) ticks B: 5000 on B, its last 1000 on A (the oldest); then P2: 6000 on A,
    # which still owes 3000.
    assert line(acc, B) == (D("5000"), D("5000"), 0)
    assert line(acc, A) == (D("10000"), D("7000"), D("3000"))
    assert acc.balance == D("3000.00")


@pytest.mark.parametrize(
    "bad",
    [
        lambda: compute_account((sale(1, 1, "1.005"),), (), ()),
        lambda: compute_account((SaleItem(1, DEC, 10.0, True),), (), ()),  # type: ignore[arg-type]
        lambda: compute_account((sale(1, 1, "-1"),), (), ()),
        lambda: compute_account((), (pay(1, 1, "0"),), ()),
        lambda: compute_account((), (), (RefundItem(1, DEC, D("0")),)),
        lambda: compute_account((sale(1, 1, "1"), sale(1, 2, "2")), (), ()),
        lambda: compute_account((), (pay(1, 1, "1"), pay(1, 2, "1")), ()),
        lambda: compute_account((), (pay(1, 1, "NaN"),), ()),
    ],
)
def test_a_wrong_amount_or_a_repeated_row_raises(bad: object) -> None:
    with pytest.raises((TypeError, ValueError)):
        bad()  # type: ignore[operator]


# --- properties over random accounts ---------------------------------------------------------


def _amount(rng: random.Random, cents: bool) -> Decimal:
    whole = rng.choice([0, 1, 50, 999, 5000, 24000, 123456])
    if whole == 0 and not cents:
        whole = 1
    return D(whole) + (D(rng.randint(0, 99)) / 100 if cents else 0)


def _random_account(
    rng: random.Random, start: int = 1
) -> tuple[list[SaleItem], list[PaymentItem], list[RefundItem], list[OpeningItem]]:
    cents = rng.random() < 0.3
    sales = [
        SaleItem(
            sale_id=start + i,
            day=day(rng.randint(1, 28)),
            pb=_amount(rng, cents),
            on_credit=rng.random() < 0.6,
            to_correct=rng.random() < 0.1,
            provisional=rng.random() < 0.2,
            all_cancelled=rng.random() < 0.05,
            before=tuple(
                (_amount(rng, cents), rng.random() < 0.3) for _ in range(rng.randint(0, 3))
            ),
            counter_given=_amount(rng, cents) if rng.random() < 0.25 else D(0),
        )
        for i in range(rng.randint(0, 12))
    ]
    # some versions corrected the same day: the till keeps a part of ``before``
    sales = [
        replace(s, till_before=tuple(pb for pb, _c in s.before if rng.random() < 0.6))
        if rng.random() < 0.3
        else s
        for s in sales
    ]
    ids = [s.sale_id for s in sales] + [start + 500]  # a sale gone from the account
    payments = [
        PaymentItem(
            payment_id=start + i,
            day=day(rng.randint(1, 28)),
            amount=_amount(rng, cents) or D(1),
            chosen=tuple(rng.sample(ids, rng.randint(0, min(3, len(ids))))),
            counted=rng.random() < 0.85,
        )
        for i in range(rng.randint(0, 8))
    ]
    refunds = [
        RefundItem(
            refund_id=start + i,
            day=day(rng.randint(1, 28)),
            amount=_amount(rng, cents) or D(1),
            counted=rng.random() < 0.7,
            at_counter=(counter := rng.random() < 0.3),
            sale_id=rng.choice(ids) if counter else None,
        )
        for i in range(rng.randint(0, 3))
    ]
    openings = (
        [OpeningItem(opening_id=start, day=day(1), amount=_amount(rng, cents))]
        if rng.random() < 0.2
        else []
    )
    return sales, payments, refunds, openings


def _check(acc: AccountTotals, payments: list[PaymentItem]) -> None:
    counted = [p for p in payments if p.counted]
    # the parts add up to the balance
    assert acc.remaining_total - acc.credit == acc.balance
    assert acc.balance == acc.owed_total - acc.at_sale_total - acc.payments_total
    assert acc.payments_total == sum((p.amount for p in counted), D(0))
    assert sum((x.remaining for x in acc.lines), D(0)) == acc.remaining_total
    # every line: price + counter debt = paid at the sale + paid since + still owed; never
    # below zero
    for x in acc.lines:
        assert x.remaining >= 0 and x.paid >= 0 and x.at_sale >= 0 and x.counter_owed >= 0
        if x.counted:
            assert x.at_sale + x.paid + x.remaining == x.price + x.counter_owed == x.owed
        else:
            assert x.at_sale == x.paid == x.remaining == x.counter_owed == 0
    # nothing paid twice: what a payment spread plus what it left equals its amount
    for p in counted:
        spread = sum((a.amount for a in acc.allocations if a.payment_id == p.payment_id), D(0))
        assert spread + acc.unspent.get(p.payment_id, D(0)) == p.amount
    assert all(a.amount > 0 for a in acc.allocations)
    for x in acc.lines:
        got = sum(
            (a.amount for a in acc.allocations if (a.kind, a.item_id) == (x.kind, x.item_id)),
            D(0),
        )
        assert got == x.paid
    assert {a.payment_id for a in acc.allocations} <= {p.payment_id for p in counted}
    # a credit and a debt never stand side by side
    assert acc.credit == 0 or acc.remaining_total == 0
    assert acc.credit >= 0
    assert 0 <= acc.held_for_prices <= acc.credit
    unpaid = [x.day for x in acc.lines if x.remaining > 0]
    assert acc.oldest_unpaid == (min(unpaid) if unpaid else None)
    for value in (acc.balance, acc.credit, acc.remaining_total):
        assert value == value.quantize(D("0.01"))


def _check_kinds(acc: AccountTotals, sales: list[SaleItem]) -> None:
    """A credit sale is never paid by its method; a counter sale is paid in full at the sale;
    cash given back at the counter beyond what a sale allows is owed on its line; only a sale
    waiting for a person is provisional (a « said paid » one is not: it stays in reminders)."""
    for s in sales:
        found = acc.line(KIND_SALE, s.sale_id)
        assert found is not None
        assert found.provisional == s.provisional
        assert found.refunded_at_counter == s.counter_given
        if s.counted:
            allowed = D(0) if s.credit_sale else s.rises - s.keeps
            assert found.counter_owed == max(D(0), s.counter_given - allowed)
            # given back beyond what it allows is never without its debt
            assert s.counter_given - found.counter_owed <= allowed
        if s.credit_sale:
            assert found.at_sale == 0
            assert found.said_paid == (not s.on_credit)
        elif s.counted:
            assert found.at_sale == found.price and not found.said_paid
            assert found.paid + found.remaining == found.counter_owed


@pytest.mark.parametrize("seed", range(400))
def test_property_the_parts_always_add_up(seed: int) -> None:
    rng = random.Random(seed)  # noqa: S311 - test data, not security
    sales, payments, refunds, openings = _random_account(rng)
    acc = compute_account(sales, payments, refunds, openings=openings)
    _check(acc, payments)
    _check_kinds(acc, sales)
    # the order rows come in changes nothing
    for items in (sales, payments, refunds):
        rng.shuffle(items)
    again = compute_account(sales, payments, refunds, openings=openings)
    assert again == acc


@pytest.mark.parametrize("seed", range(150))
def test_property_merged_accounts_add_their_balances(seed: int) -> None:
    rng = random.Random(10_000 + seed)  # noqa: S311 - test data, not security
    one = _random_account(rng, start=1)
    two = _random_account(rng, start=1000)
    first = compute_account(one[0], one[1], one[2], openings=one[3])
    second = compute_account(two[0], two[1], two[2], openings=two[3])
    merged = compute_account(
        one[0] + two[0], one[1] + two[1], one[2] + two[2], openings=one[3] + two[3]
    )
    _check(merged, one[1] + two[1])
    assert merged.balance == first.balance + second.balance
    assert merged.payments_total == first.payments_total + second.payments_total


@pytest.mark.parametrize("seed", range(150))
def test_property_a_choice_changes_where_money_goes_never_how_much(seed: int) -> None:
    rng = random.Random(20_000 + seed)  # noqa: S311 - test data, not security
    sales, payments, refunds, openings = _random_account(rng)
    plain = [PaymentItem(p.payment_id, p.day, p.amount, (), p.counted) for p in payments]
    chosen = compute_account(sales, payments, refunds, openings=openings)
    oldest = compute_account(sales, plain, refunds, openings=openings)
    assert chosen.balance == oldest.balance and chosen.credit == oldest.credit
    assert chosen.remaining_total == oldest.remaining_total


def _worst(s: SaleItem) -> SaleItem:
    return replace(s, to_correct=False, all_cancelled=False, till_before=s.till[:-1])


@pytest.mark.parametrize("seed", range(300))
def test_property_a_price_waiting_holds_only_what_its_pb_could_take(seed: int) -> None:
    rng = random.Random(40_000 + seed)  # noqa: S311 - test data, not security
    sales, payments, refunds, openings = _random_account(rng)
    acc = compute_account(sales, payments, refunds, openings=openings)
    # a counter sale: what it would allow at worst, corrected at its P.B the same day as the
    # last price of its till (which it then replaces)
    waits = sum(
        (
            s.pb + s.counter_given
            if s.credit_sale
            else max(D(0), s.counter_given - _worst(s).allowed)
            for s in sales
            if not s.counted
        ),
        D(0),
    )
    assert acc.held_for_prices == min(acc.credit, waits)
    # whatever price each sale waiting is corrected to (at most its P.B), the credit left is
    # never less than what may be given back now
    fixed = [
        replace(
            s, to_correct=False, pb=(s.pb * D(rng.randint(0, 100)) / 100).quantize(D("0.01")),
            till_before=s.till[:-1] if rng.random() < 0.5 else s.till,  # the same day, or not
        )
        if s.to_correct
        else s
        for s in sales
    ]  # fmt: skip
    after = compute_account(fixed, payments, refunds, openings=openings)
    assert after.credit >= refundable_credit(acc, D(0))


# --- properties over random histories ---------------------------------------------------------

PENDING, COUNTED, REJECTED = "pending", "counted", "rejected"
PRICES = [D(p) for p in ("0", "100", "300", "400", "600", "1000", "2500", "999.99")]


@dataclass
class _Sale:
    sale_id: int
    versions: list[tuple[Decimal, bool]]
    days: list[int]  # the day each version was saved
    gone: list[bool]  # each version voided or holding a cancelled ticket
    to_correct: bool = False
    all_cancelled: bool = False
    voided: bool = False
    lost: Decimal = D(0)  # the most it ever lost in price while a counter sale
    given: Decimal = D(0)  # counted cash given back at the counter on it

    def item(self) -> SaleItem:
        *before, (pb, on_credit) = self.versions
        stood = standing([day(n) for n in self.days], self.gone)[:-1]
        return SaleItem(
            self.sale_id, day(1), pb, on_credit, to_correct=self.to_correct,
            all_cancelled=self.all_cancelled, voided=self.voided, before=tuple(before),
            till_before=tuple(p for (p, _c), last in zip(before, stood, strict=True) if last),
            counter_given=self.given,
        )  # fmt: skip

    def edit(self, rng: random.Random, pb: Decimal, on_credit: bool, n: int) -> None:
        self.versions.append((pb, on_credit))
        self.days.append(self.days[-1] if rng.random() < 0.3 else n)  # sometimes the same day
        self.gone.append(self.voided or self.to_correct)


@dataclass
class _Refund:
    refund_id: int
    amount: Decimal
    sale_id: int | None
    state: str


@dataclass
class _World:
    rng: random.Random
    sales: dict[int, _Sale] = field(default_factory=dict)
    payments: list[PaymentItem] = field(default_factory=list)
    refunds: list[_Refund] = field(default_factory=list)
    recorded: Decimal = D(0)  # every payment ever recorded, cancelled ones included

    def items(self) -> list[SaleItem]:
        for s in self.sales.values():
            s.given = sum(
                (r.amount for r in self.refunds if r.sale_id == s.sale_id and r.state == COUNTED),
                D(0),
            )
        return [s.item() for s in self.sales.values() if not s.voided]

    def totals(self) -> AccountTotals:
        refunds = [
            RefundItem(r.refund_id, day(2), r.amount, r.state == COUNTED, r.sale_id is not None,
                       r.sale_id)
            for r in self.refunds
        ]  # fmt: skip
        return compute_account(self.items(), self.payments, refunds)

    def given(self, sale_id: int, besides: int | None = None) -> Decimal:
        return sum(
            (
                r.amount
                for r in self.refunds
                if r.sale_id == sale_id and r.state != REJECTED and r.refund_id != besides
            ),
            D(0),
        )

    def waiting(self, besides: int | None = None) -> Decimal:
        return sum(
            (
                r.amount
                for r in self.refunds
                if r.sale_id is None and r.state == PENDING and r.refund_id != besides
            ),
            D(0),
        )

    def note_losses(self) -> None:
        for s in self.sales.values():
            item = s.item()
            if not item.credit_sale:
                s.lost = max(s.lost, item.rises - item.keeps)

    def allowed(self, r: _Refund, *, beyond: bool, besides: int | None = None) -> bool:
        if r.sale_id is not None:
            item = self.sales[r.sale_id].item()
            return r.amount <= counter_room(item, self.given(r.sale_id, besides), beyond=beyond)
        return r.amount <= refundable_credit(self.totals(), self.waiting(besides))

    def counted(self, r: _Refund) -> None:
        """What must hold the moment money leaves."""
        if r.sale_id is None:  # all of it was the client's: no refund line left unpaid
            assert self.totals().remaining_total == 0
            return
        s = self.sales[r.sale_id]
        self.items()
        item = s.item()
        assert not item.credit_sale and item.counter_owed == 0  # within what it allows now
        assert self.given(r.sale_id) <= s.lost


def _step(w: _World, n: int) -> None:
    rng = w.rng
    live = [s for s in w.sales.values() if not s.voided]
    what = rng.random()
    if what < 0.15 or not w.sales:
        w.sales[n] = _Sale(n, [(rng.choice(PRICES), rng.random() < 0.4)], [n], [False])
    elif what < 0.40 and live:
        s = rng.choice(live)
        on_credit = s.versions[-1][1] if rng.random() < 0.8 else not s.versions[-1][1]
        s.edit(rng, rng.choice(PRICES), on_credit, n)
    elif what < 0.45 and live:
        s = rng.choice(live)  # a ticket cancelled or restored: a version, its P.B sometimes 0
        s.to_correct = not s.to_correct
        s.all_cancelled = s.to_correct and rng.random() < 0.5
        pb = D(0) if s.all_cancelled and rng.random() < 0.5 else s.versions[-1][0]
        s.edit(rng, pb, s.versions[-1][1], n)
    elif what < 0.50 and live:
        s = rng.choice(live)
        s.voided = True
        s.edit(rng, s.versions[-1][0], s.versions[-1][1], n)
    elif what < 0.62:
        amount = rng.choice(PRICES[1:])
        chosen = (rng.choice(live).sale_id,) if live and rng.random() < 0.3 else ()
        w.payments.append(PaymentItem(n, day(rng.randint(1, 3)), amount, chosen))
        w.recorded += amount
    elif what < 0.65 and w.payments:
        i = rng.randrange(len(w.payments))
        w.payments[i] = replace(w.payments[i], counted=False)
    elif what < 0.90:
        manager = rng.random() < 0.5
        sale_id = rng.choice(list(w.sales)) if rng.random() < 0.6 else None
        r = _Refund(n, rng.choice(PRICES[1:]), sale_id, COUNTED if manager else PENDING)
        beyond = manager and sale_id is not None and rng.random() < 0.3
        if w.allowed(r, beyond=beyond):
            w.refunds.append(r)
            if manager:
                w.counted(r)
    else:
        waiting = [r for r in w.refunds if r.state == PENDING]
        if waiting:
            r = rng.choice(waiting)
            if rng.random() < 0.2:
                r.state = REJECTED
            elif w.allowed(r, beyond=False, besides=r.refund_id):
                r.state = COUNTED
                w.counted(r)
    w.note_losses()


@pytest.mark.parametrize("seed", range(500))
def test_property_no_more_money_leaves_than_payments_and_what_counter_sales_lost(
    seed: int,
) -> None:
    """Random histories of versions (price and method changes, cancelled tickets, voids, each
    a version, sometimes the same day, a cancellation sometimes at P.B 0), payments and their
    cancellations, refunds asked by the accountant or the manager (the manager sometimes
    beyond the limit), approvals and rejections, each refund accepted only by
    the rules (``counter_room``, ``refundable_credit``, checked again on approval). The moment
    money leaves, all of it was the client's; at the end, everything given back never exceeds
    the payments recorded plus what the counter sales lost in price; a credit sale is never
    paid by its method; after any history, cash given back at the counter on a sale never
    exceeds what it allows without the excess being owed; the parts add up; no debt beside a
    credit."""
    w = _World(random.Random(60_000 + seed))  # noqa: S311 - test data, not security
    for n in range(1, w.rng.randint(5, 40)):
        _step(w, n)
    given = sum((r.amount for r in w.refunds if r.state == COUNTED), D(0))
    lost = sum((s.lost for s in w.sales.values()), D(0))
    assert given <= w.recorded + lost
    by_sale: dict[int, Decimal] = {}
    for r in w.refunds:
        if r.sale_id is not None and r.state != REJECTED:
            by_sale[r.sale_id] = by_sale.get(r.sale_id, D(0)) + r.amount
    for sale_id, amount in by_sale.items():
        assert amount <= w.sales[sale_id].lost
    acc = w.totals()
    _check(acc, w.payments)
    _check_kinds(acc, w.items())


def test_a_price_corrected_with_its_cancellation_caps_what_goes_back_without_confirming() -> None:
    sold = SaleItem(
        1, day(1), D(600), False, to_correct=True, all_cancelled=True,
        before=((D(1000), False),), till_before=(D(1000),), cancel_price=D(600),
    )  # fmt: skip
    assert counter_room(sold, D(0)) == D(600) and counter_room(sold, D(250)) == D(350)
    assert counter_room(sold, D(700)) == 0
    assert counter_room(sold, D(0), beyond=True) == D(1000)
    assert counter_room(replace(sold, cancel_price=D(2000)), D(0)) == D(1000)

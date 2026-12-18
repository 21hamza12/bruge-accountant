"""The arithmetic of a client's account (phase G, slice G2): pure, no database.

Hand-checked examples first, then properties over random accounts: the parts always add up to
the balance, nothing is paid twice, nothing is owed below zero, a credit and a debt never stand
side by side, merging two accounts adds their balances, and the order the rows come in changes
nothing."""

from __future__ import annotations

import random
from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal

import pytest

from app.client_ledger import (
    ANSWER_OWED,
    ANSWER_RECEIVED,
    DOUBT_CREDIT,
    DOUBT_RAISED,
    KIND_OPENING,
    KIND_REFUND,
    KIND_SALE,
    AccountTotals,
    CounterAnswer,
    CounterDoubt,
    OpeningItem,
    PaymentItem,
    RefundItem,
    SaleItem,
    compute_account,
    counter_doubt,
    counter_room,
    refundable_credit,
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


def test_money_given_back_at_the_counter_for_a_sale_paid_there_moves_nothing() -> None:
    """The cash was paid at the sale (10 000); the corrected P.B (7 000) says what is kept."""
    corrected = (
        SALES[0],
        SALES[1],
        SaleItem(C, day(3), D("7000"), False, counter_received=D(10000)),
    )
    refund = RefundItem(refund_id=1, day=day(4), amount=D("3000"), at_counter=True, sale_id=C)
    acc = compute_account(corrected, (), (refund,))
    assert acc.balance == D("15000.00")
    paid_at_counter = next(x for x in acc.lines if x.item_id == C)
    assert paid_at_counter.refunded_at_counter == D("3000") and paid_at_counter.counter_excess == 0
    assert acc.counter_refunds_total == D("3000.00")


def answered(item: SaleItem, said: str, given: str) -> SaleItem:
    """``item`` with a person's answer on the doubt it shows once ``given`` went back."""
    doubt = counter_doubt(item, D(given))
    assert doubt is not None
    return replace(
        item, answer=CounterAnswer(said, doubt.kind, doubt.received, doubt.given, doubt.pb)
    )


def test_a_price_raised_after_cash_went_back_is_a_doubt_until_a_person_answers() -> None:
    """3 000 went back once the P.B was 7 000; then the P.B is put back to 10 000, paid at the
    counter. Either the client paid the 3 000 again (nothing owed) or not (3 000 owed): no
    plain debt until a person says which."""
    raised = SaleItem(C, day(3), D("10000"), False, counter_received=D(10000))
    refund = RefundItem(refund_id=1, day=day(4), amount=D("3000"), at_counter=True, sale_id=C)
    acc = compute_account((raised,), (), (refund,))
    found = acc.line(KIND_SALE, C)
    assert acc.balance == 0 and found is not None and found.provisional
    assert found.counter_doubt == CounterDoubt(
        DOUBT_RAISED, D(10000), D(3000), D(10000), D(3000), None
    )
    assert acc.doubts == (found,)
    owed = compute_account((answered(raised, ANSWER_OWED, "3000"),), (), (refund,))
    found = owed.line(KIND_SALE, C)
    assert owed.balance == D("3000.00") and found is not None and not found.provisional
    assert found.counter_excess == D("3000") and owed.doubts == ()
    paid = compute_account((answered(raised, ANSWER_RECEIVED, "3000"),), (), (refund,))
    assert paid.balance == 0 and not paid.lines[0].provisional


def test_a_sale_paid_at_the_counter_then_put_on_credit_is_a_doubt_until_a_person_answers() -> None:
    """Review 2, A: 1 000 paid in cash, P.B corrected to 600 and 400 given back, then the sale
    goes to « Crédit » at 800: 200 owed if the cash was real, 1 200 if not. Until a person
    answers, what the sale says now (800), provisional, and the 400 is no debt."""
    now_credit = SaleItem(C, day(3), D("800"), True, counter_received=D(1000))
    refund = RefundItem(refund_id=1, day=day(4), amount=D("400"), at_counter=True, sale_id=C)
    acc = compute_account((now_credit,), (), (refund,))
    found = acc.line(KIND_SALE, C)
    assert acc.balance == D("800.00") and found is not None and found.provisional
    assert [x.kind for x in acc.lines] == [KIND_SALE]
    assert found.counter_doubt == CounterDoubt(DOUBT_CREDIT, D(1000), D(400), D(800), D(400), None)
    received = compute_account((answered(now_credit, ANSWER_RECEIVED, "400"),), (), (refund,))
    found = received.line(KIND_SALE, C)
    assert received.balance == D("200.00") and found is not None and not found.provisional
    assert found.at_sale == D(600)
    nothing = compute_account((answered(now_credit, ANSWER_OWED, "400"),), (), (refund,))
    assert nothing.balance == D("1200.00") and [x.kind for x in nothing.lines] == [
        KIND_SALE, KIND_REFUND,
    ]  # fmt: skip
    # the answer covers the figures it was given on: another P.B, the doubt is back
    stale = replace(answered(now_credit, ANSWER_OWED, "400"), pb=D(900))
    again = compute_account((stale,), (), (refund,))
    assert again.balance == D("900.00") and again.lines[0].provisional


def test_what_may_be_given_back_at_the_counter() -> None:
    cash = SaleItem(C, day(3), D("7000"), False, counter_received=D(7000))
    assert counter_room(cash, D(0)) == 0  # nothing is no longer due: correct the P.B first
    corrected = SaleItem(C, day(3), D("3000"), False, counter_received=D(7000))
    assert counter_room(corrected, D(0)) == D(4000)
    assert counter_room(corrected, D(4000)) == 0  # counted and waiting together
    on_credit = SaleItem(C, day(3), D("7000"), True, counter_received=D(7000))
    assert counter_room(on_credit, D(0)) == 0  # nobody said yet the cash was received
    paid_more = SaleItem(C, day(3), D("800"), True, counter_received=D(1000))
    assert counter_room(answered(paid_more, ANSWER_RECEIVED, "0"), D(0)) == D(200)
    assert counter_room(answered(paid_more, ANSWER_OWED, "0"), D(0)) == 0
    # its price waits with a live ticket left: it keeps at most its current P.B
    waits = SaleItem(C, day(3), D("3000"), False, to_correct=True, counter_received=D(7000))
    assert counter_room(waits, D(0)) == D(4000)
    # every ticket cancelled, or the sale voided: it keeps nothing
    cancelled = replace(waits, all_cancelled=True)
    assert counter_room(cancelled, D(0)) == D(7000) and counter_room(cancelled, D(7000)) == 0
    voided = replace(cash, voided=True)
    assert counter_room(voided, D(2000)) == D(5000)
    assert counter_room(replace(on_credit, voided=True), D(0)) == 0  # it said « Crédit »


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


# --- properties ------------------------------------------------------------------------------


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
            on_credit=rng.random() < 0.7,
            to_correct=rng.random() < 0.1,
            counter_received=_amount(rng, cents) if rng.random() < 0.4 else D(0),
            provisional=rng.random() < 0.2,
            all_cancelled=rng.random() < 0.05,
        )
        for i in range(rng.randint(0, 12))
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
    given: dict[int, Decimal] = {}
    for r in refunds:
        if r.counted and r.at_counter and r.sale_id is not None:
            given[r.sale_id] = given.get(r.sale_id, D(0)) + r.amount
    for i, s in enumerate(sales):
        doubt = counter_doubt(s, given.get(s.sale_id, D(0)))
        if doubt is not None and rng.random() < 0.5:
            said = rng.choice([ANSWER_RECEIVED, ANSWER_OWED])
            stale = rng.random() < 0.2  # an answer given on other figures counts nothing
            pb = doubt.pb + 1 if stale else doubt.pb
            sales[i] = replace(
                s, answer=CounterAnswer(said, doubt.kind, doubt.received, doubt.given, pb)
            )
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
    # every line: price = paid at the sale + paid since + still owed; never below zero
    for x in acc.lines:
        assert x.remaining >= 0 and x.paid >= 0 and x.at_sale >= 0
        if x.counted:
            assert x.at_sale + x.paid + x.remaining == x.price
        else:
            assert x.at_sale == x.paid == x.remaining == 0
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
    unpaid = [x.day for x in acc.lines if x.remaining > 0]
    assert acc.oldest_unpaid == (min(unpaid) if unpaid else None)
    for value in (acc.balance, acc.credit, acc.remaining_total):
        assert value == value.quantize(D("0.01"))


@pytest.mark.parametrize("seed", range(400))
def test_property_the_parts_always_add_up(seed: int) -> None:
    rng = random.Random(seed)  # noqa: S311 - test data, not security
    sales, payments, refunds, openings = _random_account(rng)
    acc = compute_account(sales, payments, refunds, openings=openings)
    _check(acc, payments)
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


@pytest.mark.parametrize("seed", range(300))
def test_property_given_back_at_the_counter_never_exceeds_what_was_received(seed: int) -> None:
    """A sale goes through random versions (P.B, « Crédit » or not, a cancelled ticket or every
    ticket cancelled, voided at the end or not, a person's answer or not); after each, a refund
    at the counter of a random amount is asked and accepted only within ``counter_room`` (what
    is counted and what waits together). At every step what was given back never exceeds what
    the sale said was received at the counter, and the account never turns it into a debt
    without a person's answer."""
    rng = random.Random(30_000 + seed)  # noqa: S311 - test data, not security
    highest = D(0)
    given = D(0)
    item = SaleItem(A, day(1), D(0), True)
    for _ in range(rng.randint(1, 8)):
        pb = _amount(rng, rng.random() < 0.3)
        on_credit = rng.random() < 0.4
        if not on_credit:
            highest = max(highest, pb)
        fix = rng.random() < 0.15
        item = SaleItem(
            A, day(1), pb, on_credit, to_correct=fix, counter_received=highest,
            all_cancelled=fix and rng.random() < 0.5,
        )  # fmt: skip
        if rng.random() < 0.3 and counter_doubt(item, given) is not None:
            item = answered(item, rng.choice([ANSWER_RECEIVED, ANSWER_OWED]), str(given))
        asked = _amount(rng, False)
        if asked <= counter_room(item, given):
            given += asked
        assert given <= highest  # never more than was received at the counter
    if rng.random() < 0.2:
        item = replace(item, voided=True)
        asked = _amount(rng, False)
        if asked <= counter_room(item, given):
            given += asked
        assert given <= highest
        return
    refund = RefundItem(1, day(2), given, at_counter=True, sale_id=A) if given else None
    acc = compute_account((item,), (), (refund,) if refund else ())
    found = acc.line(KIND_SALE, A)
    assert found is not None
    doubt = found.counter_doubt
    if not item.counted:
        assert found.at_sale == 0 and acc.balance == 0
        return
    if doubt is not None and doubt.answer is None:
        # the sale's history contradicts itself: provisional, and what went back is no debt
        assert found.provisional and found.counter_excess == 0
        assert acc.balance == (item.pb if item.on_credit else 0)
    elif doubt is not None and doubt.answer == ANSWER_OWED:
        assert not found.provisional and found.counter_excess == doubt.excess
        assert acc.balance == (item.pb + given if item.on_credit else doubt.excess)
    elif doubt is not None:  # received: it counts as paid on that sale, less what went back
        assert not found.provisional and found.counter_excess == 0
        expected = max(D(0), item.pb - (highest - given)) if item.on_credit else D(0)
        assert acc.balance == expected
    else:  # no doubt: paid at the counter in full, or on credit and never paid there
        assert not found.provisional and found.counter_excess == 0
        assert acc.balance == (item.pb if item.on_credit else 0)


@pytest.mark.parametrize("seed", range(300))
def test_property_no_line_is_a_plain_debt_when_its_sale_may_have_been_paid(seed: int) -> None:
    """Over random accounts: a line whose sale's counter history contradicts itself is
    provisional until a person answers, and money given back at the counter is only ever
    owed once a person answered that it is."""
    rng = random.Random(50_000 + seed)  # noqa: S311 - test data, not security
    sales, payments, refunds, openings = _random_account(rng)
    acc = compute_account(sales, payments, refunds, openings=openings)
    _check(acc, payments)
    by_id = {s.sale_id: s for s in sales}
    for x in acc.lines:
        if x.kind == KIND_SALE and x.counter_doubt is not None and x.counter_doubt.answer is None:
            assert x.provisional and x.counter_excess == 0
        if x.kind == KIND_SALE and x.counter_excess > 0:
            assert x.counter_doubt is not None and x.counter_doubt.answer == ANSWER_OWED
    owed_back = {r.sale_id for r in refunds if r.at_counter and r.counted}
    counter_lines = [
        x for x in acc.lines
        if x.kind == KIND_REFUND
        and next(r for r in refunds if r.refund_id == x.item_id).at_counter
    ]  # fmt: skip
    for x in counter_lines:
        refund = next(r for r in refunds if r.refund_id == x.item_id)
        assert refund.sale_id in owed_back
        line = acc.line(KIND_SALE, refund.sale_id or 0)
        assert line is not None and line.counter_doubt is not None
        assert line.counter_doubt.answer == ANSWER_OWED and by_id[refund.sale_id or 0].on_credit


@pytest.mark.parametrize("seed", range(300))
def test_property_a_price_waiting_holds_only_what_its_pb_could_take(seed: int) -> None:
    rng = random.Random(40_000 + seed)  # noqa: S311 - test data, not security
    sales, payments, refunds, openings = _random_account(rng)
    acc = compute_account(sales, payments, refunds, openings=openings)
    waiting = _amount(rng, False) if rng.random() < 0.5 else D(0)
    free = refundable_credit(acc, waiting)
    assert 0 <= free <= acc.credit and 0 <= acc.held_for_prices <= acc.credit
    assert free == max(D(0), acc.credit - acc.held_for_prices - waiting)
    if not any(s.to_correct for s in sales):
        assert acc.held_for_prices == 0
    # whatever price each sale waiting is corrected to (at most its P.B), the credit left is
    # never less than what may be given back now
    fixed = [
        replace(s, to_correct=False, pb=(s.pb * D(rng.randint(0, 100)) / 100).quantize(D("0.01")))
        if s.to_correct
        else s
        for s in sales
    ]
    after = compute_account(fixed, payments, refunds, openings=openings)
    assert after.credit >= acc.credit - acc.held_for_prices

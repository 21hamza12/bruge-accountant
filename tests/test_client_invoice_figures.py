"""The figures of a client invoice (phase G3): pure, no database. They are read from the very
lines of the account at the moment of issue, so an invoice and the account always agree;
hand-checked examples, then properties over random accounts (the lines, what was paid and what
remains add up and match the account; an invoice never moves the account)."""

from __future__ import annotations

import random
from dataclasses import replace
from decimal import Decimal

import pytest

from app.client_ledger import (
    KIND_SALE,
    PaymentItem,
    compute_account,
    invoice_figures,
    share,
)
from tests.test_client_ledger import SALES, _random_account, day, pay, sale

D = Decimal
A, B, C = 1, 2, 3


def test_an_invoice_shows_the_price_what_was_paid_and_what_remains() -> None:
    """A 10 000 and B 5 000 on credit, C 7 000 cash; 12 000 paid: A is paid, B has 2 000 on it."""
    acc = compute_account(SALES, [pay(1, 6, "12000")], [])
    figures = invoice_figures(acc, [B])
    [line] = figures.lines
    assert (line.sale_id, line.amount, line.paid, line.remaining) == (B, D(5000), D(2000), D(3000))
    assert (figures.total, figures.paid, figures.remaining) == (D(5000), D(2000), D(3000))
    nothing_paid = invoice_figures(compute_account(SALES, [], []), [B, A])
    assert [x.sale_id for x in nothing_paid.lines] == [A, B]  # oldest first, as on the account
    assert (nothing_paid.total, nothing_paid.paid, nothing_paid.remaining) == (
        D(15000), D(0), D(15000),
    )  # fmt: skip


@pytest.mark.parametrize(
    "picked",
    [[A], [C], [A, B], [], [B, B], [99]],
    ids=["paid", "counter sale", "one paid", "none", "twice", "not on the account"],
)
def test_what_cannot_be_invoiced_raises(picked: list[int]) -> None:
    acc = compute_account(SALES, [pay(1, 6, "12000")], [])
    with pytest.raises(ValueError):
        invoice_figures(acc, picked)


def test_a_sale_to_correct_or_with_a_counter_debt_cannot_be_invoiced() -> None:
    fixing = sale(4, 2, "3000", fix=True)
    owing = sale(5, 2, "3000")
    owing = replace(owing, counter_given=D(500))  # cash given back on a credit sale: owed
    acc = compute_account([fixing, owing], [], [])
    for sale_id in (4, 5):
        with pytest.raises(ValueError):
            invoice_figures(acc, [sale_id])


def test_one_price_on_the_first_ticket() -> None:
    assert share(D("24000.00"), 3) == (D("24000.00"), D("0.00"), D("0.00"))
    assert share(D("500.00"), 0) == (D("500.00"),)


@pytest.mark.parametrize("seed", range(300))
def test_property_an_invoice_adds_up_and_matches_the_account(seed: int) -> None:
    rng = random.Random(seed)  # noqa: S311 - test data, not security
    sales, payments, refunds, openings = _random_account(rng)
    acc = compute_account(sales, payments, refunds, openings=openings)
    open_lines = [
        x
        for x in acc.lines
        if x.kind == KIND_SALE and x.counted and x.counter_owed == 0 and x.remaining > 0
    ]
    if not open_lines:
        return
    picked = rng.sample(open_lines, rng.randint(1, len(open_lines)))
    figures = invoice_figures(acc, [x.item_id for x in picked])
    assert figures.paid + figures.remaining == figures.total
    assert figures.total == sum((x.amount for x in figures.lines), D(0))
    assert figures.remaining == sum((x.remaining for x in figures.lines), D(0))
    assert figures.remaining <= acc.remaining_total and acc.credit == 0
    for x in figures.lines:
        line = acc.line(KIND_SALE, x.sale_id)
        assert line is not None
        assert (x.amount, x.paid, x.remaining) == (
            line.price,
            line.at_sale + line.paid,
            line.remaining,
        )
        assert x.paid + x.remaining == x.amount and x.remaining > 0
    # an invoice is not an input of the account: computing it again changes nothing
    assert compute_account(sales, payments, refunds, openings=openings) == acc


def test_a_payment_after_the_invoice_shows_only_on_the_account() -> None:
    before = compute_account(SALES, [], [])
    issued = invoice_figures(before, [A, B])
    after = compute_account(SALES, [PaymentItem(1, day(9), D(4000))], [])
    assert issued.remaining == D(15000)  # frozen: what the invoice says does not move
    assert after.line(KIND_SALE, A).remaining == D(6000)  # type: ignore[union-attr]

"""An opening balance never takes a payment recorded before it started to count (G6, decision
32): through the real services (SQLite locally, Postgres in CI), and on the arithmetic alone,
where an account with no opening balance must compute exactly as before G6. Every name is
invented."""

from __future__ import annotations

import random
import secrets
from collections.abc import Sequence
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest

from app import client_accounts as ca
from app import client_alerts, client_reminders, client_reports, clients
from app import client_invoices as ci
from app import client_ledger as cl
from app import client_openings as co
from app.client_ledger import (
    KIND_OPENING,
    KIND_SALE,
    Allocation,
    OpeningItem,
    PaymentItem,
    RefundItem,
    SaleItem,
    compute_account,
)
from app.db import make_engine, make_session_factory
from tests.client_support import NOW, P1, P2, Office
from tests.conftest import migrate

D = Decimal
JAN = "2026-01-01"


def at(minutes: int) -> datetime:
    return NOW + timedelta(minutes=minutes)


@pytest.fixture
def office(db_url: str) -> Any:
    migrate(db_url)
    engine = make_engine(db_url)
    with make_session_factory(engine)() as s:
        yield Office(s)
    engine.dispose()


def key() -> str:
    return secrets.token_urlsafe(24)


def enter(
    w: Office, client_id: int, amount: str, minutes: int, *, who: Any = None, **kw: Any
) -> Any:
    written = co.enter_opening(
        w.db, who or w.manager, client_id, amount=amount, as_of=kw.pop("as_of", JAN),
        request_key=key(), now=at(minutes), **kw,
    )  # fmt: skip
    w.db.commit()
    return written.row


def pay(w: Office, client_id: int, amount: str, minutes: int, **kw: Any) -> int:
    written = ca.record_payment(
        w.db, w.accountant, client_id, amount=amount, method="cash",
        received_by_user_id=w.accountant.id, request_key=key(), now=at(minutes), **kw,
    )  # fmt: skip
    w.db.commit()
    return int(written.row.id)


def account(w: Office, client_id: int) -> ca.ClientAccount:
    return ca.get_account(w.db, w.accountant, client_id)


def spread(acc: ca.ClientAccount) -> list[tuple[str, int, Decimal]]:
    return [(x.kind, x.item_id, x.remaining) for x in acc.totals.lines]


# --- the reviewer's case ------------------------------------------------------------------------


def test_a_paid_invoice_stays_paid_when_an_older_opening_balance_comes(office: Office) -> None:
    client = office.found("Alpha Client", P1, pb="10000").id
    sale = account(office, client).sales[0].sale_id
    ci.create_invoice(office.db, office.accountant, client, sale_ids=[sale], request_key=key())
    office.db.commit()
    pay(office, client, "10000", 0)  # nothing ticked
    today = NOW.date() + timedelta(days=60)
    before = account(office, client)
    opening = enter(office, client, "5000", 1)  # the manager's: counts at once, dated earlier
    acc = account(office, client)
    assert acc.balance == D("5000.00") and acc.opening_owed == D("5000")
    assert acc.line(sale) is not None and acc.line(sale).remaining == 0  # type: ignore[union-attr]
    assert acc.totals.line(KIND_OPENING, opening.id).remaining == D("5000")  # type: ignore[union-attr]
    [view] = ci.invoices_of(office.db, office.accountant, acc)
    assert view.status == ci.STATUS_PAID and not view.overdue(today)
    reminder = client_reminders.prepare_reminder(office.db, office.accountant, client, today=today)
    assert reminder.rows == () and reminder.opening == D("5000")
    alerts = client_alerts.client_alerts(office.db, office.accountant, today)
    assert alerts is not None and alerts.overdue == 0 and alerts.overdue_amount == 0
    unpaid = client_reports.unpaid_invoices(office.db, office.accountant, today=today)
    assert unpaid.rows == () and unpaid.remaining == 0
    debts = co.opening_debts(office.db, office.accountant)
    assert [(d.client.id, d.remaining) for d in debts.rows] == [(client, D("5000"))]
    # cancelling it puts everything back as it was
    co.cancel_opening(office.db, office.manager, opening.id, reason="saisi par erreur", now=at(2))
    office.db.commit()
    after = account(office, client)
    assert after.balance == before.balance == 0
    assert [x for x in spread(after) if x[0] == KIND_SALE] == spread(before)
    assert co.opening_debts(office.db, office.accountant).rows == ()


def test_a_payment_recorded_at_the_same_moment_does_not_pay_it(office: Office) -> None:
    client = office.found("Alpha Client", P1, pb="10000").id
    pay(office, client, "10000", 0)
    enter(office, client, "5000", 0)  # the same instant: not proven after
    assert account(office, client).opening_owed == D("5000")


# --- payments recorded after --------------------------------------------------------------------


def test_a_payment_recorded_after_pays_the_opening_balance_first(office: Office) -> None:
    client = office.found("Alpha Client", P1, pb="10000").id
    opening = enter(office, client, "5000", 0)
    pay(office, client, "7000", 1)
    acc = account(office, client)
    assert acc.totals.line(KIND_OPENING, opening.id).paid == D("5000")  # type: ignore[union-attr]
    assert acc.line(acc.sales[0].sale_id).remaining == D("8000")  # type: ignore[union-attr]
    assert acc.balance == D("8000.00")


def test_a_payment_typed_later_with_a_past_date_pays_it(office: Office) -> None:
    client = office.found("Alpha Client", P1, pb="10000").id
    pay(office, client, "2000", 0, paid_on="2026-02-01")  # recorded before: the sale
    opening = enter(office, client, "5000", 1)
    pay(office, client, "3000", 2, paid_on="2026-01-15")  # recorded after, dated before
    acc = account(office, client)
    line = acc.totals.line(KIND_OPENING, opening.id)
    assert line is not None and line.paid == D("3000") and line.remaining == D("2000")
    assert acc.line(acc.sales[0].sale_id).remaining == D("8000")  # type: ignore[union-attr]


def test_a_ticked_payment_still_pays_its_sales(office: Office) -> None:
    client = office.found("Alpha Client", P1, pb="10000").id
    sale = account(office, client).sales[0].sale_id
    opening = enter(office, client, "5000", 0)
    pay(office, client, "7000", 1, chosen=[sale])
    acc = account(office, client)
    assert acc.line(sale).paid == D("7000")  # type: ignore[union-attr]
    assert acc.totals.line(KIND_OPENING, opening.id).remaining == D("5000")  # type: ignore[union-attr]


def test_the_accountants_opening_takes_only_payments_recorded_after_its_approval(
    office: Office,
) -> None:
    client = office.found("Alpha Client", P1, pb="10000").id
    opening = enter(office, client, "5000", 0, who=office.accountant)
    pay(office, client, "4000", 1)  # while it waits: the sale
    co.decide_opening(office.db, office.manager, opening.id, decision="approve", now=at(2))
    office.db.commit()
    acc = account(office, client)
    assert acc.totals.line(KIND_OPENING, opening.id).remaining == D("5000")  # type: ignore[union-attr]
    assert acc.line(acc.sales[0].sale_id).remaining == D("6000")  # type: ignore[union-attr]
    pay(office, client, "6000", 3)  # after the approval: the opening balance first
    acc = account(office, client)
    assert acc.totals.line(KIND_OPENING, opening.id).remaining == 0  # type: ignore[union-attr]
    assert acc.line(acc.sales[0].sale_id).remaining == D("5000")  # type: ignore[union-attr]
    assert acc.balance == D("5000.00")


def test_merged_clients_each_opening_balance_takes_only_what_came_after_it(
    office: Office,
) -> None:
    keep = office.found("Alpha Client", P1, pb="10000").id
    other = office.found("Beta Client", P2, pb="2000").id
    pay(office, keep, "10000", 0)  # before both: the sale
    first = enter(office, keep, "3000", 1, as_of="2026-03-01")
    pay(office, keep, "1000", 2)  # after the first only
    second = enter(office, other, "4000", 3, as_of="2026-01-01")  # older, but counts later
    clients.merge_clients(office.db, office.accountant, keep_id=keep, merge_id=other, now=at(4))
    office.db.commit()
    acc = account(office, keep)
    assert acc.totals.line(KIND_OPENING, first.id).remaining == D("2000")  # type: ignore[union-attr]
    assert acc.totals.line(KIND_OPENING, second.id).remaining == D("4000")  # type: ignore[union-attr]
    assert acc.balance == D("8000.00")  # 2 000 + 4 000 + the other client's sale
    pay(office, keep, "5000", 5)  # after both: the oldest debt first, the second one
    acc = account(office, keep)
    assert acc.totals.line(KIND_OPENING, second.id).remaining == 0  # type: ignore[union-attr]
    assert acc.totals.line(KIND_OPENING, first.id).remaining == D("1000")  # type: ignore[union-attr]


def test_a_credit_recorded_before_stands_beside_it_and_is_not_given_back(office: Office) -> None:
    client = office.found("Alpha Client", P1, pb="10000").id
    pay(office, client, "12000", 0)  # 2 000 of credit
    enter(office, client, "5000", 1)
    acc = account(office, client)
    assert acc.totals.credit == D("2000") and acc.opening_owed == D("5000")
    assert acc.balance == D("3000.00")
    assert acc.available_credit == 0  # the client owes more than the credit


# --- the arithmetic: no opening balance, nothing changes ----------------------------------------


def _before_g6(
    sales: Sequence[SaleItem], payments: Sequence[PaymentItem], refunds: Sequence[RefundItem]
) -> tuple[list[cl._Open], list[Allocation], dict[int, Decimal]]:
    """The spread as G5 built it (one cursor, every payment over every line), kept here as the
    reference an account with no opening balance must still match."""
    lines = cl._lines(list(sales), [], list(refunds))
    by_key = {(x.kind, x.item_id): x for x in lines}
    counted = sorted((p for p in payments if p.counted), key=lambda p: (p.day, p.payment_id))
    left = {p.payment_id: p.amount for p in counted}
    allocations: list[Allocation] = []

    def take(p: PaymentItem, target: cl._Open, chosen: bool) -> None:
        amount = min(left[p.payment_id], target.remaining)
        if amount <= 0:
            return
        target.paid += amount
        left[p.payment_id] -= amount
        allocations.append(Allocation(p.payment_id, target.kind, target.item_id, amount, chosen))

    for p in counted:
        ticked = (by_key.get((KIND_SALE, s)) for s in set(p.chosen))
        for target in sorted((t for t in ticked if t is not None), key=lambda x: x.order):
            take(p, target, True)
    cursor = 0
    for p in counted:
        while left[p.payment_id] > 0 and cursor < len(lines):
            if lines[cursor].remaining <= 0:
                cursor += 1
                continue
            take(p, lines[cursor], False)
    return lines, allocations, left


def _random_account(
    rng: random.Random,
) -> tuple[list[SaleItem], list[PaymentItem], list[RefundItem]]:
    base = date(2026, 1, 1)
    sales = [
        SaleItem(
            i, base + timedelta(days=rng.randrange(60)), D(rng.randrange(1, 40) * 500),
            rng.random() < 0.7, provisional=rng.random() < 0.1,
        )
        for i in range(1, rng.randrange(1, 12))
    ]  # fmt: skip
    ids = [s.sale_id for s in sales]
    payments = [
        PaymentItem(
            i, base + timedelta(days=rng.randrange(90)), D(rng.randrange(1, 30) * 400),
            tuple(rng.sample(ids, rng.randrange(0, min(3, len(ids)) + 1))),
            rng.random() < 0.9, NOW + timedelta(minutes=rng.randrange(1000)),
        )
        for i in range(1, rng.randrange(1, 10))
    ]  # fmt: skip
    refunds = [
        RefundItem(i, base + timedelta(days=rng.randrange(90)), D(rng.randrange(1, 10) * 100))
        for i in range(1, rng.randrange(0, 3) + 1)
    ]
    return sales, payments, refunds


def test_an_account_without_opening_balance_spreads_exactly_as_before() -> None:
    rng = random.Random(20261219)  # noqa: S311 - a fixed seed, not a secret
    checked = 0
    for _ in range(600):
        sales, payments, refunds = _random_account(rng)
        try:
            lines, allocations, left = _before_g6(sales, payments, refunds)
        except ValueError:
            continue
        try:
            now = compute_account(sales, payments, refunds)
        except ValueError:  # the old code accepted it: so must the new
            pytest.fail("an account the spread of G5 computed is refused")
        assert now.allocations == tuple(allocations)
        assert [(x.kind, x.item_id, x.paid, x.remaining) for x in now.lines] == [
            (x.kind, x.item_id, x.paid, x.remaining) for x in lines
        ]
        assert now.unspent == {k: v for k, v in left.items() if v > 0}
        checked += 1
    assert checked > 300


def test_an_opening_balance_counted_after_every_payment_changes_no_sale() -> None:
    rng = random.Random(1912)  # noqa: S311 - a fixed seed, not a secret
    for _ in range(300):
        sales, payments, refunds = _random_account(rng)
        without = compute_account(sales, payments, refunds)
        last = max((p.recorded_at for p in payments if p.recorded_at), default=NOW)
        opening = OpeningItem(99, date(2025, 12, 1), D("3000"), last + timedelta(seconds=1))
        with_it = compute_account(sales, payments, refunds, openings=[opening])
        others = [a for a in with_it.allocations if a.kind != KIND_OPENING]
        assert others == list(without.allocations) and len(others) == len(with_it.allocations)
        line = with_it.line(KIND_OPENING, 99)
        assert line is not None and line.remaining == D("3000")
        assert with_it.balance == without.balance + D("3000")


def test_an_opening_balance_without_a_moment_is_paid_by_every_payment() -> None:
    sale = SaleItem(1, date(2026, 2, 1), D("10000"), True)
    payment = PaymentItem(1, date(2026, 2, 2), D("6000"), recorded_at=NOW)
    totals = compute_account(
        [sale], [payment], [], openings=[OpeningItem(1, date(2026, 1, 1), D("5000"))]
    )
    assert totals.line(KIND_OPENING, 1).remaining == 0  # type: ignore[union-attr]
    assert totals.line(KIND_SALE, 1).remaining == D("9000")  # type: ignore[union-attr]


# --- « Situation de client »: dated on the day it started to count ------------------------------


def _statement(
    w: Office, client_id: int, start: date | None = None, end: date | None = None
) -> tuple[Any, list[Any]]:
    page = client_reports.client_situation(w.db, w.accountant, client_id, start=start, end=end)
    s = page.situation
    assert s.opening + s.debits - s.credits == s.closing
    lines = client_reports.statement_lines(page)
    return s, [(x.move.day, x.move.kind, x.label, x.move.debit, x.move.balance) for x in lines]


def test_a_past_statement_reads_the_same_after_a_backdated_opening_is_approved(
    office: Office,
) -> None:
    def sell(day: date, pb: str) -> int:
        from app import sales
        from tests.client_support import sale_data

        made = sales.create_sale(
            office.db, office.manager, sale_data("Alpha Client", P1, pb=pb), day=day, now=NOW
        )
        office.db.commit()
        office.sweep()
        return int(made.sale.id)

    first = sell(date(2026, 3, 1), "10000")
    owner = office.client_of(first)
    assert owner is not None
    client = owner.id
    sell(date(2026, 6, 10), "2000")
    pay(office, client, "3000", 0, paid_on="2026-03-01")
    pay(office, client, "4000", 0, paid_on="2026-07-01")
    opening = enter(
        office, client, "5000", 1, who=office.accountant, as_of="2026-03-01", confirmed=True
    )
    spring = (date(2026, 1, 1), date(2026, 6, 30))
    before = _statement(office, client, *spring)
    approved = at(6 * 60)  # later that day (the clock of the run must not be before)
    co.decide_opening(office.db, office.manager, opening.id, decision="approve", now=approved)
    office.db.commit()
    assert _statement(office, client, *spring) == before  # the past period does not change
    whole, lines = _statement(office, client)
    [line] = [x for x in lines if x[1] == "opening"]
    assert line[0] == approved.date() and line[2] == "Solde d'ouverture au 1 mars 2026"
    assert line[3] == D("5000")
    assert whole.closing == account(office, client).balance == D("10000.00")
    # the age of the debt stays its own date
    acc = account(office, client)
    assert acc.totals.oldest_unpaid == date(2026, 3, 1)
    [debt] = co.opening_debts(office.db, office.accountant).rows
    assert debt.as_of == date(2026, 3, 1)
    # cancelled later: on the day of the cancellation, after it counted
    cancelled = approved + timedelta(hours=2)
    co.cancel_opening(
        office.db, office.manager, opening.id, reason="saisi par erreur", now=cancelled
    )
    office.db.commit()
    after, lines = _statement(office, client)
    kinds = [(x[0], x[1]) for x in lines if x[1].startswith("opening")]
    assert kinds == [(approved.date(), "opening"), (cancelled.date(), "opening_cancelled")]
    assert after.closing == D("5000.00") == account(office, client).balance
    assert _statement(office, client, *spring) == before

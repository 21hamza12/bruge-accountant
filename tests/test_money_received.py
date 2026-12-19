"""« Encaissements » (phase H, slice H2), the arithmetic, through the real services on the
database of the run: every place money received is recorded, refunds on their own column, and
both breakdowns add up to the grand total. Every name is invented."""

from __future__ import annotations

import secrets
from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from itertools import count
from typing import Any, Final

import pytest

from app import client_accounts as ca
from app import partner_book, sales
from app.client_ledger import counter_room
from app.db import make_engine, make_session_factory
from app.money_received import Apart, Figures, Received, money_received
from app.partner_ledger import ZERO
from app.sales import TicketInput
from app.tenancy import rebind_tenant
from tests.client_support import NOW, P1, P2, P3, REASON, TODAY, Office, sale_data
from tests.conftest import migrate

D = Decimal
_DOCS = count(3946200001)


@pytest.fixture
def office(db_url: str) -> Any:
    migrate(db_url)
    engine = make_engine(db_url)
    with make_session_factory(engine)() as s:
        yield Office(s, apart=True)
    engine.dispose()


def key() -> str:
    return secrets.token_urlsafe(24)


def ago(days: int) -> date:
    return TODAY - timedelta(days=days)


def tk(days_ago: int, trnc: str = "TKTT") -> TicketInput:
    return TicketInput(
        doc_number=str(next(_DOCS)), airline="199", total_doc="21368", pax_name="SYNTH/PAX",
        pax_type="ADT", rloc="ABC123", trnc=trnc, issue_date=ago(days_ago),
    )  # fmt: skip


def pay(w: Office, client_id: int, amount: str, day: date, method: str = "cash") -> Any:
    written = ca.record_payment(
        w.db, w.accountant, client_id, amount=amount, method=method,
        received_by_user_id=w.accountant.id, request_key=key(), paid_on=day.isoformat(),
        now=NOW,
    )  # fmt: skip
    w.db.commit()
    return written


def adds_up(r: Received) -> None:
    for lines in (r.by_method, r.by_day):
        total = Figures()
        for line in lines:
            total = total.plus(line.figures)
        assert total == r.total
    assert r.total.net == r.total.received - r.total.given_back


def test_every_kind_of_money_received_is_counted_once_by_method_and_by_day(
    office: Office,
) -> None:
    credit_sale = office.swept("Alpha Client", P1, pb="10000", tickets=(tk(3),))
    alpha = office.client_of(credit_sale).id  # type: ignore[union-attr]
    office.swept("Beta Client", P2, pb="7000", payment_method="cash", tickets=(tk(2),))
    office.swept("Beta Client", P2, pb="3000", payment_method="bankily", tickets=(tk(1),))
    office.swept("Beta Client", P2, pb="8000", payment_method="cash", tickets=(tk(1, "CANX"),))
    # a credit sale later said paid at the counter is not money: only its payments are
    held = tk(2)
    said = office.swept("Beta Client", P2, pb="4000", tickets=(held,))
    office.edit(
        said, sale_data("Beta Client", P2, pb="4000", payment_method="cash", tickets=(held,))
    )
    pay(office, alpha, "6000", ago(2))
    pay(office, alpha, "1500", ago(1), method="masrvi")
    partner_book.record_payment(
        office.db, office.accountant, office.partner.id, amount="2500", method="cash",
        received_by_user_id=office.accountant.id, request_key=key(),
        paid_on=ago(1).isoformat(), now=NOW,
    )  # fmt: skip
    office.db.commit()
    got = money_received(office.db, office.agency_id, ago(3), TODAY)
    methods = {line.key: line.figures for line in got.by_method}
    assert methods["cash"] == Figures(client=D("6000"), counter=D("7000"), partner=D("2500"))
    assert methods["masrvi"] == Figures(client=D("1500"))
    assert methods["bankily"] == Figures(counter=D("3000"))
    assert [line.key for line in got.by_method] == ["cash", "bankily", "masrvi"]
    days = {line.key: line.figures for line in got.by_day}
    assert days[ago(2).isoformat()] == Figures(client=D("6000"), counter=D("7000"))
    assert days[ago(1).isoformat()] == Figures(
        client=D("1500"), counter=D("3000"), partner=D("2500")
    )
    assert ago(3).isoformat() not in days  # a sale on « Crédit » receives nothing
    assert got.total.received == D("20000")
    assert (got.to_correct.count, got.to_correct.amount) == (1, D("8000"))
    adds_up(got)
    only_today = money_received(office.db, office.agency_id, TODAY, TODAY)
    assert only_today.by_method == () and only_today.total == Figures()


def test_refunds_are_their_own_column_a_cancelled_payment_and_a_waiting_refund_apart(
    office: Office,
) -> None:
    sale = office.swept("Gamma Client", P1, pb="1000", tickets=(tk(5),))
    gamma = office.client_of(sale).id  # type: ignore[union-attr]
    held = tk(4)
    counter = office.swept("Gamma Client", P1, pb="6000", payment_method="cash", tickets=(held,))
    lowered = sale_data("Gamma Client", P1, pb="4000", payment_method="cash", tickets=(held,))
    office.edit(counter, lowered)  # a day later: 2 000 may go back at the counter
    pay(office, gamma, "5000", ago(3))
    wrong = pay(office, gamma, "900", ago(3), method="sedad")
    ca.request_cancellation(
        office.db, office.manager, wrong.row.id, reason="saisi par erreur", request_key=key(),
        now=NOW,
    )  # fmt: skip
    ca.request_refund(
        office.db, office.manager, gamma, amount="1500", method="cash", reason="rendu au client",
        request_key=key(), refunded_on=ago(2).isoformat(), now=NOW,
    )  # fmt: skip
    ca.request_refund(
        office.db, office.manager, gamma, amount="2000", method="cash", reason="billet annulé",
        request_key=key(), refunded_on=ago(2).isoformat(), sale_id=counter, now=NOW,
    )  # fmt: skip
    ca.request_refund(
        office.db, office.accountant, gamma, amount="500", method="cash", reason="rendu au client",
        request_key=key(), refunded_on=ago(1).isoformat(), now=NOW,
    )  # fmt: skip
    office.db.commit()
    got = money_received(office.db, office.agency_id, ago(5), TODAY)
    methods = {line.key: line.figures for line in got.by_method}
    assert methods["cash"] == Figures(client=D("5000"), counter=D("6000"), given_back=D("3500"))
    assert "sedad" not in methods
    assert (got.cancelled_payments.count, got.cancelled_payments.amount) == (1, D("900"))
    assert (got.pending_refunds.count, got.pending_refunds.amount) == (1, D("500"))
    assert got.total.received == D("11000") and got.total.net == D("7500")
    adds_up(got)


def test_another_agencys_money_never_appears(office: Office) -> None:
    office.swept("Alpha Client", P1, pb="7000", payment_method="cash", tickets=(tk(1),))
    other = Office(office.db, "agence-autre", tail=2)
    other.swept("Omega Client", P1, pb="9000", payment_method="cash", tickets=(tk(1),))
    rebind_tenant(office.db, office.agency_id)
    mine = money_received(office.db, office.agency_id, ago(3), TODAY)
    rebind_tenant(office.db, other.agency_id)
    theirs = money_received(office.db, other.agency_id, ago(3), TODAY)
    assert mine.total.counter == D("7000") and theirs.total.counter == D("9000")


def test_a_counter_price_raised_on_a_later_day_is_money_received_that_day(office: Office) -> None:
    held = tk(2)
    sale = office.swept("Beta Client", P2, pb="5000", payment_method="cash", tickets=(held,))
    raised = sale_data("Beta Client", P2, pb="6500", payment_method="cash", tickets=(held,))
    office.edit(sale, raised)  # saved the day after NOW
    got = money_received(office.db, office.agency_id, ago(2), TODAY + timedelta(days=1))
    days = {line.key: line.figures.counter for line in got.by_day}
    assert days == {
        ago(2).isoformat(): D("5000"),
        (TODAY + timedelta(days=1)).isoformat(): D("1500"),
    }
    adds_up(got)


def counter_by_day(got: Received) -> dict[str, Decimal]:
    return {line.key: line.figures.counter for line in got.by_day if line.figures.counter}


def later(days: int) -> date:
    return TODAY + timedelta(days=days)


def give_back(w: Office, sale_id: int, amount: str, day: date, **kw: Any) -> None:
    client = w.client_of(sale_id)
    assert client is not None
    ca.request_refund(
        w.db, w.manager, client.id, amount=amount, method="cash", reason="rendu au comptoir",
        request_key=key(), refunded_on=day.isoformat(), sale_id=sale_id,
        now=kw.pop("now", datetime.combine(day, NOW.timetz())), **kw,
    )  # fmt: skip
    w.db.commit()


def test_a_counter_price_lowered_then_raised_back_without_a_refund_is_received_once(
    office: Office,
) -> None:
    held = tk(10)
    sale = office.swept("Beta Client", P2, pb="1000", payment_method="cash", tickets=(held,))
    for pb in ("800", "1000"):  # a day apart each: both stood at the end of their day
        office.edit(
            sale, sale_data("Beta Client", P2, pb=pb, payment_method="cash", tickets=(held,))
        )
    got = money_received(office.db, office.agency_id, ago(30), later(5))
    assert counter_by_day(got) == {ago(10).isoformat(): D("1000")}
    assert got.total.counter == D("1000") and got.total.given_back == 0
    adds_up(got)


def test_a_counter_price_raised_back_after_cash_went_back_is_received_again(
    office: Office,
) -> None:
    held = tk(10)
    sale = office.swept("Beta Client", P2, pb="1000", payment_method="cash", tickets=(held,))
    office.edit(
        sale, sale_data("Beta Client", P2, pb="800", payment_method="cash", tickets=(held,))
    )
    give_back(office, sale, "200", later(1))  # what the lowered price allows
    office.edit(
        sale, sale_data("Beta Client", P2, pb="1000", payment_method="cash", tickets=(held,))
    )
    got = money_received(office.db, office.agency_id, ago(30), later(5))
    assert counter_by_day(got) == {ago(10).isoformat(): D("1000"), later(2).isoformat(): D("200")}
    assert got.total.counter == D("1200") and got.total.given_back == D("200")
    assert got.total.net == D("1000")
    adds_up(got)


def test_a_counter_price_raised_above_its_highest_receives_the_part_above(
    office: Office,
) -> None:
    held = tk(10)
    sale = office.swept("Beta Client", P2, pb="1000", payment_method="cash", tickets=(held,))
    for pb in ("800", "1300"):
        office.edit(
            sale, sale_data("Beta Client", P2, pb=pb, payment_method="cash", tickets=(held,))
        )
    got = money_received(office.db, office.agency_id, ago(30), later(5))
    assert counter_by_day(got) == {ago(10).isoformat(): D("1000"), later(2).isoformat(): D("300")}
    adds_up(got)


def test_a_voided_counter_sale_counts_only_the_cash_given_back_on_it(office: Office) -> None:
    kept = office.swept("Gamma Client", P3, pb="1000", payment_method="cash", tickets=(tk(2),))
    part = office.swept("Gamma Client", P3, pb="3000", payment_method="cash", tickets=(tk(2),))
    none = office.swept("Gamma Client", P3, pb="500", payment_method="cash", tickets=(tk(1),))
    for sale_id in (kept, part, none):
        sales.void_sale(office.db, office.manager, sale_id, REASON, now=NOW)
        office.db.commit()
    give_back(office, kept, "1000", TODAY, now=NOW)  # received 1 000, gave back 1 000
    give_back(office, part, "1200", TODAY, now=NOW)
    got = money_received(office.db, office.agency_id, ago(3), TODAY)
    assert got.total.counter == D("2200") and got.total.given_back == D("2200")
    assert got.total.net == 0
    assert (got.voided_unrefunded.count, got.voided_unrefunded.amount) == (2, D("2300"))
    adds_up(got)


def test_approved_partner_adjustments_are_listed_apart_never_in_the_totals(
    office: Office,
) -> None:
    partner_book.record_payment(
        office.db, office.accountant, office.partner.id, amount="2500", method="cash",
        received_by_user_id=office.accountant.id, request_key=key(),
        paid_on=ago(1).isoformat(), now=NOW,
    )  # fmt: skip
    office.db.commit()

    def adjust(amount: str, direction: str, decision: str | None) -> None:
        written = partner_book.add_line(
            office.db, office.accountant, office.partner.id, kind="AJUSTEMENT", amount=amount,
            direction=direction, reason="paiement saisi faux", request_key=key(),
            entry_date=ago(1).isoformat(), now=NOW,
        )  # fmt: skip
        office.db.commit()
        if decision is not None:
            partner_book.decide_line(
                office.db, office.manager, office.partner.id, written.row.id, decision=decision,
                note="pas d'accord", now=NOW,
            )  # fmt: skip
            office.db.commit()

    adjust("2000", "plus", "approve")  # the payment of 2 500 was 500: corrected by +2 000
    adjust("300", "moins", "approve")
    adjust("50", "moins", "reject")
    adjust("70", "plus", None)  # waits for the manager
    got = money_received(office.db, office.agency_id, ago(3), TODAY)
    assert got.total.partner == D("2500")  # the payment stays in the totals
    assert (got.adjust_more.count, got.adjust_more.amount) == (1, D("2000"))
    assert (got.adjust_less.count, got.adjust_less.amount) == (1, D("300"))
    assert money_received(office.db, office.agency_id, TODAY, TODAY).adjust_more.count == 0
    adds_up(got)


# --- counter receipts follow the client ledger (second H2 review) -------------------------------
#
# Per sale, over its whole history: receipts == keeps + min(counted counter refunds, allowed),
# so receipts - refunds == keeps - max(0, refunds - allowed), the last term being the ledger's
# counter debt (``SaleItem.counter_owed``) whenever the ledger counts the sale.

WIDE = (ago(40), later(40))


def wide(w: Office) -> Received:
    return money_received(w.db, w.agency_id, *WIDE)


def ledger_row(w: Office, sale_id: int) -> tuple[ca.ClientAccount, ca.SaleRow]:
    client = w.client_of(sale_id)
    assert client is not None
    acc = ca.get_account(w.db, w.accountant, client.id, now=NOW)
    row = acc.sale(sale_id) or acc.voided_sale(sale_id)
    assert row is not None
    return acc, row


def split_adds_up(w: Office, lo: date, hi: date) -> None:
    """Every cut of [lo, hi] in two adds up to the whole, apart amounts included."""
    whole = money_received(w.db, w.agency_id, lo, hi)
    adds_up(whole)
    day = lo
    while day < hi:
        a = money_received(w.db, w.agency_id, lo, day)
        b = money_received(w.db, w.agency_id, day + timedelta(days=1), hi)
        adds_up(a)
        adds_up(b)
        assert a.total.plus(b.total) == whole.total, day
        apart = a.voided_unrefunded.amount + b.voided_unrefunded.amount
        assert apart == whole.voided_unrefunded.amount, day
        day += timedelta(days=1)


def cash(w: Office, sale: int, pb: str, held: TicketInput, **kw: Any) -> None:
    w.edit(sale, sale_data("Beta Client", P2, pb=pb, payment_method="cash", tickets=(held,)), **kw)


def at(day: date, hours: int = 0) -> datetime:
    return datetime.combine(day, NOW.timetz()) + timedelta(hours=hours)


def test_s1_a_refund_then_a_raise_back_the_same_day_tells_the_ledgers_story(
    office: Office,
) -> None:
    held = tk(10)
    sale = office.swept("Beta Client", P2, pb="1000", payment_method="cash", tickets=(held,))
    cash(office, sale, "800", held)  # later(1)
    give_back(office, sale, "200", later(2), now=at(later(2), -1))
    cash(office, sale, "1000", held)  # later(2), after the refund
    got = wide(office)
    assert counter_by_day(got) == {ago(10).isoformat(): D("1000"), later(2).isoformat(): D("200")}
    assert (got.total.counter, got.total.given_back, got.total.net) == (D(1200), D(200), D(1000))
    acc, _row = ledger_row(office, sale)
    line = acc.line(sale)
    assert line is not None and line.counter_owed == 0 and acc.totals.balance == 0
    split_adds_up(office, ago(12), later(4))


def test_s2_a_refund_beyond_the_limit_after_a_raise_back_is_received_again(
    office: Office,
) -> None:
    held = tk(10)
    sale = office.swept("Beta Client", P2, pb="1000", payment_method="cash", tickets=(held,))
    cash(office, sale, "800", held)
    cash(office, sale, "1000", held)  # later(2)
    give_back(office, sale, "200", later(3), beyond_limit=True)
    got = wide(office)
    assert counter_by_day(got) == {ago(10).isoformat(): D("1000"), later(2).isoformat(): D("200")}
    assert (got.total.counter, got.total.given_back, got.total.net) == (D(1200), D(200), D(1000))
    acc, _row = ledger_row(office, sale)
    line = acc.line(sale)
    assert line is not None and line.counter_owed == 0 and acc.totals.balance == 0
    split_adds_up(office, ago(12), later(4))


def test_m2b_a_voided_sale_given_back_its_price_rises_nets_to_nothing(office: Office) -> None:
    held = tk(10)
    sale = office.swept("Beta Client", P2, pb="1000", payment_method="cash", tickets=(held,))
    cash(office, sale, "800", held)
    cash(office, sale, "1000", held)
    sales.void_sale(office.db, office.manager, sale, REASON, now=NOW + timedelta(days=3))
    office.db.commit()
    give_back(office, sale, "1200", later(3), beyond_limit=True)
    got = wide(office)
    assert (got.total.counter, got.total.given_back, got.total.net) == (D(1200), D(1200), D(0))
    assert got.voided_unrefunded == Apart()
    split_adds_up(office, ago(12), later(4))


def test_a_voided_sale_with_nothing_or_part_given_back(office: Office) -> None:
    held = tk(10)
    sale = office.swept("Beta Client", P2, pb="1000", payment_method="cash", tickets=(held,))
    cash(office, sale, "1400", held)  # later(1): 400 more received
    sales.void_sale(office.db, office.manager, sale, REASON, now=NOW + timedelta(days=2))
    office.db.commit()
    got = wide(office)
    assert got.total == Figures()
    assert got.voided_unrefunded == Apart(1, D("1400"))
    give_back(office, sale, "1100", later(2))
    got = wide(office)
    assert counter_by_day(got) == {ago(10).isoformat(): D("1000"), later(1).isoformat(): D("100")}
    assert (got.total.counter, got.total.given_back, got.total.net) == (D(1100), D(1100), D(0))
    assert got.voided_unrefunded == Apart(1, D("300"))  # the rise of later(1), mostly kept
    later_only = money_received(office.db, office.agency_id, later(1), later(5))
    assert later_only.voided_unrefunded == Apart(1, D("300"))
    split_adds_up(office, ago(12), later(4))


def test_a_price_lowered_with_nothing_given_back_yet_receives_the_lower_price(
    office: Office,
) -> None:
    held = tk(10)
    sale = office.swept("Beta Client", P2, pb="1000", payment_method="cash", tickets=(held,))
    cash(office, sale, "800", held)
    got = wide(office)
    assert counter_by_day(got) == {ago(10).isoformat(): D("800")}
    give_back(office, sale, "200", later(1))  # what the ledger allows, given back
    got = wide(office)
    assert counter_by_day(got) == {ago(10).isoformat(): D("1000")}
    assert (got.total.given_back, got.total.net) == (D(200), D(800))


def test_cash_given_back_beyond_what_the_ledger_allows_is_owed_there(office: Office) -> None:
    """A price corrected the same day after its cash went back: given back here, owed on the
    ledger (« Créances »), and the two agree: net = keeps - counter debt."""
    held = tk(10)
    sale = office.swept("Beta Client", P2, pb="1000", payment_method="cash", tickets=(held,))
    cash(office, sale, "800", held)  # later(1)
    give_back(office, sale, "200", later(1), now=at(later(1), 1))
    cash(office, sale, "1000", held, same_day=True)  # the 800 never stood: nothing allowed
    got = wide(office)
    assert (got.total.counter, got.total.given_back, got.total.net) == (D(1000), D(200), D(800))
    acc, row = ledger_row(office, sale)
    assert row.item().counter_owed == D(200) and acc.totals.balance == D(200)
    assert got.total.net == row.item().keeps - row.item().counter_owed
    split_adds_up(office, ago(12), later(3))


# ``(op, ...)`` scripts run through the services, one agency each: « lower »/« raise » (a day
# later), « fix » (a new price the same day), « give » (within the limit, ``part`` of the room),
# « beyond » (the manager, up to the price rises), « cancel »/« restore » (its one ticket),
# « void » (the last change of the sale).
HISTORIES: Final = (
    (("lower", 200), ("give", 1), ("raise", 200)),
    (("lower", 200), ("raise", 200), ("beyond", 1)),
    (("lower", 200), ("raise", 200), ("void",), ("beyond", 1)),
    (("lower", 300), ("give", 0.5), ("raise", 500), ("lower", 100), ("beyond", 1)),
    (("raise", 400), ("lower", 600), ("give", 1), ("fix", 900)),
    (("lower", 200), ("give", 1), ("fix", 200)),
    (("cancel",), ("give", 1), ("restore",)),
    (("cancel",), ("give", 0.5)),
    (("lower", 400), ("give", 0.5), ("void",), ("give", 0.5)),
    (("raise", 300), ("void",)),
    (("lower", 100), ("lower", 100), ("beyond", 1), ("raise", 500), ("lower", 300), ("give", 1)),
    (("lower", 500), ("raise", 100), ("raise", 100), ("beyond", 0.5), ("void",), ("give", 1)),
)


def _room(w: Office, sale: int, beyond: bool) -> Decimal:
    _acc, row = ledger_row(w, sale)
    return counter_room(row.item(), row.counter_asked, beyond=beyond)


def _play(w: Office, script: tuple[Any, ...]) -> int:
    held = tk(10)
    price = D(1000)
    sale = w.swept("Beta Client", P2, pb="1000", payment_method="cash", tickets=(held,))
    for op, *arg in script:
        day = later(w.edits)
        if op in ("lower", "raise", "fix"):
            price += D(arg[0]) * (-1 if op == "lower" else 1)
            cash(w, sale, str(price), held, same_day=op == "fix")
        elif op in ("cancel", "restore"):
            held = replace(held, trnc="CANX" if op == "cancel" else "TKTT")
            cash(w, sale, str(price), held)
        elif op == "void":
            w.edits += 1
            sales.void_sale(w.db, w.manager, sale, REASON, now=NOW + timedelta(days=w.edits))
            w.db.commit()
        else:
            room = _room(w, sale, op == "beyond")
            amount = (room * D(str(arg[0]))).quantize(D(1))
            assert amount > 0, script
            give_back(w, sale, str(amount), day, now=at(day, 1), beyond_limit=op == "beyond")
    return sale


@pytest.mark.parametrize("n", range(len(HISTORIES)))
def test_per_sale_receipts_minus_refunds_is_what_it_keeps_less_its_counter_debt(
    office: Office, n: int
) -> None:
    script = HISTORIES[n]
    sale = _play(office, script)
    got = wide(office)
    acc, row = ledger_row(office, sale)
    item = row.item()
    given = row.counter_given
    assert got.total.given_back == given
    debt = max(ZERO, given - item.allowed)
    assert got.total.counter == item.keeps + min(given, item.allowed), script
    assert got.total.counter - given == item.keeps - debt, script
    if item.counted:  # the ledger counts it: the same debt, its only balance
        assert item.counter_owed == debt and acc.totals.balance == debt, script
    # what a sale that keeps nothing received day by day beyond that is listed apart
    beyond = item.rises - got.total.counter if item.keeps == 0 else ZERO
    assert got.voided_unrefunded.amount == beyond, script
    split_adds_up(office, ago(11), later(office.edits + 1))

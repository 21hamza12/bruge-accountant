"""« Encaissements » (phase H, slice H2), the arithmetic, through the real services on the
database of the run: every place money received is recorded, refunds on their own column, and
both breakdowns add up to the grand total. Every name is invented."""

from __future__ import annotations

import secrets
from datetime import date, timedelta
from decimal import Decimal
from itertools import count
from typing import Any

import pytest

from app import client_accounts as ca
from app import partner_book
from app.db import make_engine, make_session_factory
from app.money_received import Figures, Received, money_received
from app.sales import TicketInput
from app.tenancy import rebind_tenant
from tests.client_support import NOW, P1, P2, TODAY, Office, sale_data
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

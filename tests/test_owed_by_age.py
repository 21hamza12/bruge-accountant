"""« Ce qu'on nous doit, par ancienneté » (phase H, slice H2), the arithmetic, through the real
services on the database of the run. Every client's bands add up to the balance its account page
shows; partners are first in, first out. Every name is invented."""

from __future__ import annotations

import secrets
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from itertools import count
from typing import Any

import pytest
from sqlalchemy import event
from sqlalchemy.orm import Session

from app import client_accounts as ca
from app import client_invoices as ci
from app import client_openings as co
from app import clients, partner_book, partners
from app import owed_by_age as oba
from app.db import make_engine, make_session_factory
from app.owed_by_age import AgedRow, Table, band_of, owed_report, partner_position
from app.sales import TicketInput
from app.tenancy import rebind_tenant
from tests.client_support import NOW, P1, P2, P3, TODAY, Office, sale_data
from tests.conftest import migrate
from tests.test_partner_book import NOW as PNOW
from tests.test_partner_book import OCT_3, OCT_16, OCT_20, World, badi_period, partner_sale, ticket

D = Decimal
_DOCS = count(3946100001)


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


def sell(w: Office, name: str, phone: str, pb: str, days_ago: int, **kw: Any) -> int:
    return w.swept(name, phone, pb=pb, tickets=(tk(days_ago),), **kw)


def pay(w: Office, client_id: int, amount: str, day: date = TODAY, **kw: Any) -> Any:
    written = ca.record_payment(
        w.db, w.accountant, client_id, amount=amount, method=kw.pop("method", "cash"),
        received_by_user_id=w.accountant.id, request_key=key(), paid_on=day.isoformat(),
        now=NOW, **kw,
    )  # fmt: skip
    w.db.commit()
    return written


def row_of(table: Table, ref: int | None) -> AgedRow:
    return next(r for r in table.rows if r.ref == ref)


def check_every_client(w: Office, table: Table) -> None:
    """Each client row adds up to the balance of its account page, the totals to the rows."""
    for r in table.rows:
        if r.kind == "client":
            assert r.ref is not None
            assert r.total == ca.get_account(w.db, w.accountant, r.ref).balance
        assert r.total == sum(r.bands, D(0)) and r.total > 0
    assert table.total == sum((r.total for r in table.rows), D(0))
    for i in range(4):
        assert table.totals[i] == sum((r.bands[i] for r in table.rows), D(0))


def test_the_bands_are_0_15_16_30_31_60_and_over_60() -> None:
    assert [band_of(n) for n in (0, 15, 16, 30, 31, 60, 61, 4000)] == [0, 0, 1, 1, 2, 2, 3, 3]
    with pytest.raises(ValueError):
        band_of(-1)


def test_a_part_payment_pays_the_oldest_first_and_the_rest_is_aged(office: Office) -> None:
    a = sell(office, "Alpha Client", P1, "10000", 70)
    sell(office, "Alpha Client", P1, "5000", 40)
    sell(office, "Alpha Client", P1, "3000", 20)
    sell(office, "Alpha Client", P1, "2000", 5)
    sell(office, "Alpha Client", P1, "9000", 3, payment_method="cash")  # paid at the counter
    alpha = office.client_of(a).id  # type: ignore[union-attr]
    pay(office, alpha, "12000")
    report = owed_report(office.db, office.agency_id, TODAY, TODAY)
    row = row_of(report.clients, alpha)
    assert row.bands == (D("2000"), D("3000"), D("3000"), D("0"))
    assert row.total == D("8000") and row.label == "Alpha Client" and row.code.startswith("CU")
    assert row.oldest == ago(40)
    check_every_client(office, report.clients)
    assert report.clients.apart == ()


def test_an_opening_balance_is_owed_from_its_own_day_once_it_counts(office: Office) -> None:
    """G6 with H2: the opening balance is a debt as old as its date, in the client's bands from
    the day it started to count, and the row still adds up to the account's balance."""
    a = sell(office, "Alpha Client", P1, "5000", 20)
    alpha = office.client_of(a).id  # type: ignore[union-attr]
    co.enter_opening(
        office.db, office.manager, alpha, amount="45 000", as_of="2026-01-01",
        request_key=key(), now=NOW,
    )  # fmt: skip
    office.db.commit()
    now = owed_report(office.db, office.agency_id, TODAY, TODAY)
    assert row_of(now.clients, alpha).bands == (D("0"), D("5000"), D("0"), D("45000"))
    check_every_client(office, now.clients)
    # the day before it was entered it did not count yet: the statement of that day has no line
    before = owed_report(office.db, office.agency_id, ago(1), TODAY)
    assert row_of(before.clients, alpha).total == D("5000")
    # a payment recorded after it pays it first, the oldest debt
    ca.record_payment(
        office.db, office.accountant, alpha, amount="40000", method="cash",
        received_by_user_id=office.accountant.id, request_key=key(),
        paid_on=TODAY.isoformat(), now=NOW + timedelta(minutes=1),
    )  # fmt: skip
    office.db.commit()
    paid = owed_report(office.db, office.agency_id, TODAY, TODAY)
    assert row_of(paid.clients, alpha).bands == (D("0"), D("5000"), D("0"), D("5000"))
    check_every_client(office, paid.clients)


def test_a_day_in_the_past_ages_from_it_and_ignores_what_came_after(office: Office) -> None:
    a = sell(office, "Alpha Client", P1, "10000", 70)
    sell(office, "Alpha Client", P1, "4000", 5)
    alpha = office.client_of(a).id  # type: ignore[union-attr]
    pay(office, alpha, "6000", ago(10))
    pay(office, alpha, "1000", ago(2))
    back = owed_report(office.db, office.agency_id, ago(20), TODAY)
    # the payments came later and the sale of 5 days ago did not exist yet; 50 days old then
    assert row_of(back.clients, alpha).bands == (D("0"), D("0"), D("10000"), D("0"))
    now = owed_report(office.db, office.agency_id, TODAY, TODAY)
    assert row_of(now.clients, alpha).bands == (D("4000"), D("0"), D("0"), D("3000"))
    check_every_client(office, now.clients)
    with pytest.raises(ValueError):
        owed_report(office.db, office.agency_id, TODAY + timedelta(days=1), TODAY)


def test_a_client_in_credit_is_listed_apart_never_in_the_bands(office: Office) -> None:
    a = sell(office, "Beta Client", P2, "1000", 30)
    beta = office.client_of(a).id  # type: ignore[union-attr]
    pay(office, beta, "3000")
    report = owed_report(office.db, office.agency_id, TODAY, TODAY)
    assert all(r.ref != beta for r in report.clients.rows)
    [apart] = report.clients.apart
    assert (apart.ref, apart.amount, apart.label) == (beta, D("2000"), "Beta Client")
    assert report.clients.apart_total == D("2000") and report.clients.total == 0


def test_money_given_back_then_its_payment_cancelled_is_owed_from_its_own_day(
    office: Office,
) -> None:
    a = sell(office, "Gamma Client", P3, "1000", 45)
    gamma = office.client_of(a).id  # type: ignore[union-attr]
    paid = pay(office, gamma, "3000", ago(40))
    ca.request_refund(
        office.db, office.manager, gamma, amount="2000", method="cash", reason="rendu au client",
        request_key=key(), refunded_on=ago(35).isoformat(), now=NOW,
    )  # fmt: skip
    office.db.commit()
    assert owed_report(office.db, office.agency_id, TODAY, TODAY).clients.rows == ()
    ca.request_cancellation(
        office.db, office.manager, paid.row.id, reason="saisi par erreur", request_key=key(),
        now=NOW,
    )  # fmt: skip
    office.db.commit()
    report = owed_report(office.db, office.agency_id, TODAY, TODAY)
    row = row_of(report.clients, gamma)
    assert row.total == D("3000") and row.bands == (D("0"), D("0"), D("3000"), D("0"))
    check_every_client(office, report.clients)


def test_a_credit_note_moves_nothing_and_a_merged_client_counts_on_the_one_kept(
    office: Office,
) -> None:
    a = sell(office, "Alpha Client", P1, "10000", 20)
    b = sell(office, "Delta Client", P2, "4000", 65)
    alpha = office.client_of(a).id  # type: ignore[union-attr]
    delta = office.client_of(b).id  # type: ignore[union-attr]
    before = owed_report(office.db, office.agency_id, TODAY, TODAY)
    issued = ci.create_invoice(
        office.db, office.accountant, alpha, sale_ids=(a,), request_key=key(), now=NOW
    )
    office.db.commit()
    ci.request_credit_note(
        office.db, office.manager, issued.row.id, reason="prix saisi faux", request_key=key(),
        now=NOW,
    )  # fmt: skip
    office.db.commit()
    after = owed_report(office.db, office.agency_id, TODAY, TODAY)
    assert row_of(after.clients, alpha).bands == row_of(before.clients, alpha).bands
    clients.merge_clients(office.db, office.manager, keep_id=alpha, merge_id=delta, now=NOW)
    office.db.commit()
    merged = owed_report(office.db, office.agency_id, TODAY, TODAY)
    assert [r.ref for r in merged.clients.rows] == [alpha]
    assert row_of(merged.clients, alpha).bands == (D("0"), D("10000"), D("0"), D("4000"))
    check_every_client(office, merged.clients)


def test_a_sale_with_a_cancelled_ticket_counts_nothing_and_a_nameless_debt_is_one_row(
    office: Office,
) -> None:
    sell(office, "Alpha Client", P1, "5000", 10)
    office.swept("Alpha Client", P1, pb="7000", tickets=(tk(12, trnc="CANX"),))  # decision 31
    office.save(sale_data(None, pb="2500", tickets=(tk(33),)))  # no client: « Dettes sans nom »
    report = owed_report(office.db, office.agency_id, TODAY, TODAY)
    unnamed = row_of(report.clients, None)
    assert unnamed.kind == "unnamed" and unnamed.bands == (D("0"), D("0"), D("2500"), D("0"))
    assert report.clients.total == D("7500")
    check_every_client(office, report.clients)


def test_another_agencys_clients_never_appear(office: Office) -> None:
    sell(office, "Alpha Client", P1, "5000", 10)
    other = Office(office.db, "agence-autre", tail=2)
    other.swept("Omega Client", P1, pb="9000", tickets=(tk(10),))
    rebind_tenant(office.db, office.agency_id)
    mine = owed_report(office.db, office.agency_id, TODAY, TODAY)
    rebind_tenant(office.db, other.agency_id)
    theirs = owed_report(office.db, other.agency_id, TODAY, TODAY)
    assert [r.label for r in mine.clients.rows] == ["Alpha Client"]
    assert [r.label for r in theirs.clients.rows] == ["Omega Client"]


# --- partners ---------------------------------------------------------------------------------


@pytest.fixture
def w(session: Session) -> World:
    return World(session)


def test_a_partner_owes_its_newest_debts_first_in_first_out(w: World) -> None:
    badi_period(w)  # 1 163 owed at the end of 1-15 October, every line dated 1 or 3 October
    w.close(actor=w.accountant)
    w.sell(partner_sale(w.partner, ticket("3940000010", "5000")), OCT_20)  # 5 300 with the fee
    today = PNOW.date()
    report = owed_report(w.db, w.agency_id, today, today)
    row = row_of(report.partners, w.partner.id)
    acc = partner_book.get_account(w.db, w.manager, w.partner.id, today)
    assert row.total == acc.balance == D("6463.00")
    assert row.bands == (D("5300.00"), D("1163.00"), D("0"), D("0"))  # 7 and 24 days
    assert row.oldest == OCT_3 and row.label == "Partenaire Test"
    back = owed_report(w.db, w.agency_id, OCT_20 - timedelta(days=1), today)
    assert row_of(back.partners, w.partner.id).bands == (D("0"), D("1163.00"), D("0"), D("0"))


def test_what_the_agency_owes_a_partner_is_apart_and_not_netted(w: World) -> None:
    w.sell(partner_sale(w.partner, ticket("3940000011", "1000")), OCT_3)  # 1 300
    partner_book.record_payment(
        w.db, w.accountant, w.second.id, amount="5000", method="cash",
        received_by_user_id=w.accountant.id, request_key=key(), paid_on=OCT_3.isoformat(),
        now=PNOW,
    )  # fmt: skip
    w.db.commit()
    today = PNOW.date()
    report = owed_report(w.db, w.agency_id, today, today)
    assert [r.ref for r in report.partners.rows] == [w.partner.id]
    assert report.partners.total == D("1300.00")
    [apart] = report.partners.apart
    assert (apart.ref, apart.amount) == (w.second.id, D("5000.00"))
    rebind_tenant(w.db, w.other_agency_id)
    other = owed_report(w.db, w.other_agency_id, today, today)
    assert other.partners.rows == () and other.partners.apart == ()


def test_cash_given_back_beyond_what_a_sale_allows_is_aged_from_the_day_it_went_back(
    office: Office,
) -> None:
    held = tk(90)
    sale = office.swept("Epsilon Client", P1, pb="1000", payment_method="cash", tickets=(held,))
    eps = office.client_of(sale).id  # type: ignore[union-attr]
    lowered = sale_data("Epsilon Client", P1, pb="500", payment_method="cash", tickets=(held,))
    office.edit(sale, lowered)
    ca.request_refund(
        office.db, office.manager, eps, amount="500", method="cash", reason="rendu au comptoir",
        request_key=key(), refunded_on=TODAY.isoformat(), sale_id=sale, now=NOW,
    )  # fmt: skip
    office.db.commit()
    raised = sale_data("Epsilon Client", P1, pb="1000", payment_method="cash", tickets=(held,))
    office.edit(sale, raised, same_day=True)  # the price back: the 500 given back is now owed
    report = owed_report(office.db, office.agency_id, TODAY, TODAY)
    row = row_of(report.clients, eps)
    assert row.bands == (D("500"), D("0"), D("0"), D("0")) and row.oldest == TODAY
    check_every_client(office, report.clients)
    # the day before, nothing had gone back: nothing owed
    assert owed_report(office.db, office.agency_id, ago(1), TODAY).clients.rows == ()


def full_bands(acc: partner_book.Account, au: date) -> tuple[Decimal, ...]:
    """The bands from every snapshot (the computation before M4)."""
    balance, debts = partner_position(acc, au)
    return oba._spread(au, debts)[0] if balance > 0 else (D(0),) * 4


def test_old_closed_periods_are_read_from_their_totals_never_their_snapshots(
    w: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    badi_period(w)  # opening, ADM, RFND, AJUSTEMENT approved and rejected, payment of 80 000
    w.close(actor=w.accountant)  # 1-15 October
    w.sell(partner_sale(w.partner, ticket("3940000012", "5000")), OCT_20)  # 5 300, still open
    read: list[int] = []
    real = oba._recent_snapshots

    def counted(*args: Any) -> dict[int, Any]:
        found = real(*args)
        read.append(len(found))
        return found

    monkeypatch.setattr(oba, "_recent_snapshots", counted)
    sql: list[str] = []
    bind = w.db.get_bind()

    def seen(_conn: Any, _cursor: Any, statement: str, *_rest: Any) -> None:
        sql.append(statement)

    event.listen(bind, "before_cursor_execute", seen)
    try:
        for today, bands in (
            (date(2026, 12, 15), (D("0"), D("0"), D("5300.00"), D("1163.00"))),  # 56 and 73 days
            (date(2026, 11, 20), (D("0"), D("0"), D("6463.00"), D("0"))),  # 31 and 48 days
            (PNOW.date(), (D("5300.00"), D("1163.00"), D("0"), D("0"))),
        ):
            read.clear()
            sql.clear()
            report = owed_report(w.db, w.agency_id, today, today)
            snapshot_reads = sum("snapshot" in s and "partner_periods" in s for s in sql)
            row = row_of(report.partners, w.partner.id)
            acc = partner_book.get_account(w.db, w.manager, w.partner.id, today, snapshots=True)
            assert row.bands == bands == full_bands(acc, today), today
            assert row.total == acc.balance == D("6463.00")
            # 1-15 October ends more than 61 days before 15 December: its snapshot is not read
            assert read == ([0] if today == date(2026, 12, 15) else [1]), today
            assert snapshot_reads == 1, sql
    finally:
        event.remove(bind, "before_cursor_execute", seen)
    # a day in the past, the old period still counts through its closing balance
    back = owed_report(w.db, w.agency_id, date(2026, 12, 15), date(2026, 12, 27))
    assert row_of(back.partners, w.partner.id).bands == (D("0"), D("0"), D("5300.00"), D("1163.00"))


def test_two_closed_periods_one_old_one_recent_keep_the_first_in_first_out(w: World) -> None:
    badi_period(w)
    w.close(actor=w.accountant)
    w.sell(partner_sale(w.partner, ticket("3940000013", "5000")), OCT_20)
    w.set_days("closed", OCT_16, date(2026, 10, 31))
    w.close(start=OCT_16, actor=w.accountant, now=datetime(2026, 11, 2, 9, 0, tzinfo=UTC))
    for today in (date(2026, 12, 20), date(2026, 12, 10), date(2027, 2, 1)):
        acc = partner_book.get_account(w.db, w.manager, w.partner.id, today, snapshots=True)
        for au in (today, OCT_20, date(2026, 10, 19), OCT_3):
            report = owed_report(w.db, w.agency_id, au, today)
            got = next((r.bands for r in report.partners.rows if r.ref == w.partner.id), None)
            assert (got or (D(0),) * 4) == full_bands(acc, au), (today, au)


def test_an_inactive_partner_still_owes_and_is_marked(w: World) -> None:
    w.sell(partner_sale(w.partner, ticket("3940000014", "1000")), OCT_3)  # 1 300
    partners.deactivate_partner(w.db, w.manager, w.partner, now=PNOW)
    w.db.commit()
    today = PNOW.date()
    row = row_of(owed_report(w.db, w.agency_id, today, today).partners, w.partner.id)
    assert row.total == D("1300.00") and row.inactive


def test_the_partner_bands_are_checked_against_the_account_today(
    w: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    badi_period(w)
    w.close(actor=w.accountant)
    today = PNOW.date()
    owed_report(w.db, w.agency_id, today, today)  # holds on the scenario
    real = oba.partner_position

    def off_by_one(*args: Any, **kw: Any) -> Any:
        balance, debts = real(*args, **kw)
        if not debts:
            return balance, debts
        return balance + 1, [(debts[0][0], debts[0][1] + 1), *debts[1:]]

    monkeypatch.setattr(oba, "partner_position", off_by_one)
    with pytest.raises(ValueError, match="balance"):
        owed_report(w.db, w.agency_id, today, today)
    owed_report(w.db, w.agency_id, OCT_20, today)  # a past day is not the account's balance

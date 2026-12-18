"""« Bilan des ventes » (phase H, slice H1): the figures of a period and their breakdowns, as the
application's own database role (on Postgres: both roles, under row-level security).

The property-style test keeps its own plain model of every sale it makes, edits, moves or cancels,
and compares the report with it. Synthetic data only.
"""

from __future__ import annotations

import random
from collections import defaultdict
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import event, insert, select
from sqlalchemy.orm import Session

from app import approvals, flags, partners, sales, sales_report
from app.db import make_engine, make_session_factory
from app.ingest import ingest_report
from app.models import (
    ROLE_ACCOUNTANT,
    AmadeusLine,
    ComparisonFlag,
    ReportDay,
    Sale,
    SaleTicket,
    SaleVersion,
    Upload,
    User,
)
from app.sales import SaleInput, TicketInput
from app.sales_report import CUSTOM, Figures, Line, Period, Report, make_period
from app.tenancy import bind_tenant, rebind_tenant
from tests.builders import amadeus_line, build_amadeus_xlsx
from tests.page_support import Env
from tests.test_query_plans import Hot, Scope, World, explain, facts, record_sql
from tests.web_support import T0, WebDb, add_user, owner_session

TODAY = T0.date()  # 18 October 2026, a Sunday
D = Decimal
SEP_1, SEP_30 = date(2026, 9, 1), date(2026, 9, 30)
OCT_1, OCT_18, OCT_31 = date(2026, 10, 1), date(2026, 10, 18), date(2026, 10, 31)
SIGN, SIGN2, SIGN3 = "0004SV", "0006AC", "0007AA"


@pytest.fixture
def env(web_db: WebDb) -> Env:
    e = Env(web_db)
    e.link(e.seeded.staff_a, SIGN)
    return e


class Books:
    """The manager's session of one agency, with shortcuts to write sales and read the report."""

    def __init__(self, env: Env, db: Session, manager_id: int, agency_id: int) -> None:
        self.env, self.db, self.agency_id = env, db, agency_id
        self.manager = db.scalars(select(User).where(User.id == manager_id)).one()
        self._next_doc = 3_940_000_000 + agency_id * 1_000_000

    def doc(self) -> str:
        self._next_doc += 1
        return str(self._next_doc)

    def ticket(self, cost: str = "1000", **kw: Any) -> TicketInput:
        fields: dict[str, Any] = {
            "doc_number": kw.pop("doc", None) or self.doc(),
            "airline": "199",
            "total_doc": cost,
            "pax_name": "SYNTH01/PAX",
            "pax_type": "ADT",
            "rloc": "ABC123",
            "trnc": "TKTT",
        }
        return TicketInput(**{**fields, **kw})

    def partner(self, name: str, fee: str) -> int:
        row = partners.create_partner(self.db, self.manager, name, now=T0)
        partners.set_fee(self.db, row, D(fee), date(2025, 1, 1), self.manager, now=T0)
        self.db.commit()
        return row.id

    def sell(
        self,
        day: date,
        *tickets: TicketInput,
        pb: str | None = "1500",
        partner_id: int | None = None,
        sign: str = SIGN,
    ) -> int:
        data = self.data(tickets, pb, partner_id, sign)
        sale = sales.create_sale(self.db, self.manager, data, day=day, now=T0).sale
        self.db.commit()
        return sale.id

    @staticmethod
    def data(
        tickets: Sequence[TicketInput], pb: str | None, partner_id: int | None, sign: str
    ) -> SaleInput:
        return SaleInput(
            tickets=tickets,
            ag_kind="direct" if partner_id is None else "partner",
            partner_id=partner_id,
            pb=pb if partner_id is None else None,
            clt="Client Synth",
            payment_method="cash",
            staff_sign=sign,
        )

    def upload(self, day: date, *lines: dict[str, Any]) -> int:
        data = build_amadeus_xlsx(
            lines,
            range_raw=day.strftime("%d%b").upper(),
            current=(day + timedelta(days=1)).strftime("%d-%b-%Y").upper(),
        )
        upload_id = ingest_report(self.db, self.agency_id, data, "r.xlsx").upload_id
        self.db.commit()
        return upload_id

    def close_days(self, *keep_open: date) -> None:
        for row in self.db.scalars(select(ReportDay).where(ReportDay.agency_id == self.agency_id)):
            if row.day not in keep_open:
                row.status, row.closed_at = "closed", T0
                row.closed_by_user_id = self.manager.id
        self.db.commit()

    def report(self, start: date = OCT_1, end: date = OCT_18) -> Report:
        return sales_report.build_report(
            self.db, self.manager, Period(CUSTOM, start, end), today=TODAY
        )


@pytest.fixture
def open_books(env: Env) -> Iterator[Callable[..., Books]]:
    engine = make_engine(env.db.app_url)
    sessions: list[Session] = []

    def make(*, b: bool = False) -> Books:
        s = make_session_factory(engine)()
        sessions.append(s)
        seeded = env.seeded
        agency = seeded.agency_b if b else seeded.agency_a
        bind_tenant(s, agency)
        return Books(env, s, seeded.manager_b if b else seeded.manager_a, agency)

    try:
        yield make
    finally:
        for s in sessions:
            s.close()
        engine.dispose()


@pytest.fixture
def books(open_books: Callable[..., Books]) -> Books:
    return open_books()


def total(lines: Sequence[Line]) -> Figures:
    return sum((line.figures for line in lines), Figures())


def assert_adds_up(report: Report) -> None:
    for lines in (
        report.by_day,
        report.by_agent,
        report.by_airline,
        report.kinds,
        (report.direct, report.unknown, *report.by_partner),
    ):
        assert total(lines) == report.totals
    assert total(report.by_partner) == report.partners.figures


# --- the period -----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("kind", "start", "end", "before_start", "before_end"),
    [
        ("today", OCT_18, OCT_18, date(2026, 10, 17), date(2026, 10, 17)),
        ("week", date(2026, 10, 12), OCT_18, date(2026, 10, 5), date(2026, 10, 11)),
        ("month", OCT_1, OCT_31, SEP_1, SEP_30),
        ("last_month", SEP_1, SEP_30, date(2026, 8, 1), date(2026, 8, 31)),
    ],
)
def test_the_named_periods_and_the_one_before(
    kind: str, start: date, end: date, before_start: date, before_end: date
) -> None:
    period = make_period(kind, TODAY)
    assert (period.start, period.end) == (start, end)
    previous = period.previous()
    assert (previous.start, previous.end) == (before_start, before_end)


def test_january_is_compared_with_december() -> None:
    previous = make_period("month", date(2026, 1, 5)).previous()
    assert (previous.start, previous.end) == (date(2025, 12, 1), date(2025, 12, 31))
    assert make_period("last_month", date(2026, 1, 5)).start == date(2025, 12, 1)


def test_chosen_dates_compare_with_as_many_days_before() -> None:
    previous = make_period("custom", TODAY, date(2026, 10, 6), date(2026, 10, 15)).previous()
    assert (previous.start, previous.end) == (date(2026, 9, 26), date(2026, 10, 5))
    # a whole month chosen by its dates is a month
    month = make_period("custom", TODAY, SEP_1, SEP_30).previous()
    assert (month.start, month.end) == (date(2026, 8, 1), date(2026, 8, 31))


@pytest.mark.parametrize(
    ("kind", "start", "end", "message"),
    [
        ("year", None, None, sales_report.BAD_PERIOD),
        ("custom", None, OCT_1, sales_report.DATES_REQUIRED),
        ("custom", OCT_18, OCT_1, sales_report.END_BEFORE_START),
        ("custom", OCT_1, date(2026, 10, 19), "Cette date est dans le futur."),
        ("custom", date(2015, 1, 1), date(2015, 1, 2), "Cette date est trop ancienne."),
        ("custom", date(2025, 10, 17), OCT_18, sales_report.TOO_LONG),
    ],
)
def test_a_period_that_makes_no_sense_is_refused(
    kind: str, start: date | None, end: date | None, message: str
) -> None:
    with pytest.raises(sales_report.ReportError) as caught:
        make_period(kind, TODAY, start, end)
    assert str(caught.value) == message


def test_the_longest_period_is_366_days() -> None:
    period = make_period("custom", TODAY, date(2025, 10, 18), OCT_18)
    assert (period.end - period.start).days + 1 == 366


# --- the figures ----------------------------------------------------------------------------------


def test_the_margin_is_profit_over_revenue_and_a_dash_without_revenue() -> None:
    assert Figures(1, 1, D("3000"), D("2000")).margin == D("0.333")
    assert Figures(1, 1, D("3000"), D("2000")).margin_text == "33,3\u202f%"
    assert Figures(1, 1, D("1000"), D("1100")).margin_text == "-10,0\u202f%"
    assert Figures().margin is None and Figures().margin_text == "—"
    assert Figures(1, 1, D("0"), D("10")).margin_text == "—"


def test_totals_and_the_period_before(books: Books) -> None:
    books.sell(date(2026, 10, 3), books.ticket("1000.10"), pb="1500.35")
    books.sell(date(2026, 10, 4), books.ticket("2000"), books.ticket("500"), pb="2400")
    books.sell(date(2026, 9, 20), books.ticket("700"), pb="1000")  # 13 to 30 September
    books.sell(date(2026, 9, 12), books.ticket("9999"), pb="99999")  # before both
    r = books.report()
    assert r.totals == Figures(2, 3, D("3900.35"), D("3500.10"))
    assert r.totals.profit == D("400.25") and r.totals.margin == D("0.103")
    assert r.previous_totals == Figures(1, 1, D("1000"), D("700"))
    assert_adds_up(r)
    by_label = {row.label: row for row in sales_report.compare_rows(r)}
    assert "Commission des compagnies" not in by_label and "P.B − coût" not in by_label
    assert (by_label["Billets"].now, by_label["Billets"].change) == ("3", "+2")
    assert by_label["Billets"].percent == "+200,0\u202f%"
    assert by_label["Profit"].change == "+100,25"
    assert by_label["Marge"].before == "30,0\u202f%"


def test_a_sale_of_several_airlines_is_not_split(books: Books) -> None:
    books.sell(OCT_1, books.ticket("100"), books.ticket("200", airline="147"), pb="9000")
    books.sell(OCT_1, books.ticket("300", airline="147"), books.ticket("1", airline="147"))
    books.sell(OCT_1, books.ticket("400"), pb="450")
    r = books.report()
    assert [(x.label, x.figures.revenue) for x in r.by_airline] == [
        ("Royal Air Maroc", D("1500")),
        ("Tunisair", D("450")),
        ("Plusieurs compagnies", D("9000")),  # last, whatever its amount
    ]
    assert_adds_up(r)


def test_agents_are_named_and_partners_have_a_line_each(books: Books) -> None:
    one, two = books.partner("Partenaire Un", "300"), books.partner("Partenaire Deux", "50")
    books.sell(OCT_1, books.ticket("1000"), books.ticket("1000"), partner_id=one)
    books.sell(OCT_1, books.ticket("5000"), partner_id=two, sign=SIGN2)
    books.sell(OCT_1, books.ticket("100"), pb="150")
    r = books.report()
    assert {(x.key, x.label) for x in r.by_agent} == {(SIGN, "Staff A"), (SIGN2, "Non attribué")}
    assert [(x.label, x.figures.revenue, x.figures.profit) for x in r.by_partner] == [
        ("Partenaire Deux", D("5050"), D("50")),
        ("Partenaire Un", D("2600"), D("600")),
    ]
    assert r.direct.figures.revenue == D("150")
    assert_adds_up(r)


def test_a_renamed_partner_keeps_one_line(books: Books) -> None:
    pid = books.partner("Ancien Nom", "300")
    books.sell(OCT_1, books.ticket(), partner_id=pid)
    partner = partners.get_partner(books.db, books.agency_id, pid)
    assert partner is not None
    partner.name, partner.name_key = "Nouveau Nom", "nouveau nom"
    books.db.commit()
    books.sell(OCT_1, books.ticket(), partner_id=pid)
    assert [(x.label, x.figures.sales) for x in books.report().by_partner] == [("Nouveau Nom", 2)]


def test_a_cancelled_ticket_counts_for_nothing(books: Books) -> None:
    pid = books.partner("Partenaire Un", "300")
    canx = {"trnc": "CANX"}
    books.sell(OCT_1, books.ticket("1000"), books.ticket("700", **canx), partner_id=pid)
    to_fix = books.sell(OCT_1, books.ticket("1000"), books.ticket("700", **canx), pb="2000")
    to_void = books.sell(OCT_1, books.ticket("800", **canx), pb="900")  # nothing left
    books.sell(OCT_1, books.ticket("600", **canx), partner_id=pid)  # exactly nothing: not listed
    before = books.sell(date(2026, 9, 20), books.ticket("1"), books.ticket("2", **canx), pb="5")
    r = books.report()
    assert r.partners.figures == Figures(1, 1, D("1300"), D("1000"))  # its own price is gone too
    # one price for all the tickets: out of every figure until it is corrected (decision 31)
    assert r.direct.figures == Figures()
    assert [(x.sale_id, x.day, x.pb, x.action, x.previous) for x in r.to_correct] == [
        (to_fix, OCT_1, D("2000"), "price", False),
        (to_void, OCT_1, D("900"), "void", False),
        (before, date(2026, 9, 20), D("5"), "price", True),  # the period before, listed too
    ]
    assert r.previous_to_correct == 1 and r.previous_totals == Figures()
    assert_adds_up(r)


def test_a_corrected_sale_counts_again(books: Books) -> None:
    keep, gone = books.ticket("1000"), books.ticket("700", trnc="CANX")
    sale_id = books.sell(OCT_1, keep, gone, pb="2000")
    assert books.report().totals == Figures()
    data = Books.data([keep], "1300", None, SIGN)
    sales.edit_sale(books.db, books.manager, sale_id, data, "billet annulé retiré", now=T0)
    books.db.commit()
    r = books.report()
    assert r.to_correct == () and r.totals == Figures(1, 1, D("1300"), D("1000"))


def test_nobody_but_the_manager_builds_it(env: Env, books: Books) -> None:
    accountant = add_user(
        env.db.owner_url, books.agency_id, "+22212345691", role=ROLE_ACCOUNTANT
    )  # fmt: skip
    for user_id in (accountant, env.seeded.staff_a):
        user = books.db.scalars(select(User).where(User.id == user_id)).one()
        with pytest.raises(sales_report.ReportForbidden):
            sales_report.build_report(books.db, user, make_period("month", TODAY), today=TODAY)


def test_an_agency_never_sees_another_ones_sales(open_books: Callable[..., Books]) -> None:
    ours, theirs = open_books(), open_books(b=True)
    doc = ours.doc()
    ours.sell(OCT_1, ours.ticket("1000", doc=doc), pb="1500")
    pid = theirs.partner("Partenaire Voisin", "10")
    theirs.sell(OCT_1, theirs.ticket("77", doc=doc), partner_id=pid)
    theirs.upload(OCT_1, amadeus_line(doc=doc, total=77, COMM="5"))
    r = ours.report()
    assert r.totals == Figures(1, 1, D("1500"), D("1000"))  # nor their commission
    assert r.by_partner == ()
    assert theirs.report().totals == Figures(1, 1, D("87"), D("77"), D("5"))


# --- provisional ----------------------------------------------------------------------------------


def test_the_days_not_closed_make_it_provisional(books: Books) -> None:
    for n in (1, 2, 3, 7, 9):
        books.sell(date(2026, 10, n), books.ticket())
    books.close_days(date(2026, 10, 2), date(2026, 10, 3), date(2026, 10, 7))
    r = books.report(OCT_1, date(2026, 10, 10))
    assert r.provisional
    assert r.open_days_text == "du 2 octobre 2026 au 3 octobre 2026, 7 octobre 2026"
    closed = books.report(date(2026, 10, 8), date(2026, 10, 10))
    assert not closed.provisional and closed.open_days == ()


def test_today_is_provisional_until_it_is_closed(books: Books) -> None:
    assert books.report(OCT_18, OCT_18).open_days == (OCT_18,)  # before the first sale too
    books.sell(OCT_18, books.ticket())
    books.close_days()
    assert not books.report(OCT_18, OCT_18).provisional


# --- the commission -------------------------------------------------------------------------------


def comm(doc: str, amount: Any, **kw: Any) -> dict[str, Any]:
    return amadeus_line(doc=doc, **{"COMM": amount, **kw})


def test_the_commission_is_added_to_the_profit(books: Books) -> None:
    a, b = books.doc(), books.doc()
    books.sell(OCT_1, books.ticket("1000", doc=a), books.ticket("1000", doc=b), pb="2100")
    books.upload(OCT_1, comm(a, "40.50"), comm(b, "10"), comm("3940999999", "999"))
    r = books.report()
    assert r.has_commission
    assert r.totals.commission == D("50.50")  # the ticket nobody entered gives nothing
    assert r.totals.gross == D("100") and r.totals.profit == D("150.50")
    assert r.totals.margin == D("0.072")
    labels = [row.label for row in sales_report.compare_rows(r)]
    assert labels[4:7] == ["P.B − coût", "Commission des compagnies", "Profit"]
    assert_adds_up(r)


def test_a_report_uploaded_several_times_counts_once_with_its_newest_version(books: Books) -> None:
    doc = books.doc()
    books.sell(OCT_1, books.ticket(doc=doc))
    books.upload(OCT_1, comm(doc, "40"))
    assert books.report().totals.commission == D("40")
    books.upload(OCT_1, comm(doc, "40"))  # the same bytes again: no second set of lines
    assert books.report().totals.commission == D("40")
    books.upload(OCT_1, comm(doc, "25"))  # a corrected report
    assert books.report().totals.commission == D("25")
    books.upload(OCT_1, comm(doc, "40"))  # the first file again: it is the newest now
    assert books.report().totals.commission == D("40")


def test_a_later_refund_or_cancellation_line_does_not_touch_the_commission(books: Books) -> None:
    doc = books.doc()
    books.sell(OCT_1, books.ticket(doc=doc))
    books.upload(OCT_1, comm(doc, "40"))
    books.upload(date(2026, 10, 5), comm(doc, "-40", trnc="RFND"))
    books.upload(date(2026, 10, 6), comm(doc, "7", trnc="CANX"))
    assert books.report().totals.commission == D("40")


def test_the_commission_is_found_in_the_report_of_another_day(books: Books) -> None:
    """A sale is filed under its newest ticket; the other one is in an earlier report, here from
    before both periods. A ticket sold late can also be in the next day's report."""
    old, new, late = books.doc(), books.doc(), books.doc()
    books.sell(
        OCT_18,
        books.ticket(doc=old, issue_date=date(2026, 8, 3)),
        books.ticket(doc=new, issue_date=OCT_18),
    )
    books.sell(date(2026, 10, 17), books.ticket(doc=late))
    books.upload(date(2026, 8, 3), comm(old, "3"))
    books.upload(OCT_18, comm(new, "5"), comm(late, "11"))
    assert books.report(OCT_18, OCT_18).totals.commission == D("8")
    assert books.report(OCT_18, OCT_18).previous_totals.commission == D("11")


def test_a_thirteen_digit_number_of_the_report_is_the_same_ticket(books: Books) -> None:
    doc = books.doc()
    books.sell(OCT_1, books.ticket(doc=doc))
    books.upload(OCT_1, comm(f"199{doc}", "12"))
    books.upload(date(2026, 10, 2), comm(doc, "12"))
    assert books.report().totals.commission == D("12")


def test_a_ticket_set_aside_counts_for_nothing(env: Env, books: Books) -> None:
    sold, aside = books.doc(), books.doc()
    books.sell(OCT_1, books.ticket("1000", doc=sold), pb="1500")
    books.upload(OCT_1, comm(sold, "10"), comm(aside, "99"))
    day = books.db.scalars(select(ReportDay).where(ReportDay.day == OCT_1)).one()
    flags.run_comparison(books.db, books.manager, day, now=T0)
    books.db.commit()
    (flag,) = books.db.scalars(
        select(ComparisonFlag).where(
            ComparisonFlag.doc_number == aside, ComparisonFlag.kind == "not_sent"
        )
    )
    approvals.answer_flag(
        books.db, books.manager, flag.id, "not_a_sale", "Billet jamais vendu", now=T0
    )
    books.db.commit()
    accountant_id = add_user(
        env.db.owner_url, books.agency_id, "+22212345691", role=ROLE_ACCOUNTANT
    )  # fmt: skip
    accountant = books.db.scalars(select(User).where(User.id == accountant_id)).one()
    approvals.validate_flag(books.db, accountant, flag.id, True, None, now=T0)
    books.db.commit()
    assert books.report().totals == Figures(1, 1, D("1500"), D("1000"), D("10"))


# --- refunds (decision 30) ------------------------------------------------------------------------


def rfnd(doc: str, amount: str, **kw: Any) -> dict[str, Any]:
    return amadeus_line(doc=doc, total=f"-{amount}", trnc="RFND", **kw)


def test_a_refund_lowers_revenue_and_cost_alike(books: Books) -> None:
    pid = books.partner("Partenaire Un", "300")
    direct, partner = books.doc(), books.doc()
    books.sell(date(2026, 9, 2), books.ticket("1000", doc=direct), pb="1500")  # before both
    books.sell(date(2026, 9, 2), books.ticket("2000", doc=partner), partner_id=pid)
    oct_5 = date(2026, 10, 5)
    books.upload(oct_5, rfnd(direct, "400.50", staff=SIGN2, airline="199"))
    books.upload(oct_5, rfnd(direct, "600", staff=SIGN2, airline="199"), rfnd(partner, "900"))
    r = books.report()
    refunded = D("1500")  # 600 + 900: the newest upload of the day wins
    assert r.totals == Figures(0, 0, -refunded, -refunded, refunds=2, refunded=refunded)
    assert r.totals.profit == 0  # the profit does not move
    assert r.direct.figures.refunded == D("600") and r.partners.figures.refunded == D("900")
    assert [(x.label, x.figures.refunded) for x in r.by_partner] == [("Partenaire Un", D("900"))]
    assert [(x.day, x.figures.refunds) for x in r.by_day] == [(oct_5, 2)]
    assert {x.key: x.figures.refunded for x in r.by_agent} == {SIGN2: D("600"), SIGN: D("900")}
    labels = {row.label: row for row in sales_report.compare_rows(r)}
    assert labels["Remboursements"].now == "2"
    assert labels["Montant remboursé (Amadeus)"].now == "1\u202f500"
    assert_adds_up(r)


def test_a_refund_of_a_ticket_in_no_sale_has_an_unknown_origin(books: Books) -> None:
    books.upload(date(2026, 10, 3), rfnd(books.doc(), "250", airline="147"))
    r = books.report()
    assert r.unknown.figures == Figures(0, 0, D("-250"), D("-250"), refunds=1, refunded=D("250"))
    assert [line.key for line in r.kinds] == ["direct", "partner", "unknown"]
    assert [(x.key, x.figures.refunded) for x in r.by_airline] == [("147", D("250"))]
    assert_adds_up(r)


def test_a_refund_listed_again_later_counts_on_the_later_day_only(books: Books) -> None:
    doc = books.doc()
    books.upload(date(2026, 10, 3), rfnd(doc, "250"))
    books.upload(date(2026, 10, 25), rfnd(doc, "250"))  # after the period
    assert books.report().totals.refunds == 0
    assert books.report(OCT_1, OCT_31).totals.refunds == 1


def test_a_refund_typed_as_a_sale_follows_the_refund_rule_once(books: Books) -> None:
    """Its TOTAL DOC comes off revenue and cost, its P.B is not used, and the report line of the
    same ticket is not counted again (decision 30)."""
    pid = books.partner("Partenaire Un", "300")
    doc, other = books.doc(), books.doc()
    books.sell(date(2026, 10, 3), books.ticket("250", doc=doc, trnc="RFND"), pb="9999")
    books.sell(
        date(2026, 10, 4),
        books.ticket("1000"),
        books.ticket("400", doc=other, trnc="RFND"),
        partner_id=pid,
    )
    books.upload(date(2026, 10, 3), rfnd(doc, "250"))
    r = books.report()
    assert r.direct.figures == Figures(0, 0, D("-250"), D("-250"), refunds=1, refunded=D("250"))
    # the partner sale: its issued ticket (cost + fee) and the refund apart
    assert r.partners.figures == Figures(
        1, 1, D("1300") - D("400"), D("1000") - D("400"), refunds=1, refunded=D("400")
    )
    assert r.totals.profit == D("300") and r.totals.margin == D("0.231")  # 300 / 1300
    assert_adds_up(r)


def test_a_refund_of_a_ticket_set_aside_still_counts(env: Env, books: Books) -> None:
    sold, aside = books.doc(), books.doc()
    books.sell(OCT_1, books.ticket(doc=sold))
    books.upload(OCT_1, comm(sold, "1"), comm(aside, "9"))
    day = books.db.scalars(select(ReportDay).where(ReportDay.day == OCT_1)).one()
    flags.run_comparison(books.db, books.manager, day, now=T0)
    books.db.commit()
    (flag,) = books.db.scalars(
        select(ComparisonFlag).where(
            ComparisonFlag.doc_number == aside, ComparisonFlag.kind == "not_sent"
        )
    )
    approvals.answer_flag(books.db, books.manager, flag.id, "not_a_sale", "Jamais vendu", now=T0)
    books.db.commit()
    books.upload(date(2026, 10, 4), rfnd(aside, "100"))
    assert books.report().unknown.figures.refunded == D("100")


# --- the period and its edges ---------------------------------------------------------------------


def test_an_old_issue_date_does_not_widen_the_reports_read(
    books: Books, monkeypatch: pytest.MonkeyPatch
) -> None:
    old, new = books.doc(), books.doc()
    books.sell(
        OCT_18,
        books.ticket(doc=old, issue_date=date(2001, 1, 9)),
        books.ticket(doc=new, issue_date=OCT_18),
    )
    books.upload(date(2001, 1, 9), comm(old, "3"))
    books.upload(date(2002, 5, 5), comm(books.doc(), "4"))  # between: never read
    books.upload(OCT_18, comm(new, "5"))
    seen: list[tuple[date, date, set[date]]] = []
    real = sales_report._commissions

    def spy(db: Session, agency_id: int, start: date, end: date, old_days: Any = ()) -> Any:
        seen.append((start, end, set(old_days)))
        return real(db, agency_id, start, end, old_days)

    monkeypatch.setattr(sales_report, "_commissions", spy)
    assert books.report(OCT_18, OCT_18).totals.commission == D("8")
    [(start, _, old_days)] = seen
    assert start == date(2026, 9, 16)  # 31 days before the period before
    assert old_days == {date(2001, 1, 9), date(2001, 1, 10)}


def test_the_period_before_says_when_it_is_provisional(books: Books) -> None:
    books.sell(date(2026, 9, 25), books.ticket())
    books.sell(OCT_1, books.ticket())
    books.close_days(date(2026, 9, 25))
    r = books.report(OCT_1, date(2026, 10, 10))  # compared with 21 to 30 September
    assert not r.provisional and r.previous_open_days == (date(2026, 9, 25),)
    assert r.previous_open_days_text == "25 septembre 2026"


def test_a_named_period_keeps_the_dates_a_page_showed() -> None:
    november = date(2026, 11, 1)  # the page was shown on 31 October, downloaded after midnight
    p = make_period("month", november, OCT_1, OCT_31)
    assert (p.kind, p.start, p.end) == ("month", OCT_1, OCT_31)
    assert p.previous() == Period(CUSTOM, SEP_1, SEP_30)
    assert make_period("week", november, date(2026, 10, 26), november).end == november
    assert make_period("last_month", november, OCT_1, OCT_31).start == OCT_1
    for kind, start, end in [
        ("month", OCT_1, date(2026, 10, 30)),
        ("week", date(2026, 10, 27), date(2026, 11, 2)),
        ("today", OCT_1, date(2026, 10, 2)),
        ("month", date(2026, 12, 1), date(2026, 12, 31)),  # in the future
        ("last_month", SEP_1, SEP_30),  # « mois dernier » is last month only
        ("month", date(2019, 1, 1), date(2019, 1, 31)),  # older than a chosen date may be
    ]:
        with pytest.raises(sales_report.ReportError):
            make_period(kind, november, start, end)


EXTREMES = [date(1, 1, 1), date(9999, 12, 31)]


@pytest.mark.parametrize("kind", ["today", "week", "month", "last_month", "custom"])
@pytest.mark.parametrize("start", EXTREMES)
@pytest.mark.parametrize("end", EXTREMES)
def test_no_date_breaks_the_period(kind: str, start: date, end: date) -> None:
    with pytest.raises(sales_report.ReportError):
        make_period(kind, TODAY, start, end)


def test_a_partner_that_cannot_be_read_does_not_break_the_page(
    books: Books, monkeypatch: pytest.MonkeyPatch
) -> None:
    pid = books.partner("Partenaire Un", "300")
    books.sell(OCT_1, books.ticket(), partner_id=pid)
    monkeypatch.setattr(sales_report, "_partner_names", lambda db, agency_id: {})
    assert [x.label for x in books.report().by_partner] == ["Partenaire inconnu"]


# --- a cancelled ticket removed without lowering the price ---------------------------------------


def edit(books: Books, sale_id: int, tickets: Sequence[TicketInput], pb: str) -> None:
    data = Books.data(tickets, pb, None, SIGN)
    sales.edit_sale(books.db, books.manager, sale_id, data, "correction de la vente", now=T0)
    books.db.commit()


def unchanged(books: Books) -> list[tuple[int, Decimal, Decimal, Decimal, Decimal]]:
    return [
        (x.sale_id, x.old_pb, x.new_pb, x.removed_cost, x.may_add)
        for x in books.report().unchanged_prices
    ]


def test_a_removed_cancelled_ticket_with_the_same_price_is_pointed_out(books: Books) -> None:
    keep, gone = books.ticket("1000"), books.ticket("700", trnc="CANX")
    sale_id = books.sell(OCT_1, keep, gone, pb="2000")
    edit(books, sale_id, [keep], "2000")
    assert unchanged(books) == [(sale_id, D("2000"), D("2000"), D("700"), D("700"))]
    assert books.report().totals.revenue == D("2000")  # it counts: this informs, never blocks
    edit(books, sale_id, [keep], "2001")  # several edits: still not lowered
    assert unchanged(books) == [(sale_id, D("2000"), D("2001"), D("700"), D("701"))]
    edit(books, sale_id, [keep], "1300")  # lowered at last
    assert unchanged(books) == []


def test_a_price_lowered_with_the_removal_is_not_pointed_out(books: Books) -> None:
    keep, gone = books.ticket("1000"), books.ticket("700", trnc="CANX")
    sale_id = books.sell(OCT_1, keep, gone, pb="2000")
    edit(books, sale_id, [keep], "1300")
    assert unchanged(books) == []


def test_a_price_lowered_by_too_little_is_still_pointed_out(books: Books) -> None:
    keep, gone = books.ticket("1000"), books.ticket("700", trnc="CANX")
    sale_id = books.sell(OCT_1, keep, gone, pb="2000")
    edit(books, sale_id, [keep], "1999")  # by 1 only, with the removal
    assert unchanged(books) == [(sale_id, D("2000"), D("1999"), D("700"), D("699"))]
    edit(books, sale_id, [keep], "1998")  # or in an edit of its own
    assert unchanged(books) == [(sale_id, D("2000"), D("1998"), D("700"), D("698"))]
    edit(books, sale_id, [keep], "1370")  # a small part kept: within the tolerance
    assert unchanged(books) == []
    edit(books, sale_id, [keep], "1371")
    assert [x[4] for x in unchanged(books)] == [D("71")]


def test_a_removed_ticket_never_marked_cancelled_is_pointed_out(books: Books) -> None:
    keep, gone = books.ticket("1000"), books.ticket("700")
    sale_id = books.sell(OCT_1, keep, gone, pb="2000")
    edit(books, sale_id, [keep, gone], "2100")  # the price before the removal is the reference
    edit(books, sale_id, [keep], "2100")
    assert unchanged(books) == [(sale_id, D("2100"), D("2100"), D("700"), D("700"))]
    edit(books, sale_id, [keep], "1400")
    assert unchanged(books) == []


def test_a_corrected_ticket_number_is_not_pointed_out(books: Books) -> None:
    sale_id = books.sell(OCT_1, books.ticket("1000"), pb="1500")
    edit(books, sale_id, [books.ticket("1000")], "1500")
    assert unchanged(books) == []


def test_a_removal_in_two_steps(books: Books) -> None:
    keep = books.ticket("1000")
    b, c = books.ticket("700", trnc="CANX"), books.ticket("500", trnc="CANX")
    sale_id = books.sell(OCT_1, keep, b, c, pb="3000")
    edit(books, sale_id, [keep, c], "2300")  # the first removal lowers the price
    assert unchanged(books) == []  # a cancelled ticket is still there: to correct
    edit(books, sale_id, [keep], "2300")  # the second does not
    assert unchanged(books) == [(sale_id, D("2300"), D("2300"), D("500"), D("500"))]


def test_a_ticket_replaced_by_its_reissue_is_a_normal_case(books: Books) -> None:
    first = books.ticket("1000")
    sale_id = books.sell(OCT_1, first, pb="1500")
    old = books.ticket("1000", doc=first.doc_number, trnc="CANX")
    reissue = books.ticket("1020")
    edit(books, sale_id, [old, reissue], "1500")
    edit(books, sale_id, [reissue], "1500")
    assert unchanged(books) == []  # it costs about the same: no alarm
    cheaper = books.ticket("400")
    edit(
        books, sale_id, [books.ticket("1020", doc=reissue.doc_number, trnc="CANX"), cheaper], "1500"
    )
    edit(books, sale_id, [cheaper], "1500")
    assert unchanged(books) == [(sale_id, D("1500"), D("1500"), D("1020"), D("600"))]


# --- refunds: which line decides, and the margin --------------------------------------------------


def test_the_latest_report_date_decides_whatever_the_upload_order(books: Books) -> None:
    doc = books.doc()
    books.upload(date(2026, 10, 10), rfnd(doc, "300"))
    books.upload(date(2026, 10, 3), rfnd(doc, "100"))  # uploaded later, for an earlier day
    assert books.report(OCT_1, date(2026, 10, 5)).totals.refunds == 0
    found = books.report(date(2026, 10, 6), date(2026, 10, 10)).totals
    assert (found.refunds, found.refunded) == (1, D("300"))
    assert books.report().totals.refunded == D("300")


def test_a_newest_line_without_an_amount_counts_nothing_and_is_counted_apart(
    books: Books,
) -> None:
    doc = books.doc()
    books.upload(date(2026, 10, 3), rfnd(doc, "300"))
    books.upload(date(2026, 10, 4), amadeus_line(doc=doc, total=None, trnc="RFND"))
    r = books.report()
    assert r.totals == Figures() and r.refunds_without_amount == 1
    books.upload(date(2026, 10, 5), amadeus_line(doc=books.doc(), total=0, trnc="RFND"))
    assert books.report().refunds_without_amount == 2


def test_a_refund_listed_again_after_the_lookahead_counts_twice(books: Books) -> None:
    """The trade-off of the bounded read (REFUND_LOOKAHEAD, 92 days): an Amadeus report lists a
    refund once, so a ticket listed again so long after is not expected."""
    doc = books.doc()
    books.upload(date(2026, 6, 1), rfnd(doc, "250"))
    books.upload(OCT_1, rfnd(doc, "250"))
    assert books.report(date(2026, 6, 1), date(2026, 6, 30)).totals.refunds == 1
    assert books.report().totals.refunds == 1


def test_a_refund_without_an_airline_has_its_own_line(books: Books) -> None:
    books.upload(date(2026, 10, 3), rfnd(books.doc(), "250", airline=""))
    (line,) = books.report().by_airline
    assert (line.key, line.label) == ("?", "Compagnie non indiquée")


def test_refunds_larger_than_the_sales_leave_the_margin_on_the_price_before_them(
    books: Books,
) -> None:
    books.sell(OCT_1, books.ticket("1000"), pb="1200")
    books.upload(date(2026, 10, 2), rfnd(books.doc(), "5000"))
    r = books.report()
    assert r.totals.revenue == D("-3800") and r.totals.profit == D("200")
    assert r.totals.margin == D("0.167")  # 200 / 1200: before the refunds
    rows = {row.label: row for row in sales_report.compare_rows(r)}
    assert rows["Marge (profit ÷ P.B avant remboursements)"].now == "16,7\u202f%"
    assert rows["Chiffre d'affaires (P.B)"].percent == "—"  # nothing to compare with
    assert [bar.revenue for bar in r.bars] == [D("1200"), D("-5000")]
    assert r.bars[1].height == 2.0  # the smallest bar, its amount said in words


# --- every breakdown adds up, whatever the sales --------------------------------------------------


@dataclass
class Model:
    """What the test knows of one sale: the report must agree with it."""

    day: date
    sign: str
    partner_id: int | None
    pb: Decimal  # typed, direct sales only
    tickets: list[tuple[str, str, Decimal, bool]] = field(default_factory=list)
    active: bool = True


@dataclass(frozen=True)
class Refund:
    """An RFND line the test writes in a report."""

    doc: str
    airline: str
    day: date
    sign: str
    amount: Decimal


FEES = {"Partenaire Un": "300", "Partenaire Deux": "0", "Partenaire Trois": "125.55"}


def expected(
    models: Sequence[Model],
    fees: dict[int, Decimal],
    comms: dict[str, Decimal],
    refunds: Sequence[Refund] = (),
) -> Any:
    """Figures per (day, sign, airline key, side), computed the long way. The side is a partner
    id, "direct" or "unknown"."""
    found: dict[tuple[date, str, str, int | str], Figures] = defaultdict(Figures)
    for m in models:
        live = [t for t in m.tickets if not t[3]]
        if not m.active or not live:
            continue
        if m.partner_id is None and len(live) < len(m.tickets):
            continue  # a direct sale with a cancelled ticket: to correct, out of the figures
        cost = sum((t[2] for t in live), D(0))
        pb = m.pb if m.partner_id is None else cost + fees[m.partner_id] * len(live)
        airlines = {t[1] for t in live}
        side: int | str = "direct" if m.partner_id is None else m.partner_id
        key = (m.day, m.sign, airlines.pop() if len(airlines) == 1 else "", side)
        found[key] += Figures(
            1, len(live), pb, cost, sum((comms.get(t[0], D(0)) for t in live), D(0))
        )
    held = {t[0]: m for m in models if m.active for t in m.tickets}
    for r in refunds:
        holder = held.get(r.doc)
        side = "unknown"
        if holder is not None:
            side = "direct" if holder.partner_id is None else holder.partner_id
        found[(r.day, r.sign, r.airline, side)] += Figures(
            revenue=-r.amount, cost=-r.amount, refunds=1, refunded=r.amount
        )
    return found


@pytest.mark.parametrize("seed", [1, 2, 3])
def test_every_breakdown_adds_up_to_the_totals(books: Books, seed: int) -> None:
    rng = random.Random(seed)  # noqa: S311 - made-up sales, not a secret
    fees = {books.partner(name, fee): D(fee) for name, fee in FEES.items()}

    def money(top: int) -> Decimal:
        return D(rng.randrange(0, top * 100)) / 100

    def some_day() -> date:
        return SEP_1 + timedelta(days=rng.randrange(0, 47))  # to 17 October

    def content() -> tuple[list[TicketInput], list[tuple[str, str, Decimal, bool]]]:
        inputs, known = [], []
        for _ in range(rng.choice([1, 1, 2, 3])):
            doc, airline, cost = books.doc(), rng.choice(["199", "147", "495", "999"]), money(50000)
            cancelled = rng.random() < 0.1
            trnc = "CANX" if cancelled else rng.choice(["TKTT", "EMDA"])
            inputs.append(books.ticket(str(cost), doc=doc, airline=airline, trnc=trnc))
            known.append((doc, airline, cost, cancelled))
        return inputs, known

    models: list[Model] = []
    for _ in range(45):
        tickets, known = content()
        partner_id = rng.choice([None, None, *fees])
        model = Model(some_day(), rng.choice([SIGN, SIGN2, SIGN3]), partner_id, money(90000), known)
        models.append(model)
        sale_id = books.sell(
            model.day, *tickets, pb=str(model.pb), partner_id=partner_id, sign=model.sign
        )
        action = rng.choice(["keep", "keep", "edit", "move", "void"])
        if action == "edit":
            tickets, model.tickets = content()
            model.partner_id, model.pb = rng.choice([None, *fees]), money(90000)
            data = Books.data(tickets, str(model.pb), model.partner_id, model.sign)
            sales.edit_sale(books.db, books.manager, sale_id, data, "prix revu", now=T0)
        elif action == "move":
            while (new_day := some_day()) == model.day:
                pass
            sales.move_sale_day(books.db, books.manager, sale_id, new_day, "mauvais jour", now=T0)
            model.day = new_day
        elif action == "void":
            sales.void_sale(books.db, books.manager, sale_id, "vente annulée", now=T0)
            model.active = False
        books.db.commit()

    # Refunds, on a later day than the sale: of sold tickets (of any sale, voided ones included)
    # and of tickets in no sale (forgotten, set aside, sold before the application).
    refunds: list[Refund] = []
    for m in models:
        for doc, airline, _, _ in m.tickets:
            if rng.random() < 0.25 and m.day < date(2026, 10, 17):
                day = m.day + timedelta(
                    days=rng.randrange(1, (date(2026, 10, 17) - m.day).days + 1)
                )
                sign = rng.choice([SIGN, SIGN2, "0009ZZ"])
                refunds.append(Refund(doc, airline, day, sign, money(3000) + D("0.01")))
    for _ in range(4):
        day, sign = some_day(), rng.choice([SIGN, "0009ZZ"])
        refunds.append(Refund(books.doc(), "147", day, sign, money(3000) + D("0.01")))

    def refund_line(r: Refund, amount: Decimal) -> dict[str, Any]:
        return amadeus_line(doc=r.doc, airline=r.airline, total=-amount, staff=r.sign, trnc="RFND")

    # Two versions of each day's report: only the second one counts. Each also lists a ticket that
    # is in no sale (forgotten or set aside): its commission counts for nothing.
    comms: dict[str, Decimal] = {}
    for day in sorted({m.day for m in models} | {r.day for r in refunds}):
        docs = [t[0] for m in models if m.day == day for t in m.tickets]
        back = [r for r in refunds if r.day == day]
        unsold = comm(books.doc(), "999.99")
        first = [refund_line(r, D("1.11")) for r in back]
        books.upload(day, *(comm(doc, "77.77") for doc in docs), unsold, *first)
        final = {doc: money(500) for doc in docs}
        sold = [comm(doc, str(amount)) for doc, amount in final.items()]
        books.upload(day, *sold, unsold, *(refund_line(r, r.amount) for r in back))
        comms.update(final)

    report = books.report()
    found = expected(models, fees, comms, refunds)
    now = {k: f for k, f in found.items() if k[0] >= OCT_1}
    before = {k: f for k, f in found.items() if date(2026, 9, 13) <= k[0] < OCT_1}
    assert report.totals == sum(now.values(), Figures())
    assert report.previous_totals == sum(before.values(), Figures())
    assert report.totals.sales > 5 and report.totals.commission > 0  # not vacuous
    assert report.totals.refunds > 2 and report.unknown.figures.refunds > 0
    assert_adds_up(report)

    def grouped(position: int) -> dict[str, Figures]:
        out: dict[str, Figures] = defaultdict(Figures)
        for key, figures in now.items():
            if position != 3 or isinstance(key[3], int):
                out[str(key[position])] += figures
        return dict(out)

    for position, lines in enumerate(
        (report.by_day, report.by_agent, report.by_airline, report.by_partner)
    ):
        assert {line.key: line.figures for line in lines} == grouped(position)
    sides: dict[str, Figures] = defaultdict(Figures)
    for key, figures in now.items():
        sides["partner" if isinstance(key[3], int) else str(key[3])] += figures
    shown = {line.key: line.figures for line in report.kinds if line.figures != Figures()}
    assert shown == dict(sides)
    for line in (*report.by_day, *report.by_agent, *report.by_airline, *report.by_partner):
        for amount in (line.figures.revenue, line.figures.cost, line.figures.commission):
            assert isinstance(amount, Decimal)


def test_without_a_cancelled_ticket_it_agrees_with_the_day_page(books: Books) -> None:
    pid = books.partner("Partenaire Un", "300")
    books.sell(OCT_1, books.ticket("1000.55"), books.ticket("20"), partner_id=pid)
    books.sell(OCT_1, books.ticket("400"), pb="399.99")
    totals = sales.day_totals(sales.sales_for_day_for(books.db, books.manager, OCT_1))
    found = books.report(OCT_1, OCT_1).totals
    assert (found.sales, found.tickets, found.revenue, found.cost, found.profit) == (
        totals.sales, totals.tickets, totals.revenue, totals.cost, totals.profit,
    )  # fmt: skip


# --- the plans, on Postgres only (CI) -------------------------------------------------------------


def _pad_sales(w: World) -> None:
    """400 days of 20 sales per agency (one ticket each, and a second version for one sale in
    ten) and one report a day with 30 lines, then fresh statistics."""
    for agency_id, manager_id in (
        (w.seeded.agency_a, w.seeded.manager_a),
        (w.seeded.agency_b, w.seeded.manager_b),
    ):
        with owner_session(w.db.owner_url) as s:
            rebind_tenant(s, agency_id)
            report_days = [
                ReportDay(agency_id=agency_id, day=OCT_18 - timedelta(days=n), status="open")
                for n in range(400)
            ]
            uploads = [
                Upload(
                    agency_id=agency_id,
                    filename="pad.xlsx",
                    sha256=f"{n:064d}",
                    report_range_raw="01OCT",
                    report_date=OCT_18 - timedelta(days=n),
                    generated_on=OCT_18,
                    ticket_count=30,
                    warnings=[],
                )
                for n in range(400)
            ]
            s.add_all([*report_days, *uploads])
            s.flush()
            heads = [
                Sale(
                    agency_id=agency_id,
                    report_day_id=day.id,
                    staff_sign=f"{n % 5:04d}PD",
                    created_by_user_id=manager_id,
                )
                for day in report_days
                for n in range(20)
            ]
            s.add_all(heads)
            s.flush()
            s.execute(
                insert(SaleVersion),
                [
                    {
                        "agency_id": agency_id, "sale_id": head.id, "version_no": 1,
                        "report_day_id": head.report_day_id, "staff_sign": head.staff_sign,
                        "ag_kind": "direct", "ag_label": "BRUGE", "pb": D("1500"),
                        "cost_total": D("1000"), "clt": "CLIENT", "payment_method": "cash",
                        "tickets": [], "source": "form", "actor_user_id": manager_id,
                    }
                    for head in heads
                ],
            )  # fmt: skip
            s.execute(
                insert(SaleVersion),
                [
                    {
                        "agency_id": agency_id, "sale_id": head.id, "version_no": 2,
                        "report_day_id": head.report_day_id, "staff_sign": head.staff_sign,
                        "ag_kind": "direct", "ag_label": "BRUGE", "pb": D("1400"),
                        "cost_total": D("1000"), "clt": "CLIENT", "payment_method": "cash",
                        "tickets": [], "source": "form", "actor_user_id": manager_id,
                    }
                    for head in heads[::10]
                ],
            )  # fmt: skip
            for head in heads[::10]:
                head.current_version = 2
            s.execute(
                insert(SaleTicket),
                [
                    {
                        "agency_id": agency_id, "sale_id": head.id, "position": 1,
                        "doc_number": f"{agency_id:01d}{head.id:09d}"[-10:],
                    }
                    for head in heads
                ],
            )  # fmt: skip
            s.execute(
                insert(AmadeusLine),
                [
                    {
                        "agency_id": agency_id, "upload_id": upload.id, "seq_no": str(n),
                        "seq_order": n, "doc_number": f"{upload.id:06d}{n:04d}", "airline": "199",
                        "total_doc": D("1000"), "comm": D("5"), "pax_name": "PAD/PAX",
                        "pax_type": "ADT", "staff_sign": "0000PD", "rloc": "ABC123",
                        "trnc": "TKTT", "flags": [], "source_row": n,
                    }
                    for upload in uploads
                    for n in range(1, 31)
                ],
            )  # fmt: skip
            s.commit()
    engine = make_engine(w.db.owner_url)
    try:
        with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
            connection.exec_driver_sql("ANALYZE")
    finally:
        engine.dispose()


def test_the_reads_of_the_report_use_their_indexes(web_db: WebDb) -> None:
    if web_db.mode != "app-role":
        pytest.skip("the plans are checked as the separate application role on Postgres")
    w = World(web_db)
    try:
        _pad_sales(w)
        a = w.seeded.agency_a
        week = (date(2026, 10, 12), OCT_18)
        cases = [
            (
                "JOIN sale_versions",
                lambda s: sales_report._sales_between(s, a, *week),
                (
                    {"uq_report_days_agency_day"},
                    {"ix_sales_agency_day_sign"},
                    {"uq_sale_versions_agency_sale_version"},
                ),
            ),
            (
                "JOIN amadeus_lines",
                lambda s: sales_report._commissions(s, a, *week),
                (
                    {"ix_uploads_agency_report_date"},
                    {"ix_amadeus_lines_agency_upload_order", "uq_amadeus_lines_agency_upload_doc"},
                ),
            ),
            (
                "JOIN amadeus_lines",
                lambda s: sales_report._refund_lines(s, a, *week),
                (
                    {"ix_uploads_agency_report_date"},
                    {"ix_amadeus_lines_agency_upload_order", "uq_amadeus_lines_agency_upload_doc"},
                ),
            ),
            (
                "version_no <",
                lambda s: sales_report._history(s, a, *week),
                (
                    {"uq_report_days_agency_day"},
                    {"ix_sales_agency_day_sign"},
                    {"uq_sale_versions_agency_sale_version"},
                ),
            ),
            (
                "FROM sale_tickets",
                lambda s: sales_report._origins(s, a, [f"{a}{n:09d}"[-10:] for n in (5, 9)]),
                (
                    {"uq_sale_tickets_agency_doc_number"},
                    {"uq_sales_agency_id_id", "pk_sales"},
                    {"uq_sale_versions_agency_sale_version"},
                ),
            ),
            (
                "FROM report_days",
                lambda s: sales_report._open_days(s, a, *week, OCT_18),
                ({"uq_report_days_agency_day"},),
            ),
        ]
        for marker, run, wanted in cases:
            hot = Hot(marker, Scope(agency_id=a), run, marker, frozenset())
            [(statement, parameters)] = record_sql(w, hot)
            used, node_types = facts(explain(w, hot, statement, parameters))
            for one_of in wanted:
                assert used & one_of, f"{marker}: plan used {sorted(used)}, wanted {one_of}"
            assert "Seq Scan" not in node_types, f"{marker}: sequential scan in {node_types}"
    finally:
        w.close()


def test_totals_only_counts_the_same_and_reads_less(books: Books) -> None:
    """« Résumé du matin »'s path: the same totals (both periods), commission, sales to correct,
    refunds without an amount and open days as the full report, on a mixed month; it does not
    read the earlier versions, the owners of the signs or the partners' names."""
    pid = books.partner("Partenaire Un", "300")
    a, b = books.doc(), books.doc()
    books.sell(OCT_1, books.ticket("1000", doc=a), pb="1400")
    books.sell(date(2026, 10, 2), books.ticket("900"), partner_id=pid, sign=SIGN2)
    keep = books.ticket("1000")
    changed = books.sell(date(2026, 10, 3), keep, books.ticket("700", trnc="CANX"), pb="2000")
    edit(books, changed, [keep], "2000")  # « Prix à vérifier »: the full report only
    books.sell(date(2026, 10, 4), books.ticket("800"), books.ticket("300", trnc="CANX"))
    books.sell(date(2026, 9, 20), books.ticket("600"), books.ticket("200", trnc="CANX"))
    books.upload(OCT_1, comm(a, "40.50"), rfnd(b, "500"))
    books.upload(date(2026, 10, 5), amadeus_line(doc=books.doc(), total=None, trnc="RFND"))
    full = books.report()
    seen: list[str] = []

    def listener(*args: Any) -> None:
        if "set_config" not in args[2]:  # the tenant setting (Postgres)
            seen.append(args[2])

    engine = books.db.get_bind()
    event.listen(engine, "before_cursor_execute", listener)
    try:
        quick = sales_report.build_report(
            books.db, books.manager, Period(CUSTOM, OCT_1, OCT_18), today=TODAY, totals_only=True
        )
    finally:
        event.remove(engine, "before_cursor_execute", listener)
    assert full.unchanged_prices and not quick.unchanged_prices
    for name in (
        "totals", "previous_totals", "has_commission", "open_days", "previous_open_days",
        "refunds_without_amount", "previous_refunds_without_amount",
    ):  # fmt: skip
        assert getattr(quick, name) == getattr(full, name), name
    assert sales_report.compare_rows(quick) == sales_report.compare_rows(full)
    assert [(s.sale_id, s.previous) for s in quick.to_correct] == [
        (s.sale_id, s.previous) for s in full.to_correct
    ]
    assert len(full.to_correct) == 2 and full.previous_to_correct == 1
    assert full.totals.commission == D("40.50") and full.totals.refunds == 1
    read = " ".join(seen).lower()
    assert "from partners" not in read and "staff_sign_links" not in read
    assert "sale_versions.version_no <" not in read  # the earlier versions
    assert len(seen) <= 5  # sales, commissions, refund lines, their sales, open days

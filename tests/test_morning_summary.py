"""« Résumé du matin » on the home page (phase H, slice H3): what each role sees, the figures of
« Bilan des ventes » for the manager only, late payments, days not closed, flags waiting, another
agency never, a database error never breaks the home page, and a fixed number of statements.
Made-up data only; the amounts are chosen so that none of them appears by chance."""

from __future__ import annotations

import logging
import re
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from app import (
    client_alerts,
    morning_summary,
    partner_alerts,
    sales,
    sales_report,
    sales_rules,
    tenancy,
)
from app.client_alerts import ClientAlerts
from app.models import ReportDay
from app.partner_alerts import PartnerAlert, PartnerAlerts
from app.partner_ledger import ALERT_OVERDUE
from tests.builders import amadeus_line, build_amadeus_xlsx
from tests.flag_support import D20, D21, FlagWorld
from tests.page_support import Env, fr
from tests.test_query_counts import statements
from tests.test_sale_pages import (
    D1,
    D2,
    D3,
    D4,
    SIGN,
    TODAY,
    YESTERDAY,
    accountant,
    enter,
    set_day_status,
    text_of,
    tk,
)
from tests.web_support import WebDb

DAY_BEFORE = "2026-10-16"
PB, COST = "77777", "54321"  # profit 23 456, margin 30,2 %
PROFIT = fr(23456)
MARGIN = "30,2 %"


@pytest.fixture
def env(web_db: WebDb) -> Env:
    e = Env(web_db)
    e.link(e.seeded.staff_a, SIGN)
    return e


def block(html: str) -> str:
    """The text of the « Résumé du matin » section, or '' when there is none."""
    found = re.search(r'<section class="card"[^>]*id="morning-summary">(.*?)</section>', html, re.S)
    return text_of(found.group(1)) if found else ""


def rows(html: str) -> dict[str, list[str]]:
    table = html.split('id="morning-figures"')[1].split("</table>")[0]
    out: dict[str, list[str]] = {}
    for row in re.findall(r"<tr>(.*?)</tr>", table, re.S)[1:]:
        cells = [text_of(c).strip() for c in re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", row, re.S)]
        out[cells[0]] = cells[1:]
    return out


def sell_yesterday(env: Env) -> None:
    enter(env.manager_a(), tk(D1, COST), staff_sign=SIGN, day=YESTERDAY, pb=PB)


# --- what each role sees --------------------------------------------------------------------------


def test_yesterday_is_the_calendar_day_before_even_on_a_monday() -> None:
    monday = date(2026, 10, 19)
    assert morning_summary.yesterday_of(monday) == date(2026, 10, 18)  # Sunday, not Friday
    assert morning_summary.yesterday_of(date(2027, 1, 1)) == date(2026, 12, 31)


def test_the_manager_sees_yesterdays_figures_from_the_sales_report(env: Env) -> None:
    sell_yesterday(env)
    enter(env.manager_a(), tk(D2, "1000"), staff_sign=SIGN, day=DAY_BEFORE, pb="1100")
    html = env.manager_a().get("/").text
    shown = block(html)
    assert "Résumé du matin" in shown and "samedi 17 octobre 2026" in shown
    assert "comparé au 16 octobre 2026" in shown
    found = rows(html)
    assert found["Ventes"] == ["1", "1", "0", "0,0 %"]
    assert found["Chiffre d'affaires (P.B)"][:2] == [fr(77777), fr(1100)]
    assert found["Coût Amadeus"][:2] == [fr(54321), fr(1000)]
    assert found["Profit"][:2] == [PROFIT, fr(100)]
    assert found["Marge"][0] == MARGIN
    assert "Provisoire" in shown and "Avant-hier n'est pas clôturé non plus." in shown
    link = f'href="/sales-report?period=custom&amp;start={YESTERDAY}&amp;end={YESTERDAY}"'
    assert link in html


def bilan_totals(html: str) -> dict[str, list[str]]:
    """The totals table of « Bilan des ventes », by row label: this period, the one before, the
    change and the percentage."""
    table = html.split('id="totals"')[1].split("</table>")[0]
    out: dict[str, list[str]] = {}
    for row in re.findall(r"<tr>(.*?)</tr>", table, re.S)[1:]:
        cells = [text_of(c).strip() for c in re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", row, re.S)]
        out[cells[0]] = cells[1:]
    return out


def amadeus_for(env: Env, day: str, *lines: dict[str, Any]) -> None:
    """An Amadeus report dated ``day`` (a day of October 2026), uploaded the day after."""
    after = date.fromisoformat(day) + timedelta(days=1)
    current = f"{after:%d}-OCT-2026"
    data = build_amadeus_xlsx(list(lines), range_raw=f"{day[-2:]}OCT", current=current)
    env.load(data=data)


@pytest.mark.parametrize("kind", ["plain", "refund", "commission"])
def test_the_figures_follow_the_sales_report_exactly(env: Env, kind: str) -> None:
    """The same figures as « Bilan des ventes » for that one day, row by row and cell by cell:
    nothing recomputed. Also with a refund (RFND) and with an airline commission."""
    sell_yesterday(env)
    enter(env.manager_a(), tk(D2, "1000"), staff_sign=SIGN, day=DAY_BEFORE, pb="1100")
    if kind == "refund":
        amadeus_for(env, YESTERDAY, amadeus_line(doc=D1, total="-1234", trnc="RFND"))
    elif kind == "commission":
        amadeus_for(env, YESTERDAY, amadeus_line(doc=D1, total=COST, COMM="321.50"))
    c = env.manager_a()
    report = c.get(f"/sales-report?period=custom&start={YESTERDAY}&end={YESTERDAY}").text
    expected = bilan_totals(report)
    found = rows(c.get("/").text)
    assert found == expected
    if kind == "refund":
        assert expected["Remboursements"][0] == "1"
        assert expected["Montant remboursé (Amadeus)"][0] == fr(1234)
    elif kind == "commission":
        assert expected["Commission des compagnies"][0] == "321,50"
    else:
        assert "Remboursements" not in expected and "Commission des compagnies" not in expected


# --- « Aujourd'hui »: today's entered sales -------------------------------------------------------


def today_block(html: str) -> str:
    """The text of the « Aujourd'hui » section, or '' when there is none."""
    found = re.search(r'<section class="card"[^>]*id="today-summary">(.*?)</section>', html, re.S)
    return text_of(found.group(1)) if found else ""


def today_rows(html: str) -> dict[str, str]:
    part = html.split('id="today-summary"')[1].split("</section>")[0]
    found = re.findall(
        r'<div class="stat-row"[^>]*><span>(.*?)</span><span class="num">(.*?)</span></div>', part
    )
    return {text_of(k).strip(): text_of(v).strip() for k, v in found}


def sell_today(env: Env) -> None:
    enter(env.manager_a(), tk(D1, COST), staff_sign=SIGN, day=TODAY, pb=PB)


def test_the_manager_sees_todays_sales_with_cost_profit_and_margin(env: Env) -> None:
    sell_today(env)
    enter(env.manager_a(), tk(D2, "1000"), staff_sign=SIGN, day=YESTERDAY, pb="1100")
    html = env.manager_a().get("/").text
    shown = today_block(html)
    assert "Aujourd'hui" in shown and "18 octobre 2026" in shown
    assert today_rows(html) == {
        "Ventes": "1",
        "Billets": "1",
        "P.B total": fr(77777) + " MRU",
        "Coût": fr(54321) + " MRU",
        "Profit": PROFIT + " MRU",
        "Marge": MARGIN,
    }
    assert f'href="/days/{TODAY}"' in html.split('id="today-summary"')[1].split("</section>")[0]
    # above « Résumé du matin »
    assert html.index('id="today-summary"') < html.index('id="morning-summary"')


def test_the_manager_today_figures_are_those_of_the_day_page(env: Env) -> None:
    sell_today(env)
    c = env.manager_a()
    day_page = text_of(c.get(f"/days/{TODAY}").text)
    found = today_rows(c.get("/").text)
    assert found["Profit"].removesuffix(" MRU") in day_page
    assert found["P.B total"].removesuffix(" MRU") in day_page


def test_the_accountant_sees_todays_count_and_pb_never_cost_profit_or_margin(env: Env) -> None:
    sell_today(env)
    html = accountant(env).get("/").text
    shown = today_block(html)
    assert today_rows(html) == {"Ventes": "1", "Billets": "1", "P.B total": fr(77777) + " MRU"}
    for word in ("Coût", "Profit", "Marge", "marge", "profit"):
        assert word not in shown, word
    for amount in (fr(54321), PROFIT, MARGIN):
        assert amount not in html, amount  # not on the whole page


def test_the_accountants_today_figures_never_sum_a_cost(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    sell_today(env)
    c = accountant(env)

    def no_cost(*args: Any) -> Any:
        raise AssertionError("a cost was summed for the accountant")

    monkeypatch.setattr(sales_rules, "sale_cost", no_cost)
    assert today_rows(c.get("/").text)["P.B total"] == fr(77777) + " MRU"


def test_an_agent_gets_no_today_block_and_no_total(env: Env) -> None:
    sell_today(env)
    enter(env.manager_a(), tk(D2, "1000"), staff_sign=SIGN, day=TODAY, pb="1100")
    html = env.staff_a().get("/").text
    assert 'id="today-summary"' not in html and "Aucune vente aujourd'hui." not in html
    for amount in (fr(78877), fr(55321), fr(77777), PROFIT, MARGIN, fr(23556)):
        assert amount not in html, amount


@pytest.mark.parametrize("role", ["manager", "accountant"])
def test_no_sale_today_is_an_empty_state(env: Env, role: str) -> None:
    sell_yesterday(env)
    c = env.manager_a() if role == "manager" else accountant(env)
    html = c.get("/").text
    assert "Aucune vente aujourd'hui." in today_block(html)
    assert today_rows(html) == {}


def test_another_agency_never_sees_todays_figures(env: Env) -> None:
    sell_today(env)
    html = env.manager_b().get("/").text
    assert "Aucune vente aujourd'hui." in today_block(html)
    for amount in (fr(77777), fr(54321), PROFIT):
        assert amount not in html, amount


# --- sales left out of the figures ----------------------------------------------------------------

TO_CORRECT_LINK = (
    f"/sales-report?period=custom&amp;start={YESTERDAY}&amp;end={YESTERDAY}#to-correct-title"
)


def sell_to_correct_yesterday(env: Env) -> None:
    """A direct sale holding a cancelled ticket: « vente à corriger », out of the figures."""
    enter(env.manager_a(), tk(D3), tk(D4, "500", trnc="CANX"), staff_sign=SIGN, day=YESTERDAY)


def test_a_sale_to_correct_alone_is_not_no_sale(env: Env) -> None:
    sell_to_correct_yesterday(env)
    c = env.manager_a()
    html = c.get("/").text
    shown = block(html)
    assert "Aucune vente hier." not in shown and 'id="morning-no-sales"' not in html
    assert "1 vente à corriger : hors des chiffres" in shown
    line = re.search(r'id="morning-to-correct">(.*?)</p>', html, re.S)
    assert line and f'href="{TO_CORRECT_LINK}"' in line.group(1)
    target = c.get(TO_CORRECT_LINK.replace("&amp;", "&").split("#")[0]).text
    assert 'id="to-correct-title"' in target  # the anchor the link goes to


def test_a_sale_to_correct_next_to_counted_sales(env: Env) -> None:
    sell_yesterday(env)
    sell_to_correct_yesterday(env)
    enter(env.manager_a(), tk(D2, "1000"), staff_sign=SIGN, day=DAY_BEFORE, pb="1100")
    html = env.manager_a().get("/").text
    shown = block(html)
    assert rows(html)["Ventes"][:3] == ["1", "1", "0"]  # the sale to correct is not counted
    assert "1 vente à corriger : hors des chiffres" in shown
    assert "Aucune vente hier." not in shown


def test_a_sale_to_correct_of_the_day_before_is_not_yesterdays(env: Env) -> None:
    enter(env.manager_a(), tk(D3), tk(D4, "500", trnc="CANX"), staff_sign=SIGN, day=DAY_BEFORE)
    html = env.manager_a().get("/").text
    assert 'id="morning-to-correct"' not in html and "Aucune vente hier." in block(html)


def test_a_refund_without_an_amount_is_said(env: Env) -> None:
    sell_yesterday(env)
    amadeus_for(env, YESTERDAY, amadeus_line(doc="1990000077", total=None, trnc="RFND"))
    html = env.manager_a().get("/").text
    line = re.search(r'id="morning-no-amount">(.*?)</p>', html, re.S)
    assert line and "1 remboursement sans montant : non compté" in text_of(line.group(1))


def test_a_closed_yesterday_is_not_provisional(env: Env) -> None:
    sell_yesterday(env)
    set_day_status(env, "closed")
    shown = block(env.manager_a().get("/").text)
    assert shown and "Provisoire" not in shown and "pas encore clôturé" not in shown


def test_the_accountant_sees_counts_and_pb_total_never_cost_profit_or_margin(env: Env) -> None:
    sell_yesterday(env)
    html = accountant(env).get("/").text
    shown = block(html)
    found = rows(html)
    assert list(found) == ["Ventes", "P.B total"]
    assert found["Ventes"][0] == "1" and found["P.B total"][0] == fr(77777)
    assert "Provisoire" in shown
    assert f'href="/days/{YESTERDAY}"' in html and "/sales-report" not in html
    for word in ("Coût", "Profit", "Marge", "marge", "profit"):
        assert word not in shown, word
    for amount in (fr(54321), PROFIT, MARGIN, fr(23456)):
        assert amount not in html, amount  # not on the whole page


def test_the_accountants_figures_never_sum_a_cost(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Her block sums the P.B only: the cost of a sale is never even added up for it."""
    sell_yesterday(env)
    c = accountant(env)

    def no_cost(*args: Any) -> Any:
        raise AssertionError("a cost was summed for the accountant")

    monkeypatch.setattr(sales_rules, "sale_cost", no_cost)
    found = rows(c.get("/").text)
    assert found["P.B total"][0] == fr(77777)


@pytest.mark.parametrize("sold", [True, False])
def test_the_accountants_link_to_yesterday_opens(env: Env, sold: bool) -> None:
    """Yesterday's day page opens even when yesterday has no day at all (nobody wrote to it)."""
    if sold:
        sell_yesterday(env)
    c = accountant(env)
    html = c.get("/").text
    if not sold:  # nothing written to yesterday: no report day, so not provisional
        assert "Aucune vente hier." in block(html) and "Provisoire" not in block(html)
    assert f'href="/days/{YESTERDAY}"' in html
    assert c.get(f"/days/{YESTERDAY}").status_code == 200


def test_an_agent_gets_no_block_and_no_total(env: Env) -> None:
    sell_yesterday(env)
    html = env.staff_a().get("/").text
    assert "Résumé du matin" not in html and 'id="morning-summary"' not in html
    for amount in (fr(77777), fr(54321), PROFIT, MARGIN):
        assert amount not in html, amount


@pytest.mark.parametrize("role", ["manager", "accountant"])
def test_no_sale_yesterday_is_an_empty_state(env: Env, role: str) -> None:
    enter(env.manager_a(), tk(D1, COST), staff_sign=SIGN, day=TODAY, pb=PB)  # today, not yesterday
    c = env.manager_a() if role == "manager" else accountant(env)
    html = c.get("/").text
    shown = block(html)
    assert "Aucune vente hier." in shown and 'id="morning-figures"' not in html
    assert "Provisoire" not in shown  # nobody wrote to yesterday: not listed, as in the report


def test_another_agency_never_sees_these_figures(env: Env) -> None:
    sell_yesterday(env)
    html = env.manager_b().get("/").text
    assert "Aucune vente hier." in block(html)
    for amount in (fr(77777), fr(54321), PROFIT):
        assert amount not in html, amount


def test_late_payments_reuse_the_home_page_alerts(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    today = date.fromisoformat(TODAY)
    late = PartnerAlert(
        partner_id=1, name="Partenaire Synth", amount=Decimal("4321.00"),
        start=today - timedelta(days=40), end=today - timedelta(days=31),
        due=today - timedelta(days=16), level=ALERT_OVERDUE, today=today,
    )  # fmt: skip
    monkeypatch.setattr(partner_alerts, "partner_alerts", lambda *a: PartnerAlerts((late,), (), ()))
    monkeypatch.setattr(
        client_alerts,
        "client_alerts",
        lambda *a: ClientAlerts(2, 0, 0, 0, overdue_amount=Decimal("8765.00")),
    )
    html = env.manager_a().get("/").text
    clients = re.search(r'id="morning-clients-late">(.*?)</div>', html, re.S)
    partners = re.search(r'id="morning-partners-late">(.*?)</div>', html, re.S)
    assert clients and partners
    assert 'href="/client-reports/unpaid"' in clients.group(1)
    assert "2 · " + fr(8765) in text_of(clients.group(1))
    assert 'href="/partner-accounts"' in partners.group(1)
    assert "1 · " + fr(4321) in text_of(partners.group(1))


def test_days_not_closed_link_to_the_oldest_close(env: Env) -> None:
    enter(env.manager_a(), tk(D1, COST), staff_sign=SIGN, day=DAY_BEFORE, pb=PB)
    sell_yesterday_d2 = tk(D2, "500")
    enter(env.manager_a(), sell_yesterday_d2, staff_sign=SIGN, day=YESTERDAY, pb="600")
    html = env.manager_a().get("/").text
    days = re.search(r'id="morning-open-days">(.*?)</div>', html, re.S)
    assert days and f'href="/days/{DAY_BEFORE}/close"' in days.group(1)
    assert "2 · la plus ancienne : 16 octobre 2026" in text_of(days.group(1))
    set_day_status(env, "closed")
    days = re.search(r'id="morning-open-days">(.*?)</div>', env.manager_a().get("/").text, re.S)
    assert days and 'href="/days"' in days.group(1) and ">0<" in days.group(1)


# --- the service, on a session --------------------------------------------------------------------


@pytest.fixture
def w(session: Session) -> FlagWorld:
    return FlagWorld(session)


def test_flags_waiting_and_days_not_closed_are_counted_for_the_agency_only(w: FlagWorld) -> None:
    w.upload()
    w.run(D20)  # nothing sold: every issued ticket of the report is an open flag
    waiting = [f for f in w.all_flags(D20) if f.status in ("open", "answered")]
    assert waiting
    found = morning_summary.morning_summary(w.db, w.manager, D21)
    assert found is not None
    assert found.waiting.flags_waiting == len(waiting)
    assert (found.waiting.open_days, found.waiting.oldest_open) == (1, D20)
    assert found.waiting.client_overdue is None and found.waiting.partner_overdue is None
    w.set_status(waiting[0].id, "resolved")
    again = morning_summary.morning_summary(w.db, w.accountant, D21)
    assert again is not None and again.waiting.flags_waiting == len(waiting) - 1
    assert morning_summary.morning_summary(w.db, w.staff, D21) is None
    tenancy.rebind_tenant(w.db, w.other_agency_id)
    other = morning_summary.morning_summary(w.db, w.other_manager, D21)
    assert other is not None
    assert (other.waiting.flags_waiting, other.waiting.open_days, other.has_sales) == (0, 0, False)


@pytest.mark.parametrize(("role", "target"), [("manager", "report"), ("accountant", "sales")])
def test_a_database_error_leaves_the_home_page_without_the_block(
    w: FlagWorld,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    role: str,
    target: str,
) -> None:
    """A statement the database refuses: no block, the transaction rolled back, the session still
    bound to the agency and usable; logged by the error's type and the agency's id only."""
    w.upload()
    w.run(D20)  # committed: a report day the rollback must not lose

    def failing(db: Session, *args: Any, **kw: Any) -> Any:
        db.execute(text("SELECT nothing FROM no_such_table_morning"))
        raise AssertionError("unreachable")  # pragma: no cover

    if target == "report":
        monkeypatch.setattr(sales_report, "build_report", failing)
    else:
        monkeypatch.setattr(sales, "sales_for_days_for", failing)
    actor = w.manager if role == "manager" else w.accountant
    bound = tenancy.bound_tenant(w.db)
    with caplog.at_level(logging.ERROR):
        assert morning_summary.morning_summary(w.db, actor, D21) is None
    assert tenancy.bound_tenant(w.db) == bound == w.agency_id
    assert w.db.scalar(select(func.count(ReportDay.id))) == 1  # the session works
    [record] = [x for x in caplog.records if x.getMessage() == "morning summary failed"]
    assert record.error in {"OperationalError", "ProgrammingError"}  # type: ignore[attr-defined]  # SQLite, Postgres
    assert record.agency_id == w.agency_id  # type: ignore[attr-defined]
    assert "no_such_table" not in caplog.text


def test_the_home_page_still_opens_when_the_block_fails(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    sell_yesterday(env)

    def failing(db: Session, *args: Any, **kw: Any) -> Any:
        db.execute(text("SELECT nothing FROM no_such_table_morning"))
        raise AssertionError("unreachable")  # pragma: no cover

    monkeypatch.setattr(sales_report, "build_report", failing)
    r = env.manager_a().get("/")
    assert r.status_code == 200 and "Tableau de bord" in r.text
    assert 'id="morning-summary"' not in r.text and fr(77777) not in r.text


# --- the cost of the block ------------------------------------------------------------------------


def _grow(env: Env) -> None:
    c = env.manager_a()
    for n in range(6):
        enter(c, tk(f"39700000{n:02d}", "1000"), staff_sign=f"00{n}0XX", day=YESTERDAY, pb="1200")
        enter(c, tk(f"39800000{n:02d}", "900"), staff_sign=SIGN, day=DAY_BEFORE, pb="1000")
    for day in ("2026-10-10", "2026-10-11", "2026-10-12"):
        enter(c, tk(f"399{day[-2:]}00000", "800"), staff_sign=SIGN, day=day, pb="900")


# The manager's « Aujourd'hui » reads today's sales (one statement); the accountant's comes with
# the sales of yesterday and the day before, in the same statement.
@pytest.mark.parametrize(("role", "added"), [("manager", 7), ("accountant", 2), ("staff", 0)])
def test_the_block_adds_a_fixed_number_of_statements(
    env: Env, monkeypatch: pytest.MonkeyPatch, role: str, added: int
) -> None:
    sell_yesterday(env)

    def client() -> TestClient:
        if role == "manager":
            return env.manager_a()
        return accountant(env) if role == "accountant" else env.staff_a()

    c = client()
    with_block = len(statements(env, c, "/"))
    _grow(env)
    assert len(statements(env, c, "/")) == with_block  # whatever the amount of data
    with monkeypatch.context() as m:
        m.setattr(morning_summary, "morning_summary", lambda *a, **k: None)
        without = len(statements(env, c, "/"))
    assert with_block - without <= added, (with_block, without)
    if role != "manager":  # the report reads fewer than its eight when there is nothing to read
        assert with_block - without == added, (with_block, without)

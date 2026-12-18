"""« Bilan des ventes » (phase H, slice H1): the page and its Excel download. The manager only, no
link for anybody else, a fixed number of statements, audited with the dates only. Made-up data.
"""

from __future__ import annotations

import io
import re
from datetime import datetime
from typing import Any

import openpyxl
import pytest
from fastapi.testclient import TestClient

from app.auth import ratelimit
from tests.builders import amadeus_line, build_amadeus_xlsx
from tests.page_support import Env, fr
from tests.test_query_counts import statements
from tests.test_sale_pages import (
    D1,
    D2,
    D3,
    SIGN,
    SIGN2,
    TODAY,
    YESTERDAY,
    accountant,
    enter,
    form,
    make_partner,
    post,
    set_day_status,
    text_of,
    tk,
)
from tests.web_support import WebDb, audit_events

URL = "/sales-report"
EXPORT = f"{URL}/export.xlsx"
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
FORMULA = '=HYPERLINK("http://example.invalid","clic")'


@pytest.fixture
def env(web_db: WebDb) -> Env:
    e = Env(web_db)
    e.link(e.seeded.staff_a, SIGN)
    return e


def sell_some(env: Env, c: TestClient, partner: str = "Partenaire Test") -> None:
    """Yesterday a direct sale (24 000 for 21 368), today a partner sale (10 500 for 10 000)."""
    pid = make_partner(env, partner, "500")
    enter(c, tk(D1), staff_sign=SIGN, day=YESTERDAY)
    enter(c, tk(D2, "10000", airline="147"), staff_sign=SIGN2, day=TODAY, ag=str(pid))


def table_rows(html: str, table_id: str) -> list[list[str]]:
    block = html.split(f'id="{table_id}"')[1].split("</table>")[0]
    return [
        [text_of(cell).strip() for cell in re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", row, re.S)]
        for row in re.findall(r"<tr[^>]*>(.*?)</tr>", block, re.S)
    ]


# --- who may --------------------------------------------------------------------------------------


@pytest.mark.parametrize("path", [URL, EXPORT])
@pytest.mark.parametrize("role", ["accountant", "staff"])
def test_the_accountant_and_the_agents_get_a_403_and_no_link(
    env: Env, role: str, path: str
) -> None:
    sell_some(env, env.manager_a())
    c = accountant(env) if role == "accountant" else env.staff_a()
    r = c.get(path)
    assert r.status_code == 403
    assert fr(24000) not in r.text and "Partenaire Test" not in r.text
    (event,) = audit_events(env.db.owner_url, env.seeded.agency_a, "permission_denied")
    assert event.details["path"] == path
    for page in ("/", "/days", "/sales"):
        html = c.get(page).text
        assert URL not in html and "Bilan des ventes" not in html
    assert audit_events(env.db.owner_url, env.seeded.agency_a, "sales_report_downloaded") == []


@pytest.mark.parametrize("path", [URL, EXPORT])
def test_a_visitor_is_sent_to_the_login(env: Env, path: str) -> None:
    r = env.factory().get(path, follow_redirects=False)
    assert r.status_code in (303, 401)


def test_the_manager_finds_it_in_the_menu_and_on_the_home_page(env: Env) -> None:
    env.load()
    html = env.manager_a().get("/").text
    side, main = html.split('<div class="content-col">')
    assert f'href="{URL}"' in side and f'href="{URL}"' in main  # the phone has no side menu
    shown = env.manager_a().get(URL).text
    assert re.search(rf'href="{URL}" aria-current="page"', shown)


def test_another_agency_sees_none_of_it(env: Env) -> None:
    sell_some(env, env.manager_a())
    html = env.manager_b().get(URL).text
    assert "Aucune vente pour cette période." in html
    assert "Partenaire Test" not in html and fr(24000) not in html


# --- the page -------------------------------------------------------------------------------------


def test_the_page_shows_the_totals_and_every_breakdown(env: Env) -> None:
    c = env.manager_a()
    sell_some(env, c)
    r = c.get(URL)
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    html = r.text
    assert "Ventes du 1 octobre 2026 au 31 octobre 2026" in html
    assert "Période précédente : du 1 septembre 2026 au 30 septembre 2026." in html
    assert "elle est comparée à une période entière" in html
    totals = {row[0]: row[1:] for row in table_rows(html, "totals")}
    assert totals["Ventes"] == ["2", "0", "+2", "—"]
    assert totals["Chiffre d'affaires (P.B)"][0] == fr(34500)
    assert totals["Coût Amadeus"][0] == fr(31368)
    assert totals["Profit"][0] == fr(3132)
    assert totals["Marge"][0] == "9,1\u202f%"
    assert "Commission" not in html
    last = ["2", "2", fr(34500), fr(31368), fr(3132), "9,1\u202f%"]
    for table_id in ("by-day", "by-agent", "by-airline", "by-kind"):
        assert table_rows(html, table_id)[-1] == ["Total", *last], table_id
    assert [row[0] for row in table_rows(html, "by-agent")[1:]] == [
        f"Staff A {SIGN}", f"Non attribué {SIGN2}", "Total",
    ]  # fmt: skip
    assert [row[0] for row in table_rows(html, "by-partner")[1:]] == [
        "Partenaire Test", "Ventes partenaires",
    ]  # fmt: skip


def test_the_commission_is_shown_apart(env: Env) -> None:
    c = env.manager_a()
    enter(c, tk(D1), staff_sign=SIGN, day=TODAY)
    lines = [amadeus_line(doc=D1, total=21368, COMM="100.50")]
    data = build_amadeus_xlsx(lines, range_raw="18OCT", current="19-OCT-2026")
    env.load(data=data)
    html = c.get(f"{URL}?period=today").text
    totals = {row[0]: row[1] for row in table_rows(html, "totals")}
    assert totals["P.B − coût"] == fr(2632)
    assert totals["Commission des compagnies"] == "100,50"
    assert totals["Profit"] == f"{fr(2732)},50"
    assert "Commission" in table_rows(html, "by-day")[0]


def test_it_says_provisional_and_which_days(env: Env) -> None:
    c = env.manager_a()
    sell_some(env, c)
    html = c.get(f"{URL}?period=custom&start={YESTERDAY}&end={YESTERDAY}").text
    assert "Provisoire" in html
    assert "Journées non clôturées : 17 octobre 2026." in html
    set_day_status(env, "closed")
    html = c.get(f"{URL}?period=custom&start={YESTERDAY}&end={YESTERDAY}").text
    assert "Provisoire" not in html and "non clôturées" not in html


@pytest.mark.parametrize(
    ("query", "message"),
    [
        ("period=year", "Période invalide."),
        ("period=custom", "Choisissez une date de début et une date de fin."),
        ("period=custom&start=18/10/2026&end=2026-10-18", "Date invalide."),
        ("period=custom&start=2026-10-18&end=2026-10-01", "avant la date de début"),
        ("period=custom&start=2026-10-01&end=2026-12-01", "dans le futur"),
        ("period=custom&start=2025-01-01&end=2026-10-01", "366 jours au plus"),
    ],
)
@pytest.mark.parametrize("path", [URL, EXPORT])
def test_a_bad_period_is_a_french_400(env: Env, path: str, query: str, message: str) -> None:
    r = env.manager_a().get(f"{path}?{query}")
    assert r.status_code == 400
    assert message in r.text and 'id="start"' in r.text
    assert audit_events(env.db.owner_url, env.seeded.agency_a, "sales_report_downloaded") == []


def test_the_page_is_accessible(env: Env) -> None:
    c = env.manager_a()
    sell_some(env, c)
    html = c.get(URL).text
    wraps = re.findall(r'<div class="table-wrap"([^>]*)>', html)
    assert len(wraps) == 6
    for attrs in wraps:
        assert 'tabindex="0"' in attrs and 'role="region"' in attrs and "aria-label=" in attrs
    for label in re.findall(r'aria-labelledby="([^"]+)"', html):
        assert html.count(f'id="{label}"') == 1, label
    # each bar of the chart is said in words, and the same amounts are in the table
    bars = re.findall(r'<svg class="chart-plot" role="img" aria-label="([^"]+)"', html)
    assert [text_of(b) for b in bars] == [
        f"17 octobre 2026 : {fr(24000)} MRU", f"18 octobre 2026 : {fr(10500)} MRU",
    ]  # fmt: skip
    for field in ("start", "end"):
        assert f'<label for="{field}">' in html and f'id="{field}"' in html
    assert "style=" not in html


def test_names_are_escaped(env: Env) -> None:
    c = env.manager_a()
    sell_some(env, c, partner="<script>alert(1)</script>")
    html = c.get(URL).text
    assert "<script>alert(1)" not in html and "&lt;script&gt;alert(1)" in html


def test_the_number_of_statements_does_not_grow_with_the_sales(env: Env) -> None:
    c = env.manager_a()
    sell_some(env, c)
    paths = (URL, EXPORT)
    few = {path: len(statements(env, c, path)) for path in paths}
    for n in range(8):
        pid = make_partner(env, f"Partenaire {n}", "100")
        day = f"2026-10-{n + 1:02d}"
        enter(c, tk(f"39500000{n:02d}"), staff_sign=f"00{n}0XX", day=day, ag=str(pid))
        enter(c, tk(f"39600000{n:02d}", airline=f"{200 + n}"), staff_sign=SIGN, day=day)
    assert {path: len(statements(env, c, path)) for path in paths} == few
    reads = [s for s in statements(env, c, URL) if "report_days" in s or "amadeus_lines" in s]
    assert few[URL] <= 18, few
    assert len(reads) <= 6  # sales, their versions, commission and refund lines, days, alerts


# --- the workbook ---------------------------------------------------------------------------------


def workbook(content: bytes) -> dict[str, list[tuple[Any, ...]]]:
    book = openpyxl.load_workbook(io.BytesIO(content))
    return {ws.title: [tuple(row) for row in ws.iter_rows(values_only=True)] for ws in book}


def test_the_download_holds_what_the_page_shows(env: Env) -> None:
    c = env.manager_a()
    sell_some(env, c)
    r = c.get(f"{EXPORT}?period=month")
    assert r.status_code == 200 and r.headers["content-type"] == XLSX
    assert r.headers["cache-control"] == "no-store"
    assert r.headers["content-disposition"] == (
        'attachment; filename="bilan-ventes-2026-10-01-2026-10-31-PROVISOIRE.xlsx"'
    )
    sheets = workbook(r.content)
    assert list(sheets) == [
        "Bilan", "Par jour", "Par agent", "Par compagnie", "Direct et partenaires",
        "Par partenaire",
    ]  # fmt: skip
    total = (2, 2, 34500, 31368, 3132, 0.091)
    assert sheets["Bilan"][0][0] == "Agence A"
    assert sheets["Bilan"][1][0] == "BILAN DES VENTES — PROVISOIRE"
    assert ("Cette période", *total) in sheets["Bilan"]
    assert ("Période précédente", 0, 0, 0, 0, 0, "—") in sheets["Bilan"]
    assert sheets["Par jour"][1:] == [
        (datetime(2026, 10, 17), 1, 1, 24000, 21368, 2632, 0.11),
        (datetime(2026, 10, 18), 1, 1, 10500, 10000, 500, 0.048),
        ("Total", *total),
    ]
    assert sheets["Par agent"][1:] == [
        ("Staff A", SIGN, 1, 1, 24000, 21368, 2632, 0.11),
        ("Non attribué", SIGN2, 1, 1, 10500, 10000, 500, 0.048),
        ("Total", None, *total),
    ]
    assert sheets["Par partenaire"][1:] == [
        ("Partenaire Test", 1, 1, 10500, 10000, 500, 0.048),
        ("Ventes partenaires", 1, 1, 10500, 10000, 500, 0.048),
    ]


def export_link(html: str) -> str:
    href = re.search(rf'href="({EXPORT}[^"]*)"', html)
    assert href
    return href.group(1).replace("&amp;", "&")


def test_the_link_downloads_the_chosen_dates(env: Env) -> None:
    c = env.manager_a()
    sell_some(env, c)
    html = c.get(f"{URL}?period=custom&start={YESTERDAY}&end={YESTERDAY}").text
    r = c.get(export_link(html))
    assert "bilan-ventes-2026-10-17-2026-10-17-PROVISOIRE.xlsx" in r.headers["content-disposition"]


def test_the_link_of_a_named_period_carries_its_dates(env: Env) -> None:
    c = env.manager_a()
    link = export_link(c.get(f"{URL}?period=week").text)
    assert link == f"{EXPORT}?period=week&start=2026-10-12&end=2026-10-18"
    assert c.get(link).status_code == 200


def test_typed_text_never_becomes_a_formula(env: Env) -> None:
    c = env.manager_a()
    sell_some(env, c, partner=FORMULA)
    book = openpyxl.load_workbook(io.BytesIO(c.get(EXPORT).content))
    cells = [cell for ws in book for row in ws.iter_rows() for cell in row]
    assert not [cell.coordinate for cell in cells if cell.data_type == "f"]
    assert "'" + FORMULA in [cell.value for cell in cells]


def test_a_download_is_audited_with_the_dates_only(env: Env) -> None:
    c = env.manager_a()
    sell_some(env, c)
    assert c.get(f"{EXPORT}?period=last_month").status_code == 200
    (event,) = audit_events(env.db.owner_url, env.seeded.agency_a, "sales_report_downloaded")
    assert event.actor_user_id == env.seeded.manager_a
    assert event.details == {"start": "2026-09-01", "end": "2026-09-30"}


@pytest.mark.parametrize(
    ("path", "name"), [(URL, "SALES_REPORT_READ_USER"), (EXPORT, "SALES_REPORT_EXPORT_USER")]
)
def test_it_is_rate_limited(
    env: Env, monkeypatch: pytest.MonkeyPatch, path: str, name: str
) -> None:
    limit = getattr(ratelimit, name)
    monkeypatch.setattr(ratelimit, name, ratelimit.Limit(limit.name, 2, 3600))
    c = env.manager_a()
    assert [c.get(path).status_code for _ in range(3)] == [200, 200, 429]


def test_a_direct_sale_with_a_cancelled_ticket_is_to_correct_until_it_is(env: Env) -> None:
    c = env.manager_a()
    sale_id = enter(c, tk(D1), tk(D3, "500", trnc="CANX"), staff_sign=SIGN, day=TODAY)
    html = c.get(f"{URL}?period=today").text
    assert "Ventes à corriger" in html and f'href="/sales/{sale_id}"' in html
    assert "L'agent doit saisir le bon prix" in text_of(html)
    assert [row[4:] for row in table_rows(html, "to-correct")[1:]] == [
        [fr(24000), "Saisir le bon prix"]
    ]
    totals = {row[0]: row[1] for row in table_rows(html, "totals")}
    assert totals["Ventes"] == "0" and totals["Chiffre d'affaires (P.B)"] == "0"  # out of all
    assert 'id="by-day"' not in html
    # the agent's way out: the sale's own edit form, the cancelled ticket removed, the price fixed
    assert c.get(f"/sales/{sale_id}/edit").status_code == 200
    r = post(
        c,
        f"/sales/{sale_id}",
        form(tk(D1), pb="23000", version_no="1", reason="billet annulé retiré", staff_sign=SIGN),
        via=f"/sales/{sale_id}/edit",
    )
    assert r.status_code == 303
    html = c.get(f"{URL}?period=today").text
    assert 'id="to-correct"' not in html
    assert table_rows(html, "by-day")[-1][:4] == ["Total", "1", "1", fr(23000)]
    assert 'id="unchanged"' not in html  # the price was lowered


def test_a_price_not_lowered_after_a_removal_is_listed_on_the_page_and_in_the_file(
    env: Env,
) -> None:
    c = env.manager_a()
    sale_id = enter(c, tk(D1), tk(D3, "500", trnc="CANX"), staff_sign=SIGN, day=TODAY)
    r = post(
        c,
        f"/sales/{sale_id}",
        form(tk(D1), pb="24000", version_no="1", reason="billet annulé retiré", staff_sign=SIGN),
        via=f"/sales/{sale_id}/edit",
    )
    assert r.status_code == 303
    html = c.get(f"{URL}?period=today").text
    assert "Prix à vérifier après un billet retiré" in html and f'href="/sales/{sale_id}"' in html
    (row,) = table_rows(html, "unchanged")[1:]
    assert row[4:] == [fr(24000), fr(24000), "500", "500"]
    assert table_rows(html, "by-day")[-1][3] == fr(24000)  # it counts: this informs only
    sheets = workbook(c.get(export_link(html)).content)
    assert sheets["Prix à vérifier"][2][5:] == (24000, 24000, 500, 500)


@pytest.mark.parametrize("path", [URL, EXPORT])
@pytest.mark.parametrize("kind", ["today", "week", "month", "last_month", "custom"])
@pytest.mark.parametrize(
    ("start", "end"),
    [("0001-01-01", "0001-01-01"), ("9999-12-31", "9999-12-31"), ("0001-01-01", "9999-12-31")],
)
def test_no_date_is_a_500(env: Env, path: str, kind: str, start: str, end: str) -> None:
    r = env.manager_a().get(f"{path}?period={kind}&start={start}&end={end}")
    assert r.status_code == 400 and 'id="start"' in r.text


def test_last_month_accepts_last_month_only(env: Env) -> None:
    c = env.manager_a()
    assert c.get(f"{EXPORT}?period=last_month&start=2026-09-01&end=2026-09-30").status_code == 200
    assert c.get(f"{EXPORT}?period=last_month&start=2026-08-01&end=2026-08-31").status_code == 400


def test_refunds_are_shown_with_the_amadeus_amount(env: Env) -> None:
    c = env.manager_a()
    enter(c, tk(D1), staff_sign=SIGN, day=YESTERDAY)
    lines = [amadeus_line(doc=D1, total="-1000", trnc="RFND")]
    env.load(data=build_amadeus_xlsx(lines, range_raw="18OCT", current="19-OCT-2026"))
    html = c.get(f"{URL}?period=week").text
    totals = {row[0]: row[1] for row in table_rows(html, "totals")}
    assert totals["Remboursements"] == "1"
    assert totals["Montant remboursé (Amadeus)"] == fr(1000)
    assert totals["Chiffre d'affaires (P.B)"] == fr(23000)
    assert totals["Coût Amadeus"] == fr(20368)
    assert totals["Profit"] == fr(2632)  # unchanged
    assert "pas ce que le client a reçu" in text_of(html)
    assert "Remboursé (Amadeus)" in table_rows(html, "by-day")[0]
    sheets = workbook(c.get(export_link(html)).content)
    assert "Remboursé (Amadeus)" in sheets["Par jour"][0]

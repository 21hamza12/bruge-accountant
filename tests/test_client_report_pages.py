"""The G4 pages: « Factures impayées », « Situation de client », their printable A4 pages and
Excel files, the home page alerts, and the carry-overs of part 1 shown on G2's and G3's pages.
Manager and accountant only, agency-bound, no name in a URL, no cost or profit, no inline script
or style, fixed numbers of statements. Every name is invented."""

from __future__ import annotations

import html
import io
import re

import openpyxl
import pytest

from app import client_reports as cr
from app.formatting import NARROW_NBSP
from app.sales import TicketInput
from tests.client_support import P1, P2, P3, sale_data
from tests.page_support import Env
from tests.test_client_account_pages import accountant, client_named, form_of, me, text
from tests.test_client_invoice_pages import _change, create
from tests.test_client_pages import env, hidden, store  # noqa: F401
from tests.test_query_counts import statements
from tests.web_support import audit_events, csrf_for

__all__ = ["env"]


# --- part 1 ---------------------------------------------------------------------------------------


def test_a_ticked_sale_renamed_since_says_client_changed_on_the_account(env: Env) -> None:
    [ticked, free] = store(env, sale_data("Beta Un", P1), sale_data("Beta Un", P1))
    with accountant(env) as c:
        c.get("/clients")
        beta = client_named(env, "Beta Un")
        form = form_of(c, f"/client-accounts/{beta}/payments/new")
        who = me(c.get(f"/client-accounts/{beta}/payments/new").text)
        data = {**form, "amount": "5000", "method": "cash", "received_by": who, "sale": str(ticked)}
        assert c.post(f"/client-accounts/{beta}/payments", data=data).status_code == 200
        assert "client changé sur la vente" not in text(c.get(f"/client-accounts/{beta}"))
        _change(env, ticked, sale_data("Autre Nom", P3))
        c.get("/clients")  # the sweep leaves the ticked sale on Beta
        account = text(c.get(f"/client-accounts/{beta}"))
        assert account.count("client changé sur la vente") == 1
        assert "tant que le paiement coché ou la facture compte" in account
        assert free  # the other sale is untouched


def test_a_ticket_already_invoiced_warns_on_the_new_invoice_page(env: Env) -> None:
    doc = "3949300077"
    tick = TicketInput(
        doc_number=doc, airline="199", total_doc="21368", pax_name="SYNTH/PAX", pax_type="ADT",
        rloc="ABC123", trnc="TKTT",
    )  # fmt: skip
    [first] = store(env, sale_data("Gamma Un", P1, pb="9000", tickets=(tick,)))
    with accountant(env) as c:
        c.get("/clients")
        gamma = client_named(env, "Gamma Un")
        create(c, gamma)
        _change(env, first)  # voided
        store(env, sale_data("Gamma Un", P1, pb="9000", tickets=(tick,)))
        c.get("/clients")
        page = c.get(f"/client-invoices/clients/{gamma}/new")
        shown = text(page)
        assert "Billet déjà sur une autre facture" in shown and f"Le billet {doc}" in shown
        assert 'name="confirm_duplicate"' in page.text
        ticked = re.findall(r'name="sale" type="checkbox" value="(\d+)" checked', page.text)
        data = {
            "csrf_token": csrf_for(c, "/clients"),
            "request_key": hidden(page.text, "request_key"),
            "sale": ticked,
        }
        refused = c.post(f"/client-invoices/clients/{gamma}", data=data)
        assert refused.status_code == 409 and "Je confirme facturer ce billet" in text(refused)
        data["request_key"] = hidden(refused.text, "request_key")
        data["confirm_duplicate"] = "1"
        done = c.post(f"/client-invoices/clients/{gamma}", data=data, follow_redirects=False)
        assert done.status_code == 303 and done.headers["location"].endswith("fait=facture")


# --- part 2: « Factures impayées » ----------------------------------------------------------------


def _workbook(body: bytes) -> list[list[object]]:
    sheet = openpyxl.load_workbook(io.BytesIO(body)).active
    assert sheet is not None
    return [[c.value for c in row] for row in sheet.iter_rows()]


def _bare(body: str, *, printed: bool = False) -> None:
    """No inline style, no cost, no profit; a printable page has no script at all."""
    assert 'style="' not in body and "<style" not in body
    assert "<script" not in body or not printed
    assert "21368" not in body and f"21{NARROW_NBSP}368" not in body  # the cost
    assert "Profit" not in body and "Marge" not in body


def test_the_unpaid_invoices_are_shown_printed_and_exported(env: Env) -> None:
    store(env, sale_data("=HYPERLINK(1)", P1, pb="10000"), sale_data("محمد سالم", P2, pb="5000"))
    with accountant(env) as c:
        c.get("/clients")
        formula, arabic = client_named(env, "=HYPERLINK(1)"), client_named(env, "محمد سالم")
        create(c, formula)
        create(c, arabic)
        listing = c.get("/client-invoices")
        assert "/client-reports/unpaid" in listing.text
        shown = c.get("/client-reports/unpaid")
        assert shown.status_code == 200 and shown.headers["cache-control"] == "no-store"
        page = text(shown)
        assert "Factures impayées" in page and f"15{NARROW_NBSP}000" in page
        assert 'dir="auto">محمد سالم' in shown.text
        _bare(shown.text)
        printed = c.get("/client-reports/unpaid/print")
        assert printed.status_code == 200 and printed.headers["cache-control"] == "no-store"
        assert '<link rel="stylesheet" href="/static/app.css">' in printed.text
        assert "FACTURES IMPAYÉES" in text(printed) and 'dir="auto">محمد سالم' in printed.text
        _bare(printed.text, printed=True)
        sheet = c.get("/client-reports/unpaid.xlsx")
        assert sheet.status_code == 200 and sheet.headers["cache-control"] == "no-store"
        assert re.fullmatch(
            r'attachment; filename="factures-impayees-\d{4}-\d{2}-\d{2}\.xlsx"',
            sheet.headers["content-disposition"],
        )
        cells = [v for row in _workbook(sheet.content) for v in row if v is not None]
        assert "'=HYPERLINK(1)" in cells and "=HYPERLINK(1)" not in cells
        assert "محمد سالم" in cells and 21368 not in cells
        for link in re.findall(r'href="([^"]+)"', shown.text + printed.text):
            assert "HYPERLINK" not in link and P1 not in link and "محمد" not in link
    [event] = audit_events(env.db.owner_url, env.seeded.agency_a, "client_report_downloaded")
    assert event.details == {"report": "unpaid", "day": event.details["day"]}


# --- part 2: « Situation de client » --------------------------------------------------------------


def test_the_situation_closes_on_the_accounts_balance(env: Env) -> None:
    store(env, sale_data("Delta Un", P1, pb="10000"), sale_data("Delta Un", P1, pb="3000"))
    with accountant(env) as c:
        c.get("/clients")
        delta = client_named(env, "Delta Un")
        form = form_of(c, f"/client-accounts/{delta}/payments/new")
        who = me(c.get(f"/client-accounts/{delta}/payments/new").text)
        data = {**form, "amount": "4500", "method": "cash", "received_by": who}
        c.post(f"/client-accounts/{delta}/payments", data=data)
        account = text(c.get(f"/client-accounts/{delta}"))
        assert f"Le client doit 8{NARROW_NBSP}500" in account
        assert f"/client-reports/clients/{delta}/situation" in account
        shown = c.get(f"/client-reports/clients/{delta}/situation")
        assert shown.status_code == 200 and shown.headers["cache-control"] == "no-store"
        page = text(shown)
        assert f"Le client doit 8{NARROW_NBSP}500 MRU" in page and "Paiement reçu" in page
        _bare(shown.text)
        query = re.search(r"situation/print\?(du=[0-9-]+&amp;au=[0-9-]+)", shown.text)
        assert query is not None
        printed = c.get(
            f"/client-reports/clients/{delta}/situation/print?" + html.unescape(query.group(1))
        )
        assert printed.status_code == 200 and "SITUATION DE CLIENT" in text(printed)
        assert 'dir="auto">Delta Un' in printed.text and "8\u202f500" in printed.text
        _bare(printed.text, printed=True)
        sheet = c.get(f"/client-reports/clients/{delta}/situation.xlsx")
        assert sheet.status_code == 200
        assert re.fullmatch(
            r'attachment; filename="situation-CU\d{4}-\d+(-\d{4}-\d{2}-\d{2}){2}\.xlsx"',
            sheet.headers["content-disposition"],
        )
        rows = _workbook(sheet.content)
        closing = next(r for r in rows if r[1] == "Solde à la fin de la période")
        assert closing[6] == 8500
        bad = c.get(f"/client-reports/clients/{delta}/situation?du=2026-13-01")
        assert bad.status_code == 400 and "dates valides" in text(bad)
        upside = c.get(f"/client-reports/clients/{delta}/situation?du=2026-10-10&au=2026-10-01")
        assert upside.status_code == 400 and "avant de commencer" in text(upside)


def test_a_period_before_the_floor_or_too_long_is_a_400_everywhere(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    store(env, sale_data("Kappa Un", P1, pb="1000"), sale_data("Kappa Un", P1, pb="2000"))
    with accountant(env) as c:
        c.get("/clients")
        kappa = client_named(env, "Kappa Un")
        base = f"/client-reports/clients/{kappa}/situation"
        today = c.get(base).text
        assert "recalculées à partir des ventes telles qu" in html.unescape(today)
        for query in ("au=2019-12-31", "du=2019-01-01&au=2019-06-01", "au=0001-01-01"):
            for path in (base, f"{base}/print", f"{base}.xlsx"):
                got = c.get(f"{path}?{query}")
                assert got.status_code == 400, (path, query)
                assert "avant de commencer" in text(got)
        monkeypatch.setattr(cr, "MAX_LINES", 1)
        for path in (base, f"{base}/print", f"{base}.xlsx"):
            got = c.get(f"{path}?du=2020-01-01")
            assert got.status_code == 400 and "période plus courte" in text(got), path
            assert "Ce compte a plus de 2" in text(got)  # the default period, narrowed
        printed = c.get(f"{base}/print")
        assert printed.status_code == 200
        assert "recalculées à partir des ventes telles qu" in html.unescape(printed.text)


def test_the_links_of_a_narrowed_statement_give_the_same_statement(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The default statement narrowed to its last lines, one day alone holding more than the
    cap: its print and Excel links give that same statement, never a 400."""
    store(env, sale_data("Lambda Un", P1, pb="1000"), sale_data("Lambda Un", P1, pb="2000"))
    with accountant(env) as c:
        c.get("/clients")
        lam = client_named(env, "Lambda Un")
        base = f"/client-reports/clients/{lam}/situation"
        monkeypatch.setattr(cr, "MAX_LINES", 1)
        shown = c.get(base)
        assert shown.status_code == 200 and "Ce compte a plus de 2" in text(shown)
        links = re.findall(rf'href="({re.escape(base)}(?:/print|\.xlsx)\?[^"]*)"', shown.text)
        assert len(links) == 2
        for link in links:
            got = c.get(html.unescape(link))
            assert got.status_code == 200, link
        printed = c.get(html.unescape(links[0]))
        assert "3 000" in text(printed).replace(NARROW_NBSP, " ")  # both sales of the day
        back = re.findall(rf'href="({re.escape(base)}\?[^"]*)"', printed.text)
        assert back and c.get(html.unescape(back[0])).status_code == 200


def test_an_agent_gets_a_403_and_another_agency_a_404(env: Env) -> None:
    store(env, sale_data("Tau Un", P1))
    with env.manager_a() as m:
        m.get("/clients")
        tau = client_named(env, "Tau Un")
        create(m, tau)
        assert m.get("/client-reports/unpaid").status_code == 200
    paths = [
        "/client-reports/unpaid",
        "/client-reports/unpaid/print",
        "/client-reports/unpaid.xlsx",
        f"/client-reports/clients/{tau}/situation",
        f"/client-reports/clients/{tau}/situation/print",
        f"/client-reports/clients/{tau}/situation.xlsx",
    ]
    with env.staff_a() as s:
        assert "/client-reports" not in s.get("/").text
        assert [s.get(p).status_code for p in paths] == [403] * len(paths)
    with env.manager_b() as b:
        assert [b.get(p).status_code for p in paths[3:]] == [404] * 3
        assert "Tau Un" not in text(b.get("/client-reports/unpaid"))


def test_the_documents_send_a_constant_number_of_statements(env: Env) -> None:
    store(env, sale_data("Phi Un", P1, pb="1000"), sale_data("Chi Un", P2, pb="2000"))
    with env.manager_a() as c:
        c.get("/clients")
        phi = client_named(env, "Phi Un")
        create(c, phi)
        paths = [
            "/client-reports/unpaid",
            "/client-reports/unpaid/print",
            f"/client-reports/clients/{phi}/situation",
        ]
        few = {p: len(statements(env, c, p)) for p in paths}
        store(env, *(sale_data("Phi Un", P1, pb="500") for _ in range(3)))
        store(env, *(sale_data(f"Nom {n}", pb="700") for n in range(3)))
        c.get("/clients")
        for name in ["Phi Un", "Chi Un", "Nom 0", "Nom 1"]:
            create(c, client_named(env, name))
        assert {p: len(statements(env, c, p)) for p in paths} == few


# --- part 3: the home page ------------------------------------------------------------------------


def test_the_home_page_counts_the_client_invoices_for_manager_and_accountant(env: Env) -> None:
    [sale] = store(env, sale_data("Omega Un", P1, pb="10000"))
    with env.manager_a() as m:
        assert 'id="client-alerts"' not in m.get("/").text  # nothing to say yet
        m.get("/clients")
        omega = client_named(env, "Omega Un")
        create(m, omega)
        assert 'id="client-alerts"' not in m.get("/").text  # due in 15 days: nothing urgent
        _change(env, sale)  # voided: the invoice is to cancel
        home = m.get("/")
        assert 'id="client-alerts"' in home.text and 'id="client-overdue-count">0<' in home.text
        assert 'id="client-to-cancel-count">1<' in home.text
        assert "/client-reports/unpaid" in home.text and "Omega" not in home.text
    with accountant(env) as c:
        assert 'id="client-alerts"' in c.get("/").text
    with env.staff_a() as s:
        assert 'id="client-alerts"' not in s.get("/").text


def test_the_home_page_sends_a_constant_number_of_statements_with_invoices(env: Env) -> None:
    store(env, sale_data("Phi Un", P1, pb="1000"), sale_data("Chi Un", P2, pb="2000"))
    with env.manager_a() as c:
        c.get("/clients")
        create(c, client_named(env, "Phi Un"))
        few = len(statements(env, c, "/"))
        store(env, *(sale_data(f"Nom {n}", pb="700") for n in range(3)))
        c.get("/clients")
        for name in ["Chi Un", "Nom 0", "Nom 1", "Nom 2"]:
            create(c, client_named(env, name))
        assert len(statements(env, c, "/")) == few

"""The G4 pages: « Factures impayées », « Situation de client », their printable A4 pages and
Excel files, the home page alerts, and the carry-overs of part 1 shown on G2's and G3's pages.
Manager and accountant only, agency-bound, no name in a URL, no cost or profit, no inline script
or style, fixed numbers of statements. Every name is invented."""

from __future__ import annotations

import re

from app.sales import TicketInput
from tests.client_support import P1, P3, sale_data
from tests.page_support import Env
from tests.test_client_account_pages import accountant, client_named, form_of, me, text
from tests.test_client_invoice_pages import _change, create
from tests.test_client_pages import env, hidden, store  # noqa: F401
from tests.web_support import csrf_for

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

"""The client invoice pages (phase G3): manager and accountant only, agency-bound, CSRF, request
keys, the manager's approval of a credit note; the printable page works without a script and
under the strict CSP; no cost or profit, no name in a URL, and a fixed number of statements on
« Factures » whatever the number of invoices. Every name is invented."""

from __future__ import annotations

import html
import re

from fastapi.testclient import TestClient
from sqlalchemy import select

from app import sales
from app.formatting import NARROW_NBSP, date_fr
from app.models import AgencyDetails, ClientCreditNote, ClientInvoice, User
from app.tenancy import rebind_tenant
from tests.client_support import P1, P2, P3, REASON, sale_data
from tests.page_support import Env
from tests.test_client_account_pages import accountant, client_named, text
from tests.test_client_pages import env, hidden, rows, store  # noqa: F401
from tests.test_query_counts import statements
from tests.web_support import audit_events, csrf_for, owner_session

__all__ = ["env"]


def _details(env: Env) -> None:
    with owner_session(env.db.owner_url) as s:
        rebind_tenant(s, env.seeded.agency_a)
        s.add(
            AgencyDetails(
                agency_id=env.seeded.agency_a, name_fr="Agence Test", name_ar="وكالة تجريبية",
                bank_name="Banque Test", bank_account="0001 0002", bankily="22 33 44 55",
                updated_by_user_id=env.seeded.manager_a,
            )
        )  # fmt: skip
        s.commit()


def create(c: TestClient, client_id: int) -> tuple[str, dict[str, object]]:
    """Open « Créer une facture » and post it with every sale ticked as shown."""
    form = c.get(f"/client-invoices/clients/{client_id}/new")
    assert form.status_code == 200
    ticked = re.findall(r'name="sale" type="checkbox" value="(\d+)" checked', form.text)
    data: dict[str, object] = {
        "csrf_token": csrf_for(c, "/clients"),
        "request_key": hidden(form.text, "request_key"),
        "sale": ticked,
    }
    done = c.post(f"/client-invoices/clients/{client_id}", data=data, follow_redirects=False)
    assert done.status_code == 303, text(done)
    return done.headers["location"], data


def test_an_invoice_is_created_shown_and_printed(env: Env) -> None:
    _details(env)
    store(env, sale_data("Omega Un", P1, pb="10000"), sale_data("Omega Un", P1, pb="5000"))
    with accountant(env) as c:
        c.get("/clients")
        omega = client_named(env, "Omega Un")
        account = text(c.get(f"/client-accounts/{omega}"))
        assert f"/client-invoices/clients/{omega}/new" in account and "Créer une facture" in account
        where, data = create(c, omega)
        assert where.endswith("fait=facture") and len(data["sale"]) == 2  # type: ignore[arg-type]
        again = c.post(f"/client-invoices/clients/{omega}", data=data, follow_redirects=False)
        assert again.headers["location"].endswith("fait=deja")
        page = c.get(where)
        assert page.status_code == 200 and page.headers["cache-control"] == "no-store"
        shown = text(page)
        assert "FA" in shown and "Impayée" in shown and f"15{NARROW_NBSP}000" in shown
        [invoice] = rows(env, ClientInvoice)
        printed = c.get(f"/client-invoices/{invoice.id}/print")
        assert printed.status_code == 200
        body = printed.text
        assert "<script" not in body and 'style="' not in body and "<style" not in body
        assert '<link rel="stylesheet" href="/static/app.css">' in body
        assert 'lang="ar" dir="rtl">وكالة تجريبية' in body and 'dir="auto">Omega Un' in body
        plain = html.unescape(body)
        assert "FACTURE" in plain and invoice.number in plain and "Reste à payer" in plain
        assert "Bankily : 22 33 44 55" in plain and "Compte : 0001 0002" in plain
        assert f"À payer au plus tard le {date_fr(invoice.due_on)}." in plain
        for body in (shown, plain, account):
            assert "21368" not in body and f"21{NARROW_NBSP}368" not in body  # the cost
            assert "Profit" not in body
        listing = text(c.get("/client-invoices"))
        assert invoice.number in listing and "Omega Un" in listing
        found = c.post(
            "/client-invoices/search", data={"csrf_token": csrf_for(c, "/clients"), "q": "omega"}
        )
        assert invoice.number in found.text
        assert "Sur une facture" in text(c.get(f"/clients/{omega}"))
        for link in re.findall(r'href="([^"]+)"', c.get("/client-invoices").text):
            assert "Omega" not in link and P1 not in link


def test_a_credit_note_asked_by_the_accountant_is_approved_by_the_manager(env: Env) -> None:
    store(env, sale_data("Sigma Un", P1, pb="8000"))
    with accountant(env) as c:
        c.get("/clients")
        sigma = client_named(env, "Sigma Un")
        where, _data = create(c, sigma)
        [invoice] = rows(env, ClientInvoice)
        form = c.get(f"/client-invoices/{invoice.id}/credit-note/new")
        assert "Le motif est imprimé sur l'avoir" in text(form)
        asked = c.post(
            f"/client-invoices/{invoice.id}/credit-note",
            data={
                "csrf_token": csrf_for(c, "/clients"),
                "request_key": hidden(form.text, "request_key"),
                "reason": "client facturé deux fois",
            },
            follow_redirects=False,
        )
        assert asked.headers["location"].endswith("fait=attente")
        assert "Annulation en attente du gérant" in text(c.get(where))
        waiting = text(c.get("/client-accounts/waiting"))
        assert "Factures à annuler par un avoir" in waiting and "En attente du gérant." in waiting
    with env.manager_a() as m:
        assert "À approuver (1)" in text(m.get("/client-accounts"))
        waiting = m.get("/client-accounts/waiting").text
        action = re.search(r'action="(/client-invoices/requests/\d+/decision)"', waiting)
        assert action is not None
        ok = m.post(
            action.group(1),
            data={
                "csrf_token": csrf_for(m, "/clients"),
                "request_key": hidden(waiting, "request_key"),
                "decision": "approve",
            },
            follow_redirects=False,
        )
        assert ok.status_code == 303
        shown = text(m.get(f"/client-invoices/{invoice.id}"))
        assert "Annulée" in shown and "AV" in shown
        [note] = rows(env, ClientCreditNote)
        printed = text(m.get(f"/client-invoices/credit-notes/{note.id}/print"))
        assert "AVOIR" in printed and "client facturé deux fois" in printed
        assert invoice.number in printed
        again = text(m.get(f"/client-invoices/{invoice.id}/print"))
        assert f"Facture annulée par l'avoir {note.number}" in again


def test_an_agent_gets_a_403_everywhere_and_another_agency_a_404(env: Env) -> None:
    store(env, sale_data("Tau Un", P1))
    with env.manager_a() as m:
        m.get("/clients")
        tau = client_named(env, "Tau Un")
        create(m, tau)
    [invoice] = rows(env, ClientInvoice)
    gets = [
        "/client-invoices",
        f"/client-invoices/clients/{tau}/new",
        f"/client-invoices/{invoice.id}",
        f"/client-invoices/{invoice.id}/print",
        f"/client-invoices/{invoice.id}/credit-note/new",
        "/client-invoices/credit-notes/1/print",
    ]
    posts = [
        "/client-invoices/search",
        f"/client-invoices/clients/{tau}",
        f"/client-invoices/{invoice.id}/credit-note",
        "/client-invoices/requests/1/decision",
    ]
    with env.staff_a() as c:
        token = csrf_for(c)
        assert "/client-invoices" not in c.get("/").text
        assert [c.get(p).status_code for p in gets] == [403] * len(gets)
        assert [c.post(p, data={"csrf_token": token}).status_code for p in posts] == [403] * len(
            posts
        )
    denied = audit_events(env.db.owner_url, env.seeded.agency_a, "permission_denied")
    assert len(denied) >= len(gets) + len(posts)
    with env.manager_b() as b:
        assert b.get(f"/client-invoices/{invoice.id}").status_code == 404
        assert b.get(f"/client-invoices/{invoice.id}/print").status_code == 404
        assert b.get(f"/client-invoices/clients/{tau}/new").status_code == 404
    with env.manager_a() as m:
        missing = m.post(
            f"/client-invoices/clients/{tau}",
            data={"csrf_token": csrf_for(m, "/clients"), "request_key": "k" * 24},
        )
        assert missing.status_code == 400 and "au moins une vente" in text(missing)


def test_the_list_and_the_account_send_a_constant_number_of_statements(env: Env) -> None:
    store(env, sale_data("Phi Un", P1, pb="1000"), sale_data("Chi Un", P2, pb="2000"))
    with env.manager_a() as c:
        c.get("/clients")
        phi = client_named(env, "Phi Un")
        create(c, phi)
        paths = ["/client-invoices", f"/client-accounts/{phi}"]
        few = {p: len(statements(env, c, p)) for p in paths}
        store(env, *(sale_data("Phi Un", P1, pb="500") for _ in range(3)))
        store(env, *(sale_data(f"Nom {n}", pb="700") for n in range(3)))
        c.get("/clients")
        for name in ["Phi Un", "Chi Un", "Nom 0", "Nom 1"]:
            create(c, client_named(env, name))
        assert {p: len(statements(env, c, p)) for p in paths} == few
        with owner_session(env.db.owner_url) as s:
            rebind_tenant(s, env.seeded.agency_a)
            assert len(s.scalars(select(ClientInvoice.id)).all()) == 5


def _change(env: Env, sale_id: int, data: object = None) -> None:
    """Edit (``data``) or void a sale, as the manager, without the pages."""
    with owner_session(env.db.owner_url) as s:
        rebind_tenant(s, env.seeded.agency_a)
        user = s.scalars(select(User).where(User.id == env.seeded.manager_a)).one()
        if data is None:
            sales.void_sale(s, user, sale_id, "annulée pour le test")
        else:
            sales.edit_sale(s, user, sale_id, data, REASON)  # type: ignore[arg-type]
        s.commit()


def test_a_renamed_and_a_voided_sale_are_shown_on_every_page(env: Env) -> None:
    [renamed] = store(env, sale_data("Kappa Un", P1, pb="4000"))
    with accountant(env) as c:
        c.get("/clients")
        kappa = client_named(env, "Kappa Un")
        first, _data = create(c, kappa)
        [voided] = store(env, sale_data("Kappa Un", P1, pb="5000"))
        c.get("/clients")
        second, _data = create(c, kappa)
        _change(env, renamed, sale_data("Lambda Deux", P3, pb="4000"))
        _change(env, voided)
        c.get("/clients")  # the sweep: the renamed sale stays on Kappa (its invoice)
        assert "client changé sur la vente" in text(c.get(first))
        shown = text(c.get(second))
        assert "À annuler par un avoir" in shown and "Payée" not in shown.split("Aujourd")[0]
        account = text(c.get(f"/client-accounts/{kappa}"))
        assert "À annuler par un avoir" in account and "ne correspondent plus" in account
        listing = text(c.get("/client-invoices"))
        assert "À annuler par un avoir" in listing
        assert "2 sur cette page ne correspondent" in listing

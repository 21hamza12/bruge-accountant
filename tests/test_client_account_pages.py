"""The client account pages (phase G2): manager and accountant only, agency-bound, CSRF,
request keys, the manager's approval; no cost or profit, no name in a URL, and a fixed number of
statements on the list whatever the number of clients."""

from __future__ import annotations

import html
import re
from dataclasses import replace
from datetime import datetime, timedelta

from fastapi.testclient import TestClient
from sqlalchemy import select

from app import clients, sales
from app.formatting import NARROW_NBSP
from app.models import ROLE_ACCOUNTANT, Client, ClientPayment, User
from app.sales import SaleInput
from app.tenancy import rebind_tenant
from tests.client_support import P1, P2, sale_data
from tests.page_support import Env
from tests.test_client_pages import ACCOUNTANT_PHONE, env, hidden, rows, store  # noqa: F401
from tests.test_query_counts import statements
from tests.web_support import PASSWORD_S, T0, add_user, audit_events, csrf_for, owner_session

__all__ = ["env"]


def accountant(env: Env) -> TestClient:
    add_user(env.db.owner_url, env.seeded.agency_a, ACCOUNTANT_PHONE, role=ROLE_ACCOUNTANT)
    return env.as_user(ACCOUNTANT_PHONE, PASSWORD_S)


def client_named(env: Env, name: str) -> int:
    return int(next(c.id for c in rows(env, Client) if c.name == name))


def form_of(c: TestClient, path: str) -> dict[str, str]:
    page = c.get(path)
    assert page.status_code == 200
    return {"csrf_token": csrf_for(c, path), "request_key": hidden(page.text, "request_key")}


def me(page: str) -> str:
    """The person selected in « Reçu par »: the one recording."""
    found = re.search(r'<option value="(\d+)" selected', page)
    assert found is not None
    return found.group(1)


def text(response: object) -> str:
    return html.unescape(getattr(response, "text", ""))


def test_the_account_shows_what_is_owed_and_a_payment_is_recorded_once(env: Env) -> None:
    store(env, sale_data("Alpha Un", P1), sale_data("Alpha Un", P1, payment_method="cash"))
    with accountant(env) as c:
        listing = c.get("/client-accounts")
        assert listing.status_code == 200 and listing.headers["cache-control"] == "no-store"
        alpha = client_named(env, "Alpha Un")
        assert f'href="/client-accounts/{alpha}"' in listing.text
        page = text(c.get(f"/client-accounts/{alpha}"))
        assert f"Le client doit 24{NARROW_NBSP}000" in page
        form = form_of(c, f"/client-accounts/{alpha}/payments/new")
        data = {**form, "amount": "10 000", "method": "cash", "received_by": ""}
        refused = c.post(f"/client-accounts/{alpha}/payments", data=data)
        assert refused.status_code == 400  # nobody received it
        data["received_by"] = me(c.get(f"/client-accounts/{alpha}/payments/new").text)
        done = c.post(f"/client-accounts/{alpha}/payments", data=data, follow_redirects=False)
        assert done.status_code == 303 and done.headers["location"].endswith("fait=paiement")
        twice = c.post(f"/client-accounts/{alpha}/payments", data=data, follow_redirects=False)
        assert twice.headers["location"].endswith("fait=deja")
        page = text(c.get(f"/client-accounts/{alpha}"))
        assert "RG" in page and f"Le client doit 14{NARROW_NBSP}000" in page
        for body in (page, listing.text):
            assert "21368" not in body and f"21{NARROW_NBSP}368" not in body  # the cost
            assert "Profit" not in body and 'style="' not in body and "<script>" not in body
    assert len(rows(env, ClientPayment)) == 1


def test_a_ticked_sale_shows_on_the_client_page_and_the_tick_can_be_withdrawn(env: Env) -> None:
    [first, _second] = store(env, sale_data("Beta Un", P1), sale_data("Beta Un", P1))
    store(env, sale_data("Gamma Un", P2))
    with accountant(env) as c:
        c.get("/clients")
        beta = client_named(env, "Beta Un")
        form = form_of(c, f"/client-accounts/{beta}/payments/new")
        who = me(c.get(f"/client-accounts/{beta}/payments/new").text)
        data = {**form, "amount": "5000", "method": "cash", "received_by": who, "sale": str(first)}
        assert c.post(f"/client-accounts/{beta}/payments", data=data).status_code == 200
        detail = text(c.get(f"/clients/{beta}"))
        assert "Payée par RG" in detail and "Retirer ce choix sur le compte" in detail
        attach = c.get(f"/clients/sales/{first}/attach").text
        version = hidden(attach, "version")
        gamma = client_named(env, "Gamma Un")
        moved = c.post(
            f"/clients/sales/{first}/attach",
            data={
                "csrf_token": csrf_for(c, "/clients"),
                "client_id": str(gamma),
                "version": version,
                "from_client": str(beta),
            },
        )
        assert moved.status_code == 409 and "Retirer ce choix" in text(moved)
        account = c.get(f"/client-accounts/{beta}").text
        path = re.search(
            r'action="(/client-accounts/\d+/payments/\d+/choices/\d+/withdraw)"', account
        )
        assert path is not None
        out = c.post(
            path.group(1),
            data={
                "csrf_token": csrf_for(c, "/clients"),
                "request_key": hidden(account, "request_key"),
            },
            follow_redirects=False,
        )
        assert out.status_code == 303 and out.headers["location"].endswith("fait=retire")
        assert "Payée par RG" not in text(c.get(f"/clients/{beta}"))


def test_an_accountants_refund_waits_for_the_manager(env: Env) -> None:
    store(env, sale_data("Delta Un", P1, pb="1000"))
    with accountant(env) as c:
        c.get("/clients")
        delta = client_named(env, "Delta Un")
        who = me(c.get(f"/client-accounts/{delta}/payments/new").text)
        pay = {
            **form_of(c, f"/client-accounts/{delta}/payments/new"),
            "amount": "3000",
            "method": "cash",
            "received_by": who,
        }
        c.post(f"/client-accounts/{delta}/payments", data=pay)
        assert "Crédit du client : 2" in text(c.get(f"/client-accounts/{delta}"))
        back = {
            **form_of(c, f"/client-accounts/{delta}/refunds/new"),
            "amount": "2000",
            "method": "cash",
            "reason": "billet annulé",
            "sale": "",
        }
        done = c.post(f"/client-accounts/{delta}/refunds", data=back, follow_redirects=False)
        assert done.headers["location"].endswith("fait=attente")
        waiting = text(c.get("/client-accounts/waiting"))
        assert "En attente du gérant." in waiting and "Approuver" not in waiting
    with env.manager_a() as m:
        waiting = m.get("/client-accounts/waiting").text
        action = re.search(r'action="(/client-accounts/refunds/\d+/decision)"', waiting)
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
        assert "Compte soldé" in text(m.get(f"/client-accounts/{delta}"))


def test_an_agent_gets_a_403_everywhere_and_another_agency_a_404(env: Env) -> None:
    store(env, sale_data("Epsilon", P1))
    with env.manager_a() as m:
        m.get("/clients")
    eps = client_named(env, "Epsilon")
    gets = [
        "/client-accounts",
        "/client-accounts/unnamed",
        "/client-accounts/waiting",
        f"/client-accounts/{eps}",
        f"/client-accounts/{eps}/payments/new",
        f"/client-accounts/{eps}/refunds/new",
    ]
    posts = [
        "/client-accounts/search",
        f"/client-accounts/{eps}/payments",
        f"/client-accounts/{eps}/refunds",
        "/client-accounts/refunds/1/decision",
    ]
    with env.staff_a() as c:
        token = csrf_for(c)
        assert "/client-accounts" not in c.get("/").text
        assert [c.get(p).status_code for p in gets] == [403] * len(gets)
        assert [c.post(p, data={"csrf_token": token}).status_code for p in posts] == [403] * len(
            posts
        )
    denied = audit_events(env.db.owner_url, env.seeded.agency_a, "permission_denied")
    assert len(denied) == len(gets) + len(posts)
    with env.manager_b() as b:
        assert b.get(f"/client-accounts/{eps}").status_code == 404
        assert b.get(f"/client-accounts/{eps}/payments/new").status_code == 404


def test_the_search_is_a_post_and_the_list_sends_a_constant_number_of_statements(env: Env) -> None:
    store(env, sale_data("Zeta Un", P1), sale_data(None))
    with env.manager_a() as c:
        c.get("/clients")
        found = c.post(
            "/client-accounts/search", data={"csrf_token": csrf_for(c, "/clients"), "q": "zeta"}
        )
        assert found.status_code == 200 and "Zeta Un" in found.text
        zeta = client_named(env, "Zeta Un")
        paths = ["/client-accounts", f"/client-accounts/{zeta}", "/client-accounts/unnamed"]
        few = {p: len(statements(env, c, p)) for p in paths}
        store(
            env,
            *(sale_data(f"Nom {n}") for n in range(8)),
            *(sale_data("Zeta Un", P1) for _ in range(4)),
        )
        c.get("/clients")
        assert {p: len(statements(env, c, p)) for p in paths} == few
        assert "Nom 7" in c.get("/client-accounts").text
        for link in re.findall(r'href="([^"]+)"', c.get("/client-accounts").text):
            assert "Nom" not in link and "Zeta" not in link


def _edit(env: Env, sale_id: int, data: SaleInput, at: datetime = T0) -> None:
    with owner_session(env.db.owner_url) as s:
        rebind_tenant(s, env.seeded.agency_a)
        user = s.scalars(select(User).where(User.id == env.seeded.manager_a)).one()
        sales.edit_sale(s, user, sale_id, data, "corrigé pour le test", now=at)
        s.commit()


def test_the_pages_warn_before_money_is_given_back_twice_or_moves(env: Env) -> None:
    [paid, owing] = store(
        env, sale_data("Kappa Un", P1, pb="10000"), sale_data("Kappa Un", P1, pb="5000")
    )
    with env.manager_a() as m:
        m.get("/clients")
        kappa = client_named(env, "Kappa Un")
        who = me(m.get(f"/client-accounts/{kappa}/payments/new").text)
        pay = {
            **form_of(m, f"/client-accounts/{kappa}/payments/new"),
            "amount": "12000", "method": "cash", "received_by": who, "sale": str(paid),
        }  # fmt: skip
        assert m.post(f"/client-accounts/{kappa}/payments", data=pay).status_code == 200
        # 2 000 went to the other sale: moving it changes two accounts
        assert "de paiements sont déjà sur cette vente" in text(
            m.get(f"/clients/sales/{owing}/attach")
        )
        assert "change les deux comptes" in text(m.get(f"/clients/{kappa}"))
        # the paid credit sale switched to cash: still a credit sale, its payment stays on it
        _edit(env, paid, sale_data("Kappa Un", P1, pb="10000", payment_method="cash"))
        account = text(m.get(f"/client-accounts/{kappa}"))
        assert "Dite payée au comptoir : enregistrez le paiement reçu" in account
        assert f"Le client doit 3{NARROW_NBSP}000" in account
        assert "1 vente dite payée au comptoir" in text(m.get("/client-accounts"))
        form = m.get(f"/client-accounts/{kappa}/refunds/new").text
        assert f'<option value="{paid}"' not in form and 'name="confirm_moved"' not in form
        pay = {**form_of(m, f"/client-accounts/{kappa}/payments/new"), "amount": "5000",
               "method": "cash", "received_by": who}  # fmt: skip
        assert m.post(f"/client-accounts/{kappa}/payments", data=pay).status_code == 200
        back = {
            **form_of(m, f"/client-accounts/{kappa}/refunds/new"),
            "amount": "2000", "method": "cash", "reason": "trop payé", "sale": "",
        }  # fmt: skip
        ok = m.post(f"/client-accounts/{kappa}/refunds", data=back, follow_redirects=False)
        assert ok.status_code == 303 and ok.headers["location"].endswith("fait=rembourse")
        account = m.get(f"/client-accounts/{kappa}").text
        cancels = re.findall(r'href="(/client-accounts/\d+/payments/\d+/cancel)"', account)
        cancel = text(m.get(cancels[0]))  # the newest payment first
        assert f"le client devra 2{NARROW_NBSP}000 MRU" in cancel


def test_the_refund_form_and_the_approvals_show_the_price_history(env: Env) -> None:
    [sale, voided] = store(
        env,
        sale_data("Lambda Un", P1, pb="1000", payment_method="cash"),
        sale_data("Lambda Un", P1, pb="700", payment_method="cash"),
    )
    with accountant(env) as c:
        c.get("/clients")
        lam = client_named(env, "Lambda Un")
        # the next day: 650, corrected to 600 the same day (a typo: it does not count)
        next_day = T0 + timedelta(days=1)
        _edit(env, sale, sale_data("Lambda Un", P1, pb="650", payment_method="cash"), next_day)
        _edit(env, sale, sale_data("Lambda Un", P1, pb="600", payment_method="cash"), next_day)
        with owner_session(env.db.owner_url) as s:
            rebind_tenant(s, env.seeded.agency_a)
            user = s.scalars(select(User).where(User.id == env.seeded.manager_a)).one()
            sales.void_sale(s, user, voided, "annulée pour le test", now=T0)
            s.commit()
        account = text(c.get(f"/client-accounts/{lam}"))
        assert "Ventes annulées payées au comptoir" in account
        assert f"/client-accounts/{lam}/refunds/new?vente={voided}" in account
        form = c.get(f"/client-accounts/{lam}/refunds/new?vente={voided}")
        assert f'<option value="{voided}" selected>' in form.text
        shown = text(form)
        assert "Historique des prix" in shown
        assert f"P.B 1{NARROW_NBSP}000 MRU, Espèces" in shown and "P.B 600 MRU, Espèces" in shown
        marked = '<span class="pill pill-neutral">corrigé le même jour : ne compte pas</span>'
        assert f"P.B 650 MRU, Espèces {marked}" in shown
        assert shown.count("corrigé le même jour : ne compte pas") == 1
        # the version the void wrote is a cancellation, not a typo: the 700 of that day stands
        void = "vente annulée : ne réduit pas ce que la journée a reçu"
        assert f'P.B 700 MRU, Espèces <span class="pill pill-neutral">{void}</span>' in shown
        assert shown.count(void) == 1
        assert "peut encore être rendu : 400" in shown
        assert 'name="beyond_limit"' not in form.text  # the manager's alone
        back = {
            **form_of(c, f"/client-accounts/{lam}/refunds/new"),
            "amount": "400", "method": "cash", "reason": "billet annulé", "sale": str(sale),
        }  # fmt: skip
        done = c.post(f"/client-accounts/{lam}/refunds", data=back, follow_redirects=False)
        assert done.headers["location"].endswith("fait=attente")
    with env.manager_a() as m:
        assert 'name="beyond_limit"' in m.get(f"/client-accounts/{lam}/refunds/new").text
        waiting = text(m.get("/client-accounts/waiting"))
        assert "Historique des prix de la vente" in waiting
        assert f"P.B 1{NARROW_NBSP}000 MRU, Espèces" in waiting


def test_the_account_shows_a_price_raised_after_a_refund_and_cash_given_back_elsewhere(
    env: Env,
) -> None:
    [sale] = store(env, sale_data("Mu Un", P1, pb="1000", payment_method="cash"))
    store(env, sale_data("Nu Un", P2, pb="200"))
    with env.manager_a() as m:
        m.get("/clients")
        mu, nu = client_named(env, "Mu Un"), client_named(env, "Nu Un")
        _edit(env, sale, sale_data("Mu Un", P1, pb="600", payment_method="cash"), T0 + timedelta(1))
        back = {
            **form_of(m, f"/client-accounts/{mu}/refunds/new"),
            "amount": "400", "method": "cash", "reason": "billet annulé", "sale": str(sale),
        }  # fmt: skip
        done = m.post(f"/client-accounts/{mu}/refunds", data=back, follow_redirects=False)
        assert done.headers["location"].endswith("fait=rembourse")
        _edit(
            env, sale, sale_data("Mu Un", P1, pb="1000", payment_method="cash"), T0 + timedelta(2)
        )
        flag = "prix remonté après un remboursement : vérifiez que la différence a été encaissée"
        assert flag in text(m.get(f"/client-accounts/{mu}"))
        assert "1 prix remonté après un remboursement" in text(m.get("/client-accounts"))
        with owner_session(env.db.owner_url) as s:
            rebind_tenant(s, env.seeded.agency_a)
            user = s.scalars(select(User).where(User.id == env.seeded.manager_a)).one()
            link = clients.client_sales(s, user, mu).rows[0]
            clients.attach_sale(
                s, user, sale, nu, seen_version=link.version_no, seen_client=mu, now=T0
            )
            s.commit()
        page = m.get(f"/client-accounts/{nu}").text
        assert f'href="/client-accounts/{mu}"' in page
        assert "rendu quand la vente était sur un autre client" in html.unescape(page)


def test_the_price_history_marks_a_price_corrected_with_its_cancellation(env: Env) -> None:
    ticket = sale_data("Xi Un", P1).tickets[0]
    [sale] = store(env, sale_data("Xi Un", P1, pb="1000", payment_method="cash", tickets=(ticket,)))
    with env.manager_a() as m:
        m.get("/clients")
        xi = client_named(env, "Xi Un")
        cancelled = replace(ticket, trnc="CANX")
        _edit(
            env, sale, sale_data("Xi Un", P1, pb="600", payment_method="cash", tickets=(cancelled,))
        )
        form = text(m.get(f"/client-accounts/{xi}/refunds/new"))
        assert "prix corrigé avec l'annulation : au-delà de 600 MRU" in form
        assert "peut encore être rendu : 600" in form

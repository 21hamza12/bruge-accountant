"""The opening balance pages (phase G6, decision 32): on the client's account, manager and
accountant only, agency-bound, CSRF, request keys, the manager's approval, cancellation with a
reason, a hostile note escaped; shown on « Situation de client », « Factures impayées » and the
reminder. Every name is invented."""

from __future__ import annotations

import html
import re

from fastapi.testclient import TestClient
from httpx2 import Response

from app.formatting import NARROW_NBSP
from app.models import ClientOpeningBalance, ClientOpeningBalanceDecision
from tests.client_support import P1, P2, sale_data
from tests.page_support import Env
from tests.test_client_account_pages import accountant, client_named, text
from tests.test_client_pages import env, rows, store  # noqa: F401
from tests.web_support import audit_events, csrf_for

__all__ = ["env"]

HOSTILE = '<script>alert(1)</script>"><img src=x onerror=alert(2)>'


def _opening_key(page: str) -> str:
    form = re.search(r'action="/client-accounts/\d+/opening">(.*?)</form>', page, re.S)
    assert form is not None, "no opening form on the page"
    found = re.search(r'name="request_key" value="([^"]*)"', form.group(1))
    assert found is not None
    return found.group(1)


def enter(c: TestClient, client_id: int, **fields: str) -> Response:
    page = c.get(f"/client-accounts/{client_id}")
    assert page.status_code == 200
    data = {
        "csrf_token": csrf_for(c, "/clients"),
        "request_key": _opening_key(page.text),
        "amount": "45 000",
        "as_of": "2026-01-01",
        **fields,
    }
    return c.post(f"/client-accounts/{client_id}/opening", data=data, follow_redirects=False)


def _money(amount: str) -> str:
    return amount.replace(" ", NARROW_NBSP)


def test_the_accountant_enters_it_the_manager_approves_it(env: Env) -> None:
    store(env, sale_data("Omega Un", P1, pb="10000"))
    with accountant(env) as c:
        c.get("/clients")
        omega = client_named(env, "Omega Un")
        page = text(c.get(f"/client-accounts/{omega}"))
        assert "Solde d'ouverture" in page and "Enregistrer le solde d'ouverture" in page
        done = enter(c, omega, note=HOSTILE)
        assert done.status_code == 303 and done.headers["location"].endswith("fait=ouv_attente")
        shown = c.get(f"/client-accounts/{omega}")
        assert "<script>alert(1)" not in shown.text and "onerror=alert(2)>" not in shown.text
        assert "en attente du gérant" in text(shown)
        assert "Enregistrer le solde d'ouverture" not in text(shown)  # one live per client
        assert "Approuver" not in text(shown)  # the accountant does not decide
        assert f"Le client doit {_money('10 000')}" in text(shown)  # counts for nothing yet
        waiting = text(c.get("/client-accounts/waiting"))
        assert "Soldes d'ouverture à approuver" in waiting and "En attente du gérant." in waiting
    [opening] = rows(env, ClientOpeningBalance)
    assert opening.needs_approval and opening.note is not None
    with env.manager_a() as m:
        assert "À approuver (1)" in text(m.get("/client-accounts"))
        home = text(m.get("/"))
        assert "En attente du gérant" in home
        waiting = m.get("/client-accounts/waiting").text
        action = f"/client-accounts/{omega}/opening/{opening.id}/decision"
        assert action in waiting
        ok = m.post(
            action,
            data={
                "csrf_token": csrf_for(m, "/clients"), "request_key": "k" * 24,
                "decision": "approve", "back": "waiting",
            },
            follow_redirects=False,
        )  # fmt: skip
        assert ok.status_code == 303 and ok.headers["location"].endswith("waiting?fait=decide")
        account = text(m.get(f"/client-accounts/{omega}"))
        assert f"Le client doit {_money('55 000')}" in account and "compte dans le solde" in account
        situation = text(m.get(f"/client-reports/clients/{omega}/situation"))
        assert "Solde d'ouverture au 1 janvier 2026" in situation
        printed = m.get(f"/client-reports/clients/{omega}/situation/print").text
        assert "Solde d'ouverture au 1 janvier 2026" in text_of(printed)
        assert "onerror" not in printed  # the note stays on the screen
        assert m.get(f"/client-reports/clients/{omega}/situation.xlsx").status_code == 200
        unpaid = text(m.get("/client-reports/unpaid"))
        assert "Soldes d'ouverture (hors factures)" in unpaid and "Omega Un" in unpaid
        assert "Soldes d'ouverture" in text(m.get("/client-reports/unpaid/print"))
        assert m.get("/client-reports/unpaid.xlsx").status_code == 200
        reminder = text(m.get(f"/client-reports/clients/{omega}/reminder"))
        assert f"Dont le solde d'ouverture : {_money('45 000')}" in reminder
        cancel = m.post(
            f"/client-accounts/{omega}/opening/{opening.id}/cancel",
            data={
                "csrf_token": csrf_for(m, "/clients"), "request_key": "k" * 24,
                "reason": "saisi par erreur",
            },
            follow_redirects=False,
        )  # fmt: skip
        assert cancel.status_code == 303 and cancel.headers["location"].endswith("ouv_annule")
        account = text(m.get(f"/client-accounts/{omega}"))
        assert f"Le client doit {_money('10 000')}" in account and "annulé par le gérant" in account
        assert "Enregistrer le solde d'ouverture" in account  # a new one may be entered


def text_of(body: str) -> str:
    return html.unescape(body)


def test_errors_come_back_on_the_page_and_a_double_submit_writes_one(env: Env) -> None:
    store(env, sale_data("Sigma Un", P1, pb="8000"))
    with env.manager_a() as m:
        m.get("/clients")
        sigma = client_named(env, "Sigma Un")
        bad = enter(m, sigma, amount="abc")
        assert bad.status_code == 400 and "error-box" in bad.text
        future = enter(m, sigma, as_of="2099-01-01")
        assert future.status_code == 400 and "futur" in text(future)
        page = m.get(f"/client-accounts/{sigma}")
        data = {
            "csrf_token": csrf_for(m, "/clients"), "request_key": _opening_key(page.text),
            "amount": "1 500", "as_of": "2026-01-01",
        }  # fmt: skip
        first = m.post(f"/client-accounts/{sigma}/opening", data=data, follow_redirects=False)
        second = m.post(f"/client-accounts/{sigma}/opening", data=data, follow_redirects=False)
        assert first.headers["location"].endswith("fait=ouverture")
        assert second.headers["location"].endswith("fait=deja")
        assert len(rows(env, ClientOpeningBalance)) == 1
        no_csrf = m.post(
            f"/client-accounts/{sigma}/opening",
            data={**data, "csrf_token": "", "request_key": "z" * 24},
            follow_redirects=False,
        )
        assert no_csrf.status_code == 403
        assert len(rows(env, ClientOpeningBalance)) == 1


def test_an_agent_gets_403_and_another_agency_404(env: Env) -> None:
    store(env, sale_data("Tau Un", P1), sale_data("Rho Un", P2))
    with accountant(env) as c:
        c.get("/clients")
        tau, rho = client_named(env, "Tau Un"), client_named(env, "Rho Un")
        enter(c, tau)
    [opening] = rows(env, ClientOpeningBalance)
    posts = [
        f"/client-accounts/{tau}/opening",
        f"/client-accounts/{tau}/opening/{opening.id}/decision",
        f"/client-accounts/{tau}/opening/{opening.id}/cancel",
    ]
    with env.staff_a() as s:
        token = csrf_for(s)
        assert [s.post(p, data={"csrf_token": token}).status_code for p in posts] == [403] * 3
    assert audit_events(env.db.owner_url, env.seeded.agency_a, "permission_denied")
    form = {"request_key": "k" * 24, "decision": "approve", "amount": "100", "as_of": "2026-01-01"}
    with env.manager_b() as b:
        token = csrf_for(b, "/clients")
        for p in posts:
            assert b.post(p, data={**form, "csrf_token": token}).status_code == 404, p
    with env.manager_a() as m:
        token = csrf_for(m, "/clients")
        wrong = m.post(  # an opening balance of another client of the agency
            f"/client-accounts/{rho}/opening/{opening.id}/decision",
            data={**form, "csrf_token": token},
        )
        assert wrong.status_code == 404
        assert (
            m.post(
                f"/client-accounts/{tau}/opening/999999/cancel",
                data={**form, "csrf_token": token, "reason": "motif valable"},
            ).status_code
            == 404
        )
    assert rows(env, ClientOpeningBalanceDecision) == []

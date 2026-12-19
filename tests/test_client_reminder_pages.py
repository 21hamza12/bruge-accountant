"""The G5 pages: a prepared reminder for one client (decision 8), on screen with a text to copy,
and as a printable A4 letter. Manager and accountant only, agency-bound, nothing sent by the
application, no name in a URL, no cost or profit, no inline script or style, a fixed number of
statements. Every name is invented."""

from __future__ import annotations

import re

from sqlalchemy import select

from app import clients
from app.formatting import NARROW_NBSP
from app.models import User
from app.tenancy import rebind_tenant
from tests.client_support import NOW, P1, P2, sale_data
from tests.page_support import Env
from tests.test_client_account_pages import accountant, client_named, text
from tests.test_client_invoice_pages import _change, create
from tests.test_client_pages import env, store  # noqa: F401
from tests.test_client_report_pages import _bare
from tests.test_query_counts import statements
from tests.web_support import owner_session

__all__ = ["env"]


def _plain(value: str) -> str:
    return value.replace(NARROW_NBSP, " ")


def test_a_reminder_is_shown_with_a_text_to_copy_and_printed(env: Env) -> None:
    store(env, sale_data("محمد سالم", P1, pb="10000"), sale_data("محمد سالم", P1, pb="5000"))
    with accountant(env) as c:
        c.get("/clients")
        cid = client_named(env, "محمد سالم")
        create(c, cid)
        unpaid = c.get("/client-reports/unpaid").text
        assert f"/client-reports/clients/{cid}/reminder" in unpaid
        assert f"/client-reports/clients/{cid}/reminder" in c.get(f"/client-accounts/{cid}").text
        shown = c.get(f"/client-reports/clients/{cid}/reminder")
        assert shown.status_code == 200 and shown.headers["cache-control"] == "no-store"
        page = _plain(text(shown))
        assert "Relance" in page and "15 000 MRU" in page
        assert "L'application n'envoie rien" in page
        assert 'dir="auto">محمد سالم' in shown.text
        assert re.search(r"<textarea[^>]*readonly", shown.text)
        assert "Objet : relance de factures impayées" in shown.text
        assert 'method="post"' not in shown.text.split('id="reminder-title"')[1]  # sends nothing
        _bare(shown.text)
        printed = c.get(f"/client-reports/clients/{cid}/reminder/print")
        assert printed.status_code == 200 and printed.headers["cache-control"] == "no-store"
        assert '<link rel="stylesheet" href="/static/app.css">' in printed.text
        assert "RELANCE" in text(printed) and 'dir="auto">محمد سالم' in printed.text
        assert "15 000" in _plain(text(printed))
        _bare(printed.text, printed=True)
        for link in re.findall(r'href="([^"]+)"', shown.text + printed.text):
            assert "محمد" not in link and P1 not in link


def test_a_client_with_nothing_to_remind_gets_an_empty_state(env: Env) -> None:
    [sale] = store(env, sale_data("Rho Un", P1, pb="3000"))
    with accountant(env) as c:
        c.get("/clients")
        cid = client_named(env, "Rho Un")
        shown = c.get(f"/client-reports/clients/{cid}/reminder")
        assert shown.status_code == 200
        assert "Rien à relancer" in text(shown) and "<textarea" not in shown.text
        # nothing invoiced yet, the sale is owed all the same: said whatever the state
        assert "3 000 MRU du compte ne sont pas dans la relance" in _plain(text(shown))
        printed = c.get(f"/client-reports/clients/{cid}/reminder/print")
        assert printed.status_code == 200 and "Rien à relancer" in text(printed)
        assert "Bonjour" not in text(printed)
        create(c, cid)
        _change(env, sale)  # voided: the invoice is to cancel, never reminded
        assert "aucune facture impayée aujourd'hui" in text(shown)
        apart = text(c.get(f"/client-reports/clients/{cid}/reminder"))
        assert "Rien à relancer" in apart and "À annuler par un avoir" in apart
        # an invoice is still unpaid, only left out: never « aucune facture impayée »
        assert "aucune facture impayée" not in apart
        assert "voir « Pas dans la relance » ci-dessous" in apart
        letter = text(c.get(f"/client-reports/clients/{cid}/reminder/print"))
        assert "Rien à relancer" in letter and "aucune facture impayée" not in letter


def test_a_merged_client_is_sent_to_the_kept_one(env: Env) -> None:
    store(env, sale_data("Sigma Un", P1, pb="1000"), sale_data("Sigma Deux", P2, pb="2000"))
    with accountant(env) as c:
        c.get("/clients")
        keep, gone = client_named(env, "Sigma Un"), client_named(env, "Sigma Deux")
        with owner_session(env.db.owner_url) as s:
            rebind_tenant(s, env.seeded.agency_a)
            user = s.scalars(select(User).where(User.id == env.seeded.manager_a)).one()
            clients.merge_clients(s, user, keep_id=keep, merge_id=gone, now=NOW)
            s.commit()
        for tail in ("reminder", "reminder/print"):
            got = c.get(f"/client-reports/clients/{gone}/{tail}", follow_redirects=False)
            assert got.status_code == 303
            assert got.headers["location"] == f"/client-reports/clients/{keep}/reminder"


def test_an_agent_gets_a_403_and_another_agency_a_404(env: Env) -> None:
    store(env, sale_data("Tau Deux", P1))
    with env.manager_a() as m:
        m.get("/clients")
        tau = client_named(env, "Tau Deux")
        create(m, tau)
        assert m.get(f"/client-reports/clients/{tau}/reminder").status_code == 200
    paths = [
        f"/client-reports/clients/{tau}/reminder",
        f"/client-reports/clients/{tau}/reminder/print",
    ]
    with env.staff_a() as s:
        assert [s.get(p).status_code for p in paths] == [403, 403]
    with env.manager_b() as b:
        assert [b.get(p).status_code for p in paths] == [404, 404]
        assert "Tau Deux" not in b.get(paths[0]).text


def test_the_reminder_sends_a_constant_number_of_statements(env: Env) -> None:
    store(env, sale_data("Psi Un", P1, pb="1000"))
    with env.manager_a() as c:
        c.get("/clients")
        psi = client_named(env, "Psi Un")
        create(c, psi)
        paths = [
            f"/client-reports/clients/{psi}/reminder",
            f"/client-reports/clients/{psi}/reminder/print",
        ]
        few = {p: len(statements(env, c, p)) for p in paths}
        for _ in range(3):
            store(env, sale_data("Psi Un", P1, pb="500"))
            c.get("/clients")
            create(c, psi)
        assert {p: len(statements(env, c, p)) for p in paths} == few


def test_a_said_paid_sale_is_flagged_on_the_page_only(env: Env) -> None:
    [sale] = store(env, sale_data("Upsilon Un", P1, pb="8000"))
    with accountant(env) as c:
        c.get("/clients")
        cid = client_named(env, "Upsilon Un")
        create(c, cid)
        _change(env, sale, sale_data("Upsilon Un", P1, pb="8000", payment_method="cash"))
        c.get("/clients")
        shown = c.get(f"/client-reports/clients/{cid}/reminder")
        page = text(shown)
        assert "vérifiez avec l'agent avant d'envoyer" in page
        mention = "Dite payée au comptoir : enregistrez le paiement reçu"
        assert page.count(mention) == 1  # the line of the table, for the accountant
        copied = shown.text.split('id="reminder-text"')[1].split("</textarea>")[0]
        assert "Objet : relance" in copied and "Dite payée" not in copied
        printed = text(c.get(f"/client-reports/clients/{cid}/reminder/print"))
        assert "Dite payée" not in printed and "8 000" in _plain(printed)


def test_a_hostile_name_is_escaped_in_the_text_to_copy(env: Env) -> None:
    store(env, sale_data("</textarea><script>x()</script>", P1, pb="2000"))
    with accountant(env) as c:
        c.get("/clients")
        cid = client_named(env, "</textarea><script>x()</script>")
        create(c, cid)
        for path in (
            f"/client-reports/clients/{cid}/reminder",
            f"/client-reports/clients/{cid}/reminder/print",
        ):
            body = c.get(path).text
            assert "<script>x()" not in body and "&lt;/textarea&gt;&lt;script&gt;" in body

"""The H2 pages, « Ce qu'on nous doit, par ancienneté » and « Encaissements », and their Excel
downloads: manager and accountant only (agents get a 403 and no link), agency-bound, no cost,
profit or margin anywhere, bad dates give the app's 400 page, a fixed number of statements,
rate-limited and audited with dates only. Made-up data."""

from __future__ import annotations

import html
import io
import re

import openpyxl
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app import partner_book, sales
from app.auth import ratelimit
from app.models import Partner, User
from app.sales import SaleInput
from app.tenancy import rebind_tenant
from tests.client_support import P1, P2, sale_data
from tests.page_support import Env, fr
from tests.test_client_pages import ACCOUNTANT_PHONE, env, store  # noqa: F401
from tests.test_query_counts import statements
from tests.test_sale_pages import make_partner
from tests.web_support import PASSWORD_S, T0, add_user, audit_events, owner_session

__all__ = ["env"]

OWED, RECEIVED = "/owed-by-age", "/money-received"
OWED_X, RECEIVED_X = f"{OWED}/export.xlsx", f"{RECEIVED}/export.xlsx"
PATHS = [OWED, OWED_X, RECEIVED, RECEIVED_X]
FORMULA_NAME = "=HYPERLINK(1) Client"
# what the accountant must never see (decision 24): cost, profit, margin
FORBIDDEN = ("Coût", "Cout", "Profit", "Marge", "21368", fr(21368))


def accountant(env: Env) -> TestClient:
    from app.models import ROLE_ACCOUNTANT

    add_user(env.db.owner_url, env.seeded.agency_a, ACCOUNTANT_PHONE, role=ROLE_ACCOUNTANT)
    return env.as_user(ACCOUNTANT_PHONE, PASSWORD_S)


def some_sales(env: Env) -> None:
    store(
        env,
        sale_data("Alpha Client", P1, pb="24000"),
        sale_data(FORMULA_NAME, P2, pb="5000"),
        sale_data("Beta Comptoir", None, pb="7000", payment_method="cash"),
    )


def cells(content: bytes) -> list[object]:
    wb = openpyxl.load_workbook(io.BytesIO(content))
    return [c.value for ws in wb.worksheets for row in ws.iter_rows() for c in row if c.value]


@pytest.mark.parametrize("path", PATHS)
def test_an_agent_gets_a_403_and_no_link(env: Env, path: str) -> None:
    some_sales(env)
    with env.staff_a() as c:
        r = c.get(path)
        assert r.status_code == 403 and "Alpha Client" not in r.text
        home = c.get("/")
        assert OWED not in home.text and RECEIVED not in home.text
    (event,) = audit_events(env.db.owner_url, env.seeded.agency_a, "permission_denied")
    assert event.details["path"] == path


def test_the_accountant_sees_what_is_owed_and_received_never_a_cost_or_a_profit(env: Env) -> None:
    some_sales(env)
    with env.manager_a() as m:
        m.get("/clients")  # links the sales to their clients
    with accountant(env) as c:
        owed = c.get(OWED)
        assert owed.status_code == 200 and owed.headers["cache-control"] == "no-store"
        text = html.unescape(owed.text)
        assert f'href="{OWED}"' in text and f'href="{RECEIVED}"' in text  # the menu
        assert "Alpha Client" in text and fr(24000) in text and fr(29000) in text
        assert "Beta Comptoir" not in text  # paid at the counter: owes nothing
        received = c.get(f"{RECEIVED}?period=today")
        assert received.status_code == 200
        got = html.unescape(received.text)
        assert "Espèces" in got and fr(7000) in got
        for body in (text, got):
            for word in FORBIDDEN:
                assert word not in body, word
            assert 'style="' not in body and "<style" not in body
            assert re.search(r"<script(?![^>]*\bsrc=)[^>]*>", body) is None  # no inline script
        for path in (OWED_X, f"{RECEIVED_X}?period=today"):
            r = c.get(path)
            assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
            assert r.headers["content-type"].startswith("application/vnd.openxmlformats")
            values = cells(r.content)
            texts = [v for v in values if isinstance(v, str)]
            assert not any(t.startswith(("=", "+", "-", "@")) for t in texts)
            for word in FORBIDDEN[:4]:
                assert not any(word in t for t in texts), word
            assert 21368 not in values
    owed_values = cells(env.manager_a().get(OWED_X).content)
    assert any(isinstance(v, str) and "HYPERLINK(1) Client" in v for v in owed_values)
    events = audit_events(env.db.owner_url, env.seeded.agency_a, "money_report_downloaded")
    assert {e.details["report"] for e in events} == {"owed_by_age", "money_received"}
    for e in events:
        assert set(e.details) <= {"report", "au", "start", "end"}


@pytest.mark.parametrize(
    "path",
    [
        f"{OWED}?au=9999-12-31",
        f"{OWED}?au=2019-12-31",
        f"{OWED}?au=0001-01-01",
        f"{OWED}?au=demain",
        f"{OWED_X}?au=2030-01-01",
        f"{RECEIVED}?period=custom&start=0001-01-01&end=9999-12-31",
        f"{RECEIVED}?period=custom&start=2026-12-10&end=2026-12-01",
        f"{RECEIVED}?period=jamais",
        f"{RECEIVED_X}?period=custom&start=x&end=y",
    ],
)
def test_a_bad_date_is_the_apps_400_page_never_a_500(env: Env, path: str) -> None:
    with env.manager_a() as c:
        r = c.get(path)
        assert r.status_code == 400 and 'class="error-box"' in r.text


def test_another_agencys_clients_never_appear(env: Env) -> None:
    some_sales(env)
    store(env, sale_data("Omega Autre", P1, pb="9100"), agency_b=True)
    with env.manager_b() as b:
        b.get("/clients")
        assert "Omega Autre" in html.unescape(b.get(OWED).text)
    with env.manager_a() as c:
        c.get("/clients")
        for path in (OWED, f"{RECEIVED}?period=month"):
            body = html.unescape(c.get(path).text)
            assert "Omega Autre" not in body and fr(9100) not in body
        assert all("Omega" not in str(v) for v in cells(c.get(OWED_X).content))


def partner_sale(pid: int) -> SaleInput:
    return sale_data(None, ag_kind="partner", partner_id=pid, pb=None)


def test_the_pages_send_a_fixed_number_of_statements(env: Env) -> None:
    some_sales(env)
    store(env, partner_sale(make_partner(env, "Partenaire Un")))
    with env.manager_a() as c:
        c.get("/clients")
        paths = [OWED, f"{RECEIVED}?period=month"]
        few = {p: len(statements(env, c, p)) for p in paths}
        store(
            env,
            *(sale_data(f"Client {n}", f"+2223100{n:04d}", pb="1000") for n in range(6)),
            *(sale_data(None, pb="2000", payment_method="cash") for _ in range(4)),
            *(partner_sale(make_partner(env, f"Partenaire {n}")) for n in range(2, 6)),
        )
        c.get("/clients")
        assert {p: len(statements(env, c, p)) for p in paths} == few


@pytest.mark.parametrize(
    ("name", "path"),
    [("MONEY_REPORT_READ_USER", OWED), ("MONEY_REPORT_EXPORT_USER", RECEIVED_X)],
)
def test_the_pages_are_rate_limited(
    env: Env, monkeypatch: pytest.MonkeyPatch, name: str, path: str
) -> None:
    limit = getattr(ratelimit, name)
    monkeypatch.setattr(ratelimit, name, ratelimit.Limit(limit.name, 2, 3600))
    with env.manager_a() as c:
        assert [c.get(path).status_code for _ in range(3)] == [200, 200, 429]


def test_a_voided_sale_kept_whole_an_adjustment_and_an_inactive_partner_are_said(env: Env) -> None:
    """« Ventes annulées sans remboursement » and « Ajustements partenaires à vérifier » are on
    the page and in the Excel, never in the totals; an inactive partner still owes, marked."""
    pid = make_partner(env, "Partenaire Parti")
    (voided, _sale) = store(
        env,
        sale_data("Beta Comptoir", None, pb="6100", payment_method="cash"),
        partner_sale(pid),
    )
    accountant_id = add_user(
        env.db.owner_url, env.seeded.agency_a, ACCOUNTANT_PHONE, role="accountant"
    )
    with owner_session(env.db.owner_url) as s:
        rebind_tenant(s, env.seeded.agency_a)
        manager = s.scalars(select(User).where(User.id == env.seeded.manager_a)).one()
        clerk = s.scalars(select(User).where(User.id == accountant_id)).one()
        sales.void_sale(s, manager, voided, "saisie en double", now=T0)
        line = partner_book.add_line(
            s, clerk, pid, kind="AJUSTEMENT", amount="4300", direction="moins",
            reason="paiement saisi faux", request_key="cle-ajustement-page-0001",
            entry_date=T0.date().isoformat(), now=T0,
        )  # fmt: skip
        partner_book.decide_line(s, manager, pid, line.row.id, decision="approve", now=T0)
        s.get_one(Partner, pid).is_active = False
        s.commit()
    with env.manager_a() as c:
        got = html.unescape(c.get(f"{RECEIVED}?period=today").text)
        assert "Ventes annulées sans remboursement : 1 (" + fr(6100) in got
        assert "Ajustements partenaires à vérifier" in got and fr(4300) in got
        assert "corrige par un ajustement" in got and "telles qu'elles sont aujourd'hui" in got
        assert "Aucun encaissement sur cette période." in got  # 6 100 is not received
        values = cells(c.get(f"{RECEIVED_X}?period=today").content)
        assert any(isinstance(v, str) and "Ventes annulées sans remboursement" in v for v in values)
        assert any(isinstance(v, str) and "Ajustements partenaires" in v for v in values)
        assert 6100 in values and 4300 in values
        owed = html.unescape(c.get(OWED).text)
        assert "Partenaire Parti" in owed and "inactif" in owed
        assert "Partenaire Parti (inactif)" in cells(c.get(OWED_X).content)

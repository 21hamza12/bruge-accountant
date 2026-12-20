"""The client pages (phase G1): manager and accountant only, agency-bound, CSRF-protected,
rate-limited; no name or phone in a URL, no cost or profit, and a sale is saved whatever
happens to the matching."""

from __future__ import annotations

import html
import re
from typing import Any

import httpx2 as httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app import client_links, sales
from app.auth import ratelimit
from app.formatting import NARROW_NBSP
from app.models import ROLE_ACCOUNTANT, Client, ClientAlias, Sale, SaleClient, User
from app.sales import SaleInput
from app.tenancy import rebind_tenant
from tests.client_support import P1, P2, sale_data
from tests.page_support import Env
from tests.test_query_counts import statements
from tests.web_support import (
    PASSWORD_S,
    T0,
    WebDb,
    add_user,
    audit_events,
    csrf_for,
    owner_session,
)

ACCOUNTANT_PHONE = "+22212345692"


@pytest.fixture
def env(web_db: WebDb) -> Env:
    return Env(web_db)


def accountant(env: Env) -> TestClient:
    add_user(env.db.owner_url, env.seeded.agency_a, ACCOUNTANT_PHONE, role=ROLE_ACCOUNTANT)
    return env.as_user(ACCOUNTANT_PHONE, PASSWORD_S)


def store(env: Env, *data: SaleInput, agency_b: bool = False) -> list[int]:
    """Sales written without the pages, like those stored before phase G."""
    seeded = env.seeded
    agency, manager = (
        (seeded.agency_b, seeded.manager_b) if agency_b else (seeded.agency_a, seeded.manager_a)
    )
    with owner_session(env.db.owner_url) as s:
        rebind_tenant(s, agency)
        user = s.scalars(select(User).where(User.id == manager)).one()
        made = [sales.create_sale(s, user, d, now=T0).sale.id for d in data]
        s.commit()
        return made


def rows(env: Env, model: Any, agency_id: int | None = None) -> list[Any]:
    agency = agency_id or env.seeded.agency_a
    with owner_session(env.db.owner_url) as s:
        rebind_tenant(s, agency)
        return list(s.scalars(select(model).where(model.agency_id == agency)))


def post(c: TestClient, path: str, **data: str) -> httpx.Response:
    response: httpx.Response = c.post(
        path, data={"csrf_token": csrf_for(c, "/clients"), **data}, follow_redirects=False
    )
    return response


def hidden(page: str, name: str) -> str:
    found = re.search(rf'name="{name}" value="([^"]*)"', page)
    assert found, f"no {name} on the page"
    return found.group(1)


def clients_of(env: Env) -> dict[str, int]:
    return {c.name: c.id for c in rows(env, Client)}


# --- reading ----------------------------------------------------------------------------------


def test_the_old_sales_appear_when_the_page_is_opened(env: Env) -> None:
    store(env, sale_data("Alpha Un", P1), sale_data("Alpha Un", P1), sale_data(None))
    with accountant(env) as c:
        page = c.get("/clients")
        assert page.status_code == 200 and page.headers["cache-control"] == "no-store"
        assert "Alpha Un" in page.text and "Ventes sans client" in page.text
        assert re.search(r"CU\d{4}-0001", page.text)
        detail = c.get(f"/clients/{clients_of(env)['Alpha Un']}")
        assert detail.status_code == 200
        text = html.unescape(detail.text)
        assert "SYNTH01/PAX" in text and "Crédit" in text and f"24{NARROW_NBSP}000" in text
        left = c.get("/clients/unattached").text
        assert "Sans nom ni téléphone" in left and "Rattacher" in left
        for body in (page.text, detail.text, left):
            assert f"21{NARROW_NBSP}368" not in body and "21368" not in body  # the cost
            assert f"2{NARROW_NBSP}632" not in body and "Profit" not in body
            assert 'style="' not in body and "<script>" not in body


def test_the_search_is_a_post_and_no_link_carries_a_name(env: Env) -> None:
    store(env, sale_data("Alpha", P1), sale_data("Beta", P2))
    with env.manager_a() as c:
        c.get("/clients")
        found = post(c, "/clients/search", q="alp")
        assert found.status_code == 200
        assert "Alpha" in found.text and "Beta" not in found.text
        assert "Beta" in post(c, "/clients/search", q="30000002").text
        for target in re.findall(r'(?:href|action)="([^"]*)"', found.text):
            assert "alp" not in target.lower() and "3000000" not in target
        assert c.get("/clients/search").status_code in (400, 404, 405)


def test_the_search_result_is_paged_by_post(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    from app import clients

    monkeypatch.setattr(clients, "PAGE_SIZE", 1)
    store(env, sale_data("Alpha Un"), sale_data("Alpha Deux"))
    with env.manager_a() as c:
        c.get("/clients")
        first = post(c, "/clients/search", q="alpha")
        assert "Page 1 sur 2" in first.text and 'name="page" value="2"' in first.text
        assert "Page 2 sur 2" in c.get("/clients?page=2").text


def test_the_pages_send_a_constant_number_of_statements(env: Env) -> None:
    store(env, sale_data("Alpha", P1), sale_data(None))
    with env.manager_a() as c:
        c.get("/clients")
        paths = ["/clients", f"/clients/{clients_of(env)['Alpha']}", "/clients/unattached"]
        few = {p: len(statements(env, c, p)) for p in paths}
        store(env, *(sale_data("Alpha", P1) for _ in range(6)), *(sale_data(None),) * 1)
        store(env, *(sale_data(f"Nom {n}") for n in range(8)))
        assert {p: len(statements(env, c, p)) for p in paths} == few


# --- who --------------------------------------------------------------------------------------


def test_an_agent_sees_nothing_and_gets_a_403_everywhere(env: Env) -> None:
    [sale] = store(env, sale_data("Alpha"))
    with env.manager_a() as m:
        assert 'href="/clients"' in m.get("/clients").text
    client = clients_of(env)["Alpha"]
    env.link(env.seeded.staff_a, "0004SV")
    gets = [
        "/clients", "/clients/unattached", f"/clients/{client}", f"/clients/{client}/edit",
        f"/clients/{client}/merge", f"/clients/{client}/merge/{client}",
        f"/clients/sales/{sale}/attach",
    ]  # fmt: skip
    posts = [
        "/clients/search", f"/clients/{client}/edit", f"/clients/{client}/merge",
        f"/clients/{client}/merge/{client}", f"/clients/sales/{sale}/attach",
        f"/clients/sales/{sale}/search",
    ]  # fmt: skip
    with env.staff_a() as c:
        token = csrf_for(c)
        assert "/clients" not in c.get("/").text
        assert "/clients" not in c.get(f"/sales/{sale}").text
        assert [c.get(p).status_code for p in gets] == [403] * len(gets)
        codes = [c.post(p, data={"csrf_token": token, "q": "a"}).status_code for p in posts]
        assert codes == [403] * len(posts)
    denied = audit_events(env.db.owner_url, env.seeded.agency_a, "permission_denied")
    assert len(denied) == len(gets) + len(posts)


def test_another_agencys_clients_and_sales_do_not_exist(env: Env) -> None:
    [foreign_sale] = store(env, sale_data("Etranger", P1), agency_b=True)
    with env.manager_b() as b:
        assert "Etranger" in b.get("/clients").text
    [foreign] = [c.id for c in rows(env, Client, env.seeded.agency_b)]
    store(env, sale_data("Alpha"), sale_data(None))
    with env.manager_a() as c:
        assert "Etranger" not in c.get("/clients").text
        mine = clients_of(env)["Alpha"]
        for path in (
            f"/clients/{foreign}", f"/clients/{foreign}/edit", f"/clients/{foreign}/merge",
            f"/clients/{mine}/merge/{foreign}", f"/clients/{foreign}/merge/{mine}",
            f"/clients/sales/{foreign_sale}/attach", "/clients/999999",
        ):  # fmt: skip
            assert c.get(path).status_code == 404, path
        for path, data in (
            (f"/clients/{foreign}/edit", {"name": "X"}),
            (f"/clients/{mine}/merge/{foreign}", {"keep": str(mine)}),
            (f"/clients/sales/{foreign_sale}/attach", {"client_id": str(mine), "version": "1"}),
        ):
            assert post(c, path, **data).status_code == 404, path
    [untouched] = rows(env, Client, env.seeded.agency_b)
    assert untouched.name == "Etranger" and untouched.merged_into_id is None


def test_a_post_without_the_token_is_refused(env: Env) -> None:
    store(env, sale_data("Alpha"))
    with env.manager_a() as c:
        c.get("/clients")
        client = clients_of(env)["Alpha"]
        assert c.post(f"/clients/{client}/edit", data={"name": "X"}).status_code == 403
    assert list(clients_of(env)) == ["Alpha"]


def test_reads_and_writes_are_limited(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    store(env, sale_data("Alpha"))
    with env.manager_a() as c:
        c.get("/clients")
        client = clients_of(env)["Alpha"]
        token = csrf_for(c)
        monkeypatch.setattr(ratelimit, "CLIENT_WRITE_USER", ratelimit.Limit("w", 1, 3600))
        monkeypatch.setattr(ratelimit, "CLIENT_READ_USER", ratelimit.Limit("r", 1, 3600))
        path, data = f"/clients/{client}/edit", {"csrf_token": token, "name": "Alpha"}
        assert c.post(path, data=data, follow_redirects=False).status_code == 303
        assert c.post(path, data=data, follow_redirects=False).status_code == 429
        assert c.get("/clients").status_code == 200
        assert c.get("/clients").status_code == 429


# --- writing ----------------------------------------------------------------------------------


def test_a_sale_is_attached_to_an_existing_then_to_a_new_client(env: Env) -> None:
    [_, sale] = store(env, sale_data("Alpha", P1), sale_data(None))
    with accountant(env) as c:
        c.get("/clients")
        alpha = clients_of(env)["Alpha"]
        path = f"/clients/sales/{sale}/attach"
        form = post(c, f"/clients/sales/{sale}/search", q="alpha").text
        assert hidden(form, "client_id") == str(alpha)
        seen = {"version": hidden(form, "version"), "from_client": hidden(form, "from_client")}
        done = post(c, path, client_id=str(alpha), **seen)
        assert done.status_code == 303
        assert done.headers["location"] == f"/clients/{alpha}?fait=rattachee"
        assert "Vente rattachée." in c.get(done.headers["location"]).text
        stale = post(c, path, name="Beta", request_key="k" * 24, **seen)
        assert stale.status_code == 409 and "La vente a changé" in html.unescape(stale.text)
        form = c.get(path).text
        seen = {"version": hidden(form, "version"), "from_client": hidden(form, "from_client")}
        key = hidden(form, "request_key")
        taken = post(c, path, name="Beta", phone="30000001", request_key=key, **seen)
        assert taken.status_code == 409 and 'value="Beta"' in taken.text
        for _ in range(2):  # a double click
            done = post(c, path, name="Beta", phone="30000002", request_key=key, **seen)
            assert done.status_code == 303
    assert sorted(clients_of(env)) == ["Alpha", "Beta"]
    link = next(x for x in rows(env, SaleClient) if x.sale_id == sale)
    assert link.client_id == clients_of(env)["Beta"] and link.chosen_by_user_id is not None


def test_a_client_is_edited_and_a_mistake_comes_back_on_the_form(env: Env) -> None:
    store(env, sale_data("Alpha", P1))
    with env.manager_a() as c:
        c.get("/clients")
        path = f"/clients/{clients_of(env)['Alpha']}/edit"
        bad = post(c, path, name="Alpha", phone="12")
        assert bad.status_code == 400 and 'role="alert"' in bad.text and 'value="12"' in bad.text
        assert post(c, path, name="<b>Alpha</b>", phone="").status_code == 303
        shown = c.get(path.removesuffix("/edit")).text
        assert "<b>Alpha</b>" not in shown and "&lt;b&gt;Alpha&lt;/b&gt;" in shown


def test_two_clients_are_merged_after_a_confirmation(env: Env) -> None:
    store(env, sale_data("Alpha", P1), sale_data("Alfa", P2))
    with env.manager_a() as c:
        c.get("/clients")
        ids = clients_of(env)
        alpha, alfa = ids["Alpha"], ids["Alfa"]
        choice = post(c, f"/clients/{alpha}/merge", q="alfa")
        path = f"/clients/{alpha}/merge/{alfa}"
        assert path in choice.text
        confirm = c.get(path)
        assert "ne peut pas être annulée" in html.unescape(confirm.text)
        assert all(r.merged_into_id is None for r in rows(env, Client))  # nothing yet
        assert post(c, path).status_code == 400
        assert post(c, path, keep="999").status_code == 400
        done = post(c, path, keep=str(alfa))
        assert done.headers["location"] == f"/clients/{alfa}?fait=fusion"
        gone = c.get(f"/clients/{alpha}", follow_redirects=False)
        assert gone.headers["location"] == f"/clients/{alfa}?fait=fusionne"
        kept = html.unescape(c.get(f"/clients/{alfa}").text)
        assert "Ventes (2)" in kept and "Clients fusionnés" in kept


# --- the sale form ----------------------------------------------------------------------------


def _form(name: str, pb: str = "24000", **kw: str) -> dict[str, str]:
    return {
        "ag": "direct", "pb": pb, "clt": name, "ap": "", "payment_method": "cash",
        "staff_sign": "0004SV", "doc_number": "3940777001",
        "airline": "199", "total_doc": "21368",
        "pax_name": "SYNTH01/PAX", "pax_type": "ADT",
        "rloc": "ABC123", "trnc": "TKTT", **kw,
    }  # fmt: skip


def test_a_sale_saved_and_edited_on_the_form_finds_its_client_at_once(env: Env) -> None:
    env.link(env.seeded.staff_a, "0004SV")
    with env.staff_a() as c:
        token = csrf_for(c)
        saved = c.post(
            "/sales", data={**_form("Alpha"), "csrf_token": token}, follow_redirects=False
        )
        assert saved.status_code == 303, saved.text
        assert list(clients_of(env)) == ["Alpha"]
        edited = c.post(
            saved.headers["location"],
            data={**_form("Alphonse", version_no="1"), "csrf_token": token},
            follow_redirects=False,
        )
        assert edited.status_code == 303, edited.text
    assert list(clients_of(env)) == ["Alphonse"]


def test_a_broken_matching_never_stops_a_sale(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    env.link(env.seeded.staff_a, "0004SV")

    def broken(*_a: object, **_k: object) -> int:
        raise RuntimeError("boom")

    monkeypatch.setattr(client_links, "sync_sales", broken)
    with env.staff_a() as c:
        data = {**_form("Alpha"), "csrf_token": csrf_for(c)}
        saved = c.post("/sales", data=data, follow_redirects=False)
        assert saved.status_code == 303
        assert c.get(saved.headers["location"]).status_code == 200
    assert len(rows(env, Sale)) == 1 and rows(env, SaleClient) == []


# --- « Ventes sans client » in groups -----------------------------------------------------------


def test_waiting_sales_come_in_groups_the_likeliest_first(env: Env) -> None:
    store(env, sale_data("ESMA", P1), sale_data("Ali Synth"))
    store(
        env, sale_data("Ali Synth", P2),  # the same name, a phone on one side
        sale_data("ESMAA", P1), sale_data("ESMAA", P1),  # the same phone: first
        sale_data(None),
    )  # fmt: skip
    with accountant(env) as c:
        assert "Ventes sans client (4)" in c.get("/clients").text  # L4: one count everywhere
        text = html.unescape(c.get("/clients/unattached").text)
        assert "Ventes sans client (4)" in text
        phone, name, nobody = (
            text.index("Même téléphone que ESMA"),
            text.index("Même nom que Ali Synth"),
            text.index("Sans nom ni téléphone de client"),
        )
        assert phone < name < nobody
        assert "Rattacher les 2 ventes à ESMA" in text


def test_a_group_is_confirmed_in_one_click_and_remembered(env: Env) -> None:
    store(env, sale_data("ESMA", P1))
    waiting = store(env, sale_data("ESMAA", P1), sale_data("ESMAA", P1))
    with accountant(env) as c:
        page = c.get("/clients/unattached").text
        esma = clients_of(env)["ESMA"]
        seen = re.findall(r'name="sale" value="([^"]*)"', page)
        assert sorted(int(v.split(":")[0]) for v in seen) == sorted(waiting)
        done = c.post(
            "/clients/unattached/attach",
            data={
                "csrf_token": csrf_for(c, "/clients"),
                "client_id": str(esma),
                "sale": seen,
                "status": hidden(page, "status"),
                "remember": "1",
            },  # fmt: skip
            follow_redirects=False,
        )
        assert done.status_code == 303 and done.headers["location"].endswith("fait=groupe")
        assert "Toutes les ventes directes ont un client." in c.get("/clients/unattached").text
    links = {x.sale_id: x for x in rows(env, SaleClient)}
    assert all(links[s].client_id == esma and links[s].chosen_by_user_id for s in waiting)
    [later] = store(env, sale_data("ESMAA", P1))
    with env.as_user(ACCOUNTANT_PHONE, PASSWORD_S) as c:
        c.get("/clients")
    assert next(x for x in rows(env, SaleClient) if x.sale_id == later).client_id == esma
    assert [c.name for c in rows(env, Client)] == ["ESMA"]  # the record was not changed


def test_a_group_that_changed_meanwhile_is_left_out(env: Env) -> None:
    store(env, sale_data("ESMA", P1))
    [sale] = store(env, sale_data("ESMAA", P1))
    with accountant(env) as c:
        c.get("/clients/unattached")
        esma = clients_of(env)["ESMA"]
        done = c.post(
            "/clients/unattached/attach",
            data={"csrf_token": csrf_for(c, "/clients"), "client_id": str(esma),
                  "sale": f"{sale}:9", "status": "same_phone"},
            follow_redirects=False,
        )  # fmt: skip
        assert done.headers["location"].endswith("fait=partiel")
    assert next(x for x in rows(env, SaleClient) if x.sale_id == sale).client_id is None


def test_attaching_by_hand_changes_the_record_only_when_asked(env: Env) -> None:
    store(env, sale_data("Ali Synth"))
    [sale] = store(env, sale_data("Ali Synth", P2))
    with accountant(env) as c:
        c.get("/clients")
        ali = clients_of(env)["Ali Synth"]
        form = c.get(f"/clients/sales/{sale}/attach").text
        assert 'name="take_phone"' in form
        seen = {"version": hidden(form, "version"), "from_client": hidden(form, "from_client")}
        done = post(c, f"/clients/sales/{sale}/attach", client_id=str(ali), take_phone="1", **seen)
        assert done.status_code == 303
    [client] = rows(env, Client)
    assert client.phone == P2
    [event] = audit_events(env.db.owner_url, env.seeded.agency_a, "client_sale_attached")
    assert event.details["fields"] == ["phone"] and P2 not in str(event.details)


# --- sales paid at the counter are listed apart (decision of 20 December 2026) ---------------


def _section(text: str) -> tuple[str, str]:
    """The page before the counter section, and the counter section (empty when there is none)."""
    before, _, rest = text.partition('<details class="counter-sales"')
    return before, rest.split("</details>", 1)[0] if rest else ""


def test_counter_sales_wait_apart_below_the_credit_sales(env: Env) -> None:
    store(env, sale_data("ESMA", P1), sale_data("Ali Synth"))
    store(
        env, sale_data("Ali Synth", P2),  # on credit: it changes what Ali Synth owes
        sale_data("Ali Synth", P2, payment_method="cash"),
        sale_data("Ali Synth", P2, payment_method="bankily"),
    )  # fmt: skip
    with accountant(env) as c:
        listed = html.unescape(c.get("/clients").text)
        assert "Ventes sans client (1 à crédit, 2 au comptoir)" in listed
        text = html.unescape(c.get("/clients/unattached").text)
    assert "Ventes sans client (3)" in text
    main, counter = _section(text)
    assert counter, "the counter section is missing"
    assert '<details class="counter-sales" open' not in text  # collapsed by default
    assert "Ventes payées au comptoir (2)" in counter
    assert "Rattacher cette vente à Ali Synth" in main and "Rattacher les 2" not in main
    assert "Rattacher les 2 ventes à Ali Synth" in counter
    assert counter.count('name="sale"') == 2 and main.count('name="sale"') == 1
    assert "Toutes les ventes directes ont un client." not in text


def test_a_counter_group_is_confirmed_from_its_own_section(env: Env) -> None:
    store(env, sale_data("ESMA", P1))
    waiting = store(
        env, sale_data("ESMAA", P1, payment_method="cash"),
        sale_data("ESMAA", P1, payment_method="cash"),
    )  # fmt: skip
    with accountant(env) as c:
        assert "Ventes sans client (2)" in html.unescape(c.get("/clients").text)
        page = c.get("/clients/unattached").text
        main, counter = _section(html.unescape(page))
        assert "Ventes payées au comptoir (2)" in counter
        assert "Toutes les ventes directes ont un client." not in main
        seen = re.findall(r'name="sale" value="([^"]*)"', page)
        assert sorted(int(v.split(":")[0]) for v in seen) == sorted(waiting)
        done = c.post(
            "/clients/unattached/attach",
            data={"csrf_token": csrf_for(c, "/clients"), "client_id": hidden(page, "client_id"),
                  "sale": seen, "status": hidden(page, "status")},
            follow_redirects=False,
        )  # fmt: skip
        assert done.headers["location"].endswith("fait=groupe")
        after = c.get("/clients/unattached").text
    assert "Toutes les ventes directes ont un client." in after
    assert "counter-sales" not in after


def test_a_sale_once_on_credit_stays_with_the_credit_sales(env: Env) -> None:
    store(env, sale_data("ESMA", P1))
    [sale] = store(env, sale_data("ESMAA", P1))
    with owner_session(env.db.owner_url) as s:
        rebind_tenant(s, env.seeded.agency_a)
        user = s.scalars(select(User).where(User.id == env.seeded.manager_a)).one()
        paid = sale_data("ESMAA", P1, payment_method="cash")
        sales.edit_sale(s, user, sale, paid, "Payé finalement", now=T0)
        s.commit()
    with accountant(env) as c:
        listed = html.unescape(c.get("/clients").text)
        text = html.unescape(c.get("/clients/unattached").text)
    assert "Ventes sans client (1)" in listed and "au comptoir" not in listed
    main, counter = _section(text)
    assert counter == "" and "Rattacher cette vente à ESMA" in main


# --- groups only where one click is safe; undoing a confirmation (review 3) -----------------


def test_only_the_same_phone_and_the_same_name_come_with_a_group_button(env: Env) -> None:
    store(env, sale_data("ESMA", P1))
    store(env, sale_data("CLIENT", P1), sale_data("CLIENT", P1))  # no name, ESMA suggested
    with accountant(env) as c:
        text = html.unescape(c.get("/clients/unattached").text)
        assert "Sans nom ; même téléphone que ESMA" in text
        assert "Rattacher les 2 ventes" not in text and 'name="status"' not in text
        assert "Ces ventes se vérifient une par une." in text
        seen = [f"{s.sale_id}:1" for s in rows(env, SaleClient) if s.status == "no_name"]
        esma = clients_of(env)["ESMA"]
        refused = c.post(
            "/clients/unattached/attach",
            data={"csrf_token": csrf_for(c, "/clients"), "client_id": str(esma), "sale": seen,
                  "status": "no_name"},
            follow_redirects=False,
        )  # fmt: skip
        assert refused.status_code == 400 and "une par une" in html.unescape(refused.text)
    assert all(s.client_id is None for s in rows(env, SaleClient) if s.status != "linked")


def test_a_group_click_remembers_the_pair_only_when_the_box_is_ticked(env: Env) -> None:
    store(env, sale_data("ESMA", P1))
    store(env, sale_data("ESMAA", P1))
    with accountant(env) as c:
        page = c.get("/clients/unattached").text
        assert 'name="remember"' in page and "checked" not in page.split('name="remember"')[1][:40]
        done = c.post(
            "/clients/unattached/attach",
            data={"csrf_token": csrf_for(c, "/clients"), "client_id": hidden(page, "client_id"),
                  "sale": hidden(page, "sale"), "status": hidden(page, "status")},
            follow_redirects=False,
        )  # fmt: skip
        assert done.headers["location"].endswith("fait=groupe")
    assert rows(env, ClientAlias) == []
    [later] = store(env, sale_data("ESMAA", P1))
    with env.as_user(ACCOUNTANT_PHONE, PASSWORD_S) as c:
        c.get("/clients")
    assert next(x for x in rows(env, SaleClient) if x.sale_id == later).status == "same_phone"


def test_a_group_whose_sales_no_longer_wait_for_that_reason_is_left_out(env: Env) -> None:
    store(env, sale_data("ESMA", P1))
    [sale] = store(env, sale_data("ESMAA", P1))
    with accountant(env) as c:
        page = c.get("/clients/unattached").text
        esma = hidden(page, "client_id")
        done = c.post(
            "/clients/unattached/attach",
            data={"csrf_token": csrf_for(c, "/clients"), "client_id": esma,
                  "sale": hidden(page, "sale"), "status": "same_name"},  # not what was shown
            follow_redirects=False,
        )  # fmt: skip
        assert done.headers["location"].endswith("fait=partiel")
    assert next(x for x in rows(env, SaleClient) if x.sale_id == sale).client_id is None


def test_a_remembered_name_is_forgotten_and_a_sale_detached_from_the_client_page(
    env: Env,
) -> None:
    store(env, sale_data("Ahmed Synth", P1))
    [first] = store(env, sale_data("Fatima Synth", P1))
    with accountant(env) as c:
        c.get("/clients")
        ahmed = clients_of(env)["Ahmed Synth"]
        form = c.get(f"/clients/sales/{first}/attach").text
        seen = {"version": hidden(form, "version"), "from_client": hidden(form, "from_client")}
        assert (
            post(c, f"/clients/sales/{first}/attach", client_id=str(ahmed), **seen).status_code
            == 303
        )
    [second] = store(env, sale_data("Fatima Synth", P1))
    with env.as_user(ACCOUNTANT_PHONE, PASSWORD_S) as c:
        page = html.unescape(c.get(f"/clients/{ahmed}").text)
        assert "Noms retenus" in page and "Fatima Synth" in page and "Par un nom retenu" in page
        [pair] = rows(env, ClientAlias)
        action = f"/clients/{ahmed}/names/{pair.id}/forget"
        assert f'action="{action}"' in page
        for target in re.findall(r'(?:href|action)="([^"]*)"', page):
            assert "fatima" not in target.lower() and "3000000" not in target
        done = post(c, action)
        assert done.status_code == 303 and done.headers["location"].endswith("fait=oublie")
        links = {x.sale_id: x for x in rows(env, SaleClient)}
        assert (links[second].status, links[second].former_client_id) == ("recheck", ahmed)
        assert "Remise à vérifier" in html.unescape(c.get("/clients/unattached").text)
        detail = c.get(f"/clients/{ahmed}").text
        assert "1 vente de ce client attend une vérification" in html.unescape(detail)
        detached = post(c, f"/clients/sales/{first}/detach", version="1", from_client=str(ahmed))
        assert detached.status_code == 303 and detached.headers["location"].endswith(
            "fait=verifier"
        )
        again = post(c, f"/clients/sales/{second}/detach", version="1", from_client=str(ahmed))
        assert again.status_code == 303  # already waiting: the same click again
        nothing = post(c, f"/clients/sales/{second}/detach", version="1", from_client="")
        assert nothing.status_code == 409
    links = {x.sale_id: x for x in rows(env, SaleClient)}
    assert (links[first].status, links[first].former_client_id) == ("recheck", ahmed)
    kinds = {e.event_type for e in audit_events(env.db.owner_url, env.seeded.agency_a)}
    assert {"client_name_forgotten", "client_sale_detached"} <= kinds
    for event in audit_events(env.db.owner_url, env.seeded.agency_a):
        assert "Fatima" not in str(event.details) and P1 not in str(event.details)

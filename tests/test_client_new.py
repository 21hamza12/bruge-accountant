"""« Nouveau client » by hand (G6): a client who owes from before the application and has no
sale in it yet, so that an opening balance can be typed. The service on the database of the
run, then the page. Every name is invented."""

from __future__ import annotations

import re
import secrets
from typing import Any

import pytest
from sqlalchemy import select

from app import client_openings as co
from app import clients
from app.clients import ClientConflict, ClientError, ClientForbidden
from app.db import make_engine, make_session_factory
from app.models import AuditEvent, Client
from tests.client_support import NOW, P1, P2, Office
from tests.conftest import migrate
from tests.page_support import Env
from tests.test_client_account_pages import accountant, text
from tests.test_client_pages import env, rows  # noqa: F401
from tests.web_support import audit_events, csrf_for

__all__ = ["env"]

HOSTILE = '<script>alert(1)</script>"><img src=x onerror=alert(2)>'


@pytest.fixture
def office(db_url: str) -> Any:
    migrate(db_url)
    engine = make_engine(db_url)
    with make_session_factory(engine)() as s:
        yield Office(s)
    engine.dispose()


def key() -> str:
    return secrets.token_urlsafe(24)


def create(w: Office, name: str, phone: str = "", *, who: Any = None, **kw: Any) -> Any:
    made = clients.create_client(
        w.db, who or w.accountant, name=name, phone=phone, request_key=kw.pop("request_key", key()),
        now=NOW, **kw,
    )  # fmt: skip
    w.db.commit()
    return made


# --- the service ------------------------------------------------------------------------------


def test_a_client_with_no_sale_is_created_and_gets_an_opening_balance(office: Office) -> None:
    made = create(office, "  Kappa   Nouveau ", P1)
    assert made.created
    client = made.client
    assert (client.name, client.name_key, client.phone) == ("Kappa Nouveau", "kappa nouveau", P1)
    assert client.code.startswith("CU") and client.edited_by_user_id == office.accountant.id
    events = office.db.scalars(
        select(AuditEvent).where(AuditEvent.event_type == "client_created")
    ).all()
    assert [e.details for e in events] == [{"client_id": client.id}]  # the id only, no name
    co.enter_opening(
        office.db, office.manager, client.id, amount="20000", as_of="2026-01-01",
        request_key=key(), now=NOW,
    )  # fmt: skip
    office.db.commit()
    from app import client_accounts as ca

    assert ca.get_account(office.db, office.accountant, client.id).balance == 20000


def test_the_same_name_returns_the_client_that_exists(office: Office) -> None:
    first = create(office, "Kappa Nouveau").client
    again = create(office, "KAPPA  nouveau")
    assert not again.created and again.client.id == first.id
    from_sale = office.found("Lambda Vente", P2)
    same = create(office, "lambda vente", P2)
    assert not same.created and same.client.id == from_sale.id
    no_phone = create(office, "Lambda Vente")  # no phone typed: the one of that name
    assert not no_phone.created and no_phone.client.id == from_sale.id
    assert len(office.clients()) == 2


def test_a_name_and_phone_of_a_client_merged_into_another_return_the_client_kept(
    office: Office,
) -> None:
    keep = office.found("Alpha Client", P1)
    gone = office.found("Beta Client", P2)
    clients.merge_clients(office.db, office.manager, keep_id=keep.id, merge_id=gone.id, now=NOW)
    office.db.commit()
    for name, phone in (("Beta Client", P2), ("beta client", P1), ("Alpha Client", P2)):
        made = create(office, name, phone)
        assert not made.created and made.client.id == keep.id and not made.phone_dropped
    assert len(office.clients()) == 2  # the two merged, nothing more


def test_a_phone_typed_for_a_client_that_has_none_is_said_not_saved(office: Office) -> None:
    first = create(office, "Kappa Nouveau").client
    again = create(office, "Kappa Nouveau", P1)
    assert not again.created and again.client.id == first.id and again.phone_dropped
    office.db.refresh(first)
    assert first.phone is None  # nothing changed behind the user's back
    same = create(office, "Kappa Nouveau")
    assert not same.created and not same.phone_dropped


def test_a_double_submit_creates_one_and_a_key_reused_is_refused(office: Office) -> None:
    k = key()
    first = create(office, "Kappa Nouveau", request_key=k)
    second = create(office, "Kappa Nouveau", request_key=k)
    assert first.created and not second.created and second.client.id == first.client.id
    with pytest.raises(ClientConflict):  # the same key by someone else
        create(office, "Kappa Nouveau", request_key=k, who=office.manager)
    office.db.rollback()
    with pytest.raises(ClientConflict):  # the same key with another name
        create(office, "Autre Nom", request_key=k)
    office.db.rollback()
    assert len(office.clients()) == 1


def test_a_later_sale_with_that_name_lands_on_this_client(office: Office) -> None:
    alone = create(office, "Kappa Nouveau").client
    with_phone = create(office, "Mu Nouveau", P1).client
    assert office.found("Kappa Nouveau").id == alone.id
    assert office.found("Mu Nouveau", P1).id == with_phone.id
    assert len(office.clients()) == 2


def test_bad_names_and_a_phone_taken_are_refused(office: Office) -> None:
    for name in ("", "   ", "CLIENT", "x" * 300):
        with pytest.raises(ClientError):
            create(office, name)
        office.db.rollback()
    office.found("Nu Vente", P1)
    with pytest.raises(ClientConflict, match="CU"):  # another person's phone
        create(office, "Xi Autre", P1)
    office.db.rollback()


def test_an_agent_may_not_and_another_agency_never_sees_it(office: Office) -> None:
    with pytest.raises(ClientForbidden):
        create(office, "Kappa Nouveau", who=office.staff)
    office.db.rollback()
    mine = create(office, "Kappa Nouveau").client
    other = Office(office.db, "agence-n", 2)
    theirs = create(other, "Kappa Nouveau")
    assert theirs.created and theirs.client.id != mine.id
    assert clients.list_clients(other.db, other.accountant, "kappa").total == 1


# --- the page ---------------------------------------------------------------------------------


def _new_form(c: Any) -> dict[str, str]:
    page = c.get("/clients")
    assert page.status_code == 200 and "Nouveau client" in page.text
    form = re.search(r'action="/clients/new">(.*?)</form>', page.text, re.S)
    assert form is not None
    found = re.search(r'name="request_key" value="([^"]*)"', form.group(1))
    assert found is not None
    return {"csrf_token": csrf_for(c, "/clients"), "request_key": found.group(1)}


def test_the_page_creates_it_escapes_the_name_and_refuses_an_agent(env: Env) -> None:
    with accountant(env) as c:
        data = {**_new_form(c), "name": HOSTILE, "phone": ""}
        done = c.post("/clients/new", data=data, follow_redirects=False)
        assert done.status_code == 303 and done.headers["location"].endswith("fait=cree")
        again = c.post("/clients/new", data=data, follow_redirects=False)
        assert again.headers["location"] == done.headers["location"].replace("cree", "existe")
        shown = c.get(done.headers["location"])
        assert "<script>alert(1)" not in shown.text and "onerror=alert(2)>" not in shown.text
        assert "Client créé" in text(shown)
        listed = c.get("/clients")
        assert "<script>alert(1)" not in listed.text
        with_phone = {**_new_form(c), "name": HOSTILE, "phone": P1}
        dropped = c.post("/clients/new", data=with_phone, follow_redirects=False)
        assert dropped.headers["location"] == done.headers["location"].replace("cree", "existe_tel")
        assert "le numéro saisi n'a pas été enregistré" in text(c.get(dropped.headers["location"]))
        bad = c.post("/clients/new", data={**_new_form(c), "name": "CLIENT"})
        assert bad.status_code == 400 and "error-box" in bad.text
        no_csrf = c.post(
            "/clients/new", data={**data, "csrf_token": "", "request_key": "z" * 24},
            follow_redirects=False,
        )  # fmt: skip
        assert no_csrf.status_code == 403
    made = [x for x in rows(env, Client) if x.request_key is not None]
    assert len(made) == 1
    with env.staff_a() as s:
        refused = s.post("/clients/new", data={"csrf_token": csrf_for(s), "name": "Omicron"})
        assert refused.status_code == 403
    assert audit_events(env.db.owner_url, env.seeded.agency_a, "permission_denied")
    with env.manager_b() as b:
        assert "alert(1)" not in b.get("/clients").text
        assert b.get(f"/clients/{made[0].id}").status_code == 404

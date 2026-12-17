"""app/clients.py: what the manager and the accountant do with clients."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import audit, clients, sales
from app.clients import ClientConflict, ClientError, ClientForbidden, ClientNotFound
from app.models import AuditEvent, ClientMerge, User
from tests.client_support import NOW, P1, P2, P3, Office

KEY, KEY2 = "a" * 24, "b" * 24


@pytest.fixture
def w(session: Session) -> Office:
    return Office(session)


def attach(w: Office, sale: int, client_id: int, **kw: Any) -> int:
    current = w.client_of(sale)
    seen: dict[str, Any] = {
        "seen_version": 1,
        "seen_client": None if current is None else current.id,
        **kw,
    }
    client = clients.attach_sale(w.db, w.accountant, sale, client_id, now=NOW, **seen)
    w.db.commit()
    return client.id


def attach_new(w: Office, sale: int, name: str, phone: str = "", **kw: Any) -> int:
    fields: dict[str, Any] = {"request_key": KEY, "seen_version": 1, "seen_client": None, **kw}
    client = clients.attach_sale_to_new(
        w.db, w.accountant, sale, name=name, phone=phone, now=NOW, **fields
    )
    w.db.commit()
    return client.id


def merge(w: Office, keep: int, gone: int) -> None:
    clients.merge_clients(w.db, w.manager, keep_id=keep, merge_id=gone, now=NOW)
    w.db.commit()


def events(w: Office, kind: str) -> list[AuditEvent]:
    query = select(AuditEvent).where(AuditEvent.agency_id == w.agency_id)
    return list(w.db.scalars(query.where(AuditEvent.event_type == kind)))


# --- attaching --------------------------------------------------------------------------------


def test_a_sale_without_a_name_is_attached_to_an_existing_client(w: Office) -> None:
    client = w.found("Alpha")
    sale = w.swept(None)
    assert clients.unattached_count(w.db, w.manager) == 1
    assert attach(w, sale, client.id) == client.id
    assert clients.unattached_count(w.db, w.manager) == 0
    assert w.link(sale).chosen_by_user_id == w.accountant.id
    assert attach(w, sale, client.id) == client.id  # a double click
    assert len(events(w, audit.CLIENT_SALE_ATTACHED)) == 1


def test_a_new_client_is_created_once_per_form(w: Office) -> None:
    sale = w.swept(None)
    first = attach_new(w, sale, "Alpha", "30 00 00 01")
    assert attach_new(w, sale, "Alpha", "30 00 00 01") == first
    [client] = w.clients()
    assert (client.phone, client.edited_by_user_id) == (P1, w.accountant.id)
    other = w.swept(None)
    with pytest.raises(ClientConflict, match="déjà servi"):
        attach_new(w, other, "Beta")


def test_a_form_that_showed_something_else_is_refused(w: Office) -> None:
    alpha, beta = w.found("Alpha"), w.found("Beta")
    sale = w.swept(None)
    with pytest.raises(ClientConflict, match="changé"):
        attach(w, sale, alpha.id, seen_version=2)
    attach(w, sale, alpha.id)
    with pytest.raises(ClientConflict, match="changé"):
        attach(w, sale, beta.id, seen_client=None)
    w.db.rollback()
    assert w.link(sale).client_id == alpha.id


def test_attaching_settles_the_other_sales_that_waited_for_it(w: Office) -> None:
    w.found("Alpha", P1)
    one, two = w.swept("Alpha", P2), w.swept("Alpha", P2)
    new = attach_new(w, one, "Alpha", P2)
    assert w.sweep() == 0
    assert w.link(two).client_id == new and w.link(two).chosen_by_user_id is None


def test_a_partner_sale_or_a_voided_one_cannot_be_attached(w: Office) -> None:
    client = w.found("Alpha")
    partner_sale, voided = w.save(w.partner_data()), w.swept("Beta")
    sales.void_sale(w.db, w.manager, voided, "annulée pour le test", now=NOW)
    w.db.commit()
    assert w.sweep() == 0
    for sale in (partner_sale, voided):
        with pytest.raises(ClientConflict):
            attach(w, sale, client.id)


def test_nothing_of_another_agency_can_be_attached(session: Session) -> None:
    other = Office(session, "agence-h", 2)
    foreign_sale = other.swept("Alpha")
    [foreign] = other.clients()
    foreign_id = foreign.id
    w = Office(session)
    client, mine = w.found("Alpha").id, w.swept(None)
    for sale, target in ((foreign_sale, client), (mine, foreign_id), (mine, 999999)):
        with pytest.raises(ClientNotFound):
            clients.attach_sale(
                w.db, w.accountant, sale, target, seen_version=1, seen_client=None, now=NOW
            )


# --- name and phone ---------------------------------------------------------------------------


def test_a_client_is_renamed_and_its_phone_removed(w: Office) -> None:
    client = w.found("Alpha", P1)
    for _ in range(2):  # a double click records one change
        clients.edit_client(w.db, w.accountant, client.id, name=" Alpha  Bis", phone="", now=NOW)
    w.db.commit()
    client = w.client(client.id)
    assert (client.name, client.phone, client.code) == ("Alpha Bis", None, "CU2612-0001")
    [event] = events(w, audit.CLIENT_EDITED)
    assert event.details == {"client_id": client.id, "fields": ["name", "phone"], "undone": 0}


def test_a_phone_belongs_to_one_client(w: Office) -> None:
    w.found("Alpha", P1)
    beta = w.found("Beta")
    with pytest.raises(ClientConflict, match="CU2612-0001"):
        clients.edit_client(w.db, w.manager, beta.id, name="Beta", phone=P1, now=NOW)
    with pytest.raises(ClientConflict, match="CU2612-0001"):
        attach_new(w, w.swept(None), "Gamma", P1)


@pytest.mark.parametrize(
    ("name", "phone"), [("", ""), ("  ", ""), ("x" * 121, ""), ("client", ""), ("Alpha", "12")]
)
def test_a_bad_name_or_phone_is_refused(w: Office, name: str, phone: str) -> None:
    client = w.found("Alpha")
    with pytest.raises(ClientError):
        clients.edit_client(w.db, w.manager, client.id, name=name, phone=phone, now=NOW)


# --- merging ----------------------------------------------------------------------------------


def test_a_merge_moves_the_sales_and_is_recorded(w: Office) -> None:
    keep, gone = w.found("Alpha"), w.found("Alfa", P2)
    merge(w, keep.id, gone.id)
    merge(w, keep.id, gone.id)  # a double click
    keep, gone = w.client(keep.id), w.client(gone.id)
    assert gone.merged_into_id == keep.id and keep.phone == P2 and gone.phone == P2
    assert clients.client_sales(w.db, w.manager, keep.id).total == 2
    rows = clients.list_clients(w.db, w.manager).rows
    assert [(r.client.id, r.sale_count) for r in rows] == [(keep.id, 2)]
    [record] = w.db.scalars(select(ClientMerge))
    assert (record.merged_client_id, record.kept_client_id) == (gone.id, keep.id)
    assert record.merged_by_user_id == w.manager.id
    assert w.found("Delta").code == "CU2612-0003"  # the old code is not reused


def test_merges_stay_one_level_deep(w: Office) -> None:
    a, b, c = w.found("Alpha", P1), w.found("Beta", P2), w.found("Gamma", P3)
    merge(w, b.id, a.id)
    merge(w, c.id, b.id)
    assert {w.client(a.id).merged_into_id, w.client(b.id).merged_into_id} == {c.id}
    assert clients.client_sales(w.db, w.manager, c.id).total == 3
    assert [m.id for m in clients.merged_into(w.db, w.manager, c.id)] == [a.id, b.id]
    assert len(list(w.db.scalars(select(ClientMerge)))) == 2
    assert w.found("Alpha", P1).id == c.id  # a name and a phone of the group


def test_a_merged_client_cannot_be_used_again(w: Office) -> None:
    a, b, c = w.found("Alpha").id, w.found("Beta").id, w.found("Gamma").id
    merge(w, a, b)
    sale = w.swept(None)
    with pytest.raises(ClientConflict):
        merge(w, b, c)
    with pytest.raises(ClientConflict):
        merge(w, c, b)
    with pytest.raises(ClientConflict):
        attach(w, sale, b)
    with pytest.raises(ClientConflict):
        clients.edit_client(w.db, w.manager, b, name="Autre", phone="", now=NOW)
    with pytest.raises(ClientError):
        merge(w, a, a)


def test_clients_of_two_agencies_are_never_merged(session: Session) -> None:
    theirs = Office(session, "agence-h", 2).found("Alpha").id
    w = Office(session)
    mine = w.found("Alpha").id
    for keep, gone in ((mine, theirs), (theirs, mine)):
        with pytest.raises(ClientNotFound):
            merge(w, keep, gone)


def test_a_merge_settles_the_sales_that_hesitated_between_the_two(w: Office) -> None:
    first = w.found("Alpha", P1).id
    second = attach_new(w, w.swept("Alpha", P2), "Alpha", P2)
    sale = w.swept("Alpha")
    assert w.link(sale).status == "ambiguous"
    merge(w, first, second)
    assert w.sweep() == 0  # one client now, but it has phones and the sale none: still asked
    assert (w.link(sale).status, w.link(sale).suggested_client_id) == ("same_name", first)


# --- reading ----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "query", ["alph", "ALPHA", "CU2612-0001", "cu2612", "30000001", "30 00 00 01", "+222 30 00"]
)
def test_the_search_finds_by_name_code_and_phone(w: Office, query: str) -> None:
    client = w.found("Alpha", P1)
    rows = clients.list_clients(w.db, w.manager, query).rows
    assert [r.client.id for r in rows] == [client.id]


@pytest.mark.parametrize("query", ["%", "_", "zzz", "99"])
def test_the_search_takes_wildcards_literally(w: Office, query: str) -> None:
    w.found("Alpha", P1)
    assert clients.list_clients(w.db, w.manager, query).rows == []


def test_the_search_finds_the_kept_client_by_an_old_code(w: Office) -> None:
    keep, gone = w.found("Alpha"), w.found("Beta")
    merge(w, keep.id, gone.id)
    found = clients.list_clients(w.db, w.manager, gone.code)
    assert ([r.client.id for r in found.rows], found.total) == ([keep.id], 1)


def test_the_lists_are_paged(w: Office, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(clients, "PAGE_SIZE", 2)
    for _ in range(3):
        w.swept("Alpha", P1)
    [client] = w.clients()
    pages = [clients.client_sales(w.db, w.manager, client.id, n) for n in (1, 2)]
    assert [len(p.rows) for p in pages] == [2, 1]
    assert (pages[0].total, pages[0].pages) == (3, 2)
    assert len({line.sale_id for p in pages for line in p.rows}) == 3


def test_a_line_never_carries_the_cost(w: Office) -> None:
    client = w.found("Alpha")
    [line] = clients.client_sales(w.db, w.accountant, client.id).rows
    assert "21368" not in repr(line) and "24000" in repr(line)


# --- who, and what is recorded ----------------------------------------------------------------


def _calls(w: Office, a: User, client: int, sale: int) -> list[Callable[[], object]]:
    db = w.db
    return [
        lambda: clients.list_clients(db, a),
        lambda: clients.get_client(db, a, client),
        lambda: clients.client_sales(db, a, client),
        lambda: clients.unattached_sales(db, a),
        lambda: clients.unattached_count(db, a),
        lambda: clients.sale_line(db, a, sale),
        lambda: clients.edit_client(db, a, client, name="X", phone="", now=NOW),
        lambda: clients.attach_sale(
            db, a, sale, client, seen_version=1, seen_client=None, now=NOW
        ),
        lambda: clients.attach_sale_to_new(
            db, a, sale, name="X", phone="", request_key=KEY2, seen_version=1, seen_client=None,
            now=NOW,
        ),
        lambda: clients.merge_clients(db, a, keep_id=client, merge_id=client, now=NOW),
    ]  # fmt: skip


def test_staff_and_a_deactivated_accountant_may_do_nothing(w: Office) -> None:
    client, sale = w.found("Alpha").id, w.swept(None)
    w.accountant.is_active = False
    w.db.commit()
    for actor in (w.staff, w.accountant):
        for call in _calls(w, actor, client, sale):
            with pytest.raises(ClientForbidden):
                call()
    assert len(events(w, audit.PERMISSION_DENIED)) == 20
    assert w.client(client).name == "Alpha"


def test_the_audit_holds_no_name_and_no_phone(w: Office) -> None:
    keep = attach_new(w, w.swept(None), "Nom Secret", P1)
    gone = w.found("Autre Secret", P2).id
    clients.edit_client(w.db, w.manager, keep, name="Encore Secret", phone=P3, now=NOW)
    merge(w, keep, gone)
    text = json.dumps([e.details for e in w.db.scalars(select(AuditEvent))])
    assert "Secret" not in text
    assert not any(p.removeprefix("+222") in text for p in (P1, P2, P3))
    for kind in (audit.CLIENT_CREATED, audit.CLIENT_EDITED, audit.CLIENT_MERGED):
        assert len(events(w, kind)) == 1, kind

"""app/client_links.py: which client a direct sale belongs to, for new, old and changed sales."""

from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app import client_links, clients, sales
from app.models import Client, SaleClient, SaleVersion
from tests.client_support import NOW, P1, P2, P3, REASON, TODAY, Office, sale_data


@pytest.fixture
def w(session: Session) -> Office:
    return Office(session)


# --- matching ---------------------------------------------------------------------------------


def test_a_first_sale_creates_a_client_with_a_code(w: Office) -> None:
    client = w.found("  Client   Synth ", P1)
    assert (client.name, client.name_key, client.phone) == ("Client Synth", "client synth", P1)
    assert client.code == "CU2612-0001"
    assert client.edited_by_user_id is None


def test_codes_run_on_from_month_to_month(w: Office) -> None:
    w.found("Alpha")
    w.sell("Beta")
    client_links.sync_sales(w.db, w.agency_id, NOW + timedelta(days=31))
    w.db.commit()
    assert [c.code for c in w.clients()] == ["CU2612-0001", "CU2701-0002"]


def test_the_phone_decides_first_whatever_the_name(w: Office) -> None:
    assert w.found("Alpha", P1).id == w.found("Autre Nom", P1).id
    assert len(w.clients()) == 1


def test_the_same_name_in_another_case_or_spacing_is_the_same_client(w: Office) -> None:
    assert w.found("Alpha Beta").id == w.found(" ALPHA  beta ").id


def test_a_sale_without_a_phone_goes_to_the_only_client_of_that_name(w: Office) -> None:
    assert w.found("Alpha", P1).id == w.found("Alpha").id


def test_a_sale_with_a_phone_gives_it_to_the_client_that_had_none(w: Office) -> None:
    first = w.found("Alpha")
    second = w.found("Alpha", P1)
    assert first.id == second.id and second.phone == P1


def test_the_same_name_with_another_phone_is_left_to_the_accountant(w: Office) -> None:
    w.found("Alpha", P1)
    sale = w.swept("Alpha", P2)
    assert (w.link(sale).status, w.client_of(sale)) == ("ambiguous", None)
    assert len(w.clients()) == 1


def test_a_name_that_several_clients_have_is_left_to_the_accountant(w: Office) -> None:
    w.found("Alpha", P1)
    other = w.swept("Alpha", P2)
    clients.attach_sale_to_new(
        w.db, w.accountant, other, name="Alpha", phone=P2, request_key="k" * 24,
        seen_version=1, seen_client=None, now=NOW,
    )  # fmt: skip
    w.db.commit()
    sale = w.swept("Alpha")
    assert (w.link(sale).status, w.client_of(sale)) == ("ambiguous", None)


@pytest.mark.parametrize("name", [None, "CLIENT", " client "])
def test_client_without_a_phone_is_nobody(w: Office, name: str | None) -> None:
    sale = w.swept(name)
    assert w.link(sale).status == "no_name" and w.clients() == []


def test_client_with_a_phone_counts_by_the_phone_alone(w: Office) -> None:
    first, second = w.found("CLIENT", P1), w.found("CLIENT", P2)
    assert first.id != second.id
    assert w.link(w.swept("CLIENT")).status == "no_name"
    named = w.found("Alpha", P1)  # the same phone, with a name at last
    assert (named.id, named.name) == (first.id, "Alpha")


def test_a_partner_sale_has_no_client(w: Office) -> None:
    sale = w.save(w.partner_data())
    assert w.sweep() == 0
    assert w.link(sale).status == "not_direct" and w.clients() == []


def test_another_agency_is_another_world(session: Session) -> None:
    w = Office(session)
    mine = w.found("Alpha", P1)
    other = Office(session, "agence-h", 2)
    theirs = other.found("Alpha", P1)
    assert theirs.id != mine.id and theirs.code == "CU2612-0001"
    assert len(other.clients()) == len(w.clients()) == 1


def test_an_arabic_name_and_a_name_that_expands_are_kept(w: Office) -> None:
    assert w.found("محمد الأمين").id == w.found("محمد  الأمين").id
    assert len(w.found("ﷺ" * 120).name_key) <= 480


# --- existing sales ---------------------------------------------------------------------------


def test_sales_stored_before_are_picked_up_in_batches_and_only_once(
    w: Office, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(client_links, "BATCH", 2)
    monkeypatch.setattr(client_links, "SWEEP_BATCHES", 2)
    sold = [w.sell(f"Nom {n % 3}") for n in range(7)]
    versions = w.db.scalar(select(func.count()).select_from(SaleVersion))
    assert client_links.pending_count(w.db, w.agency_id) == 7
    assert w.sweep() == 3  # two batches of two, committed
    assert w.sweep() == 0
    before = [(w.link(s).client_id, w.link(s).sale_version) for s in sold]
    assert w.sweep() == 0  # again: nothing to do, nothing changes
    assert [(w.link(s).client_id, w.link(s).sale_version) for s in sold] == before
    assert len(w.clients()) == 3
    assert w.db.scalar(select(func.count()).select_from(SaleVersion)) == versions


def test_a_voided_sale_creates_no_client(w: Office) -> None:
    sale = w.sell("Alpha")
    sales.void_sale(w.db, w.manager, sale, REASON, now=NOW)
    w.db.commit()
    assert w.sweep() == 0 and w.clients() == []


def test_one_impossible_sale_does_not_hold_back_the_others(
    w: Office, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    bad, good = w.sell("Nom Secret", P1), w.sell("Beta")
    real = client_links._settle

    def settle(db: Session, agency_id: int, version: SaleVersion, *rest: Any) -> None:
        if version.sale_id == bad:
            raise OperationalError("Nom Secret", {"phone": P1}, Exception("Nom Secret"))
        real(db, agency_id, version, *rest)

    monkeypatch.setattr(client_links, "_settle", settle)
    with caplog.at_level(logging.INFO):
        assert w.sweep() == 0
    assert w.link(bad).status == "failed" and w.client_of(good) is not None
    assert [line.sale_id for line in clients.unattached_sales(w.db, w.manager).rows] == [bad]
    logged = " ".join(str(record.__dict__) for record in caplog.records)
    assert "could not be settled" in logged
    assert "Nom Secret" not in logged and P1 not in logged


# --- after a save -----------------------------------------------------------------------------


def test_after_a_save_only_that_sale_is_settled(w: Office) -> None:
    old, new = w.sell("Alpha"), w.sell("Beta")
    client_links.link_after_save(w.db, w.agency_id, new, NOW)
    assert w.client_of(new) is not None
    assert w.db.scalars(select(SaleClient.sale_id)).all() == [new]
    assert w.sweep() == 0 and w.client_of(old) is not None


@pytest.mark.parametrize("kind", [RuntimeError, OperationalError])
def test_a_failure_after_a_save_is_silent_and_leaves_the_sale(
    w: Office,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    kind: type[Exception],
) -> None:
    sale = w.sell("Nom Secret")
    error = (
        RuntimeError("Nom Secret")
        if kind is RuntimeError
        else OperationalError("Nom Secret", {}, Exception("Nom Secret"))
    )

    def broken(*_a: object, **_k: object) -> int:
        raise error

    with monkeypatch.context() as m, caplog.at_level(logging.INFO):
        m.setattr(client_links, "sync_sales", broken)
        client_links.link_after_save(w.db, w.agency_id, sale, NOW)
    assert "Nom Secret" not in " ".join(str(r.__dict__) for r in caplog.records)
    assert sales.get_sale_for(w.db, w.manager, sale) is not None
    assert w.sweep() == 0 and w.client_of(sale) is not None  # the next sweep finds it


# --- a sale that changes ----------------------------------------------------------------------


def test_a_price_edit_or_a_day_move_changes_nothing_even_after_a_rename(w: Office) -> None:
    sale = w.swept("Alpha", P1)
    client = w.client_of(sale)
    assert client is not None
    clients.edit_client(w.db, w.manager, client.id, name="Alpha Complet", phone=P2, now=NOW)
    w.db.commit()
    w.edit(sale, sale_data("Alpha", P1, pb="25000"))
    assert w.sweep() == 0
    sales.move_sale_day(w.db, w.manager, sale, TODAY - timedelta(days=1), REASON, now=NOW)
    w.db.commit()
    assert w.sweep() == 0
    assert w.link(sale).client_id == client.id and w.link(sale).sale_version == 3
    assert [c.name for c in w.clients()] == ["Alpha Complet"]


def test_a_typo_corrected_on_its_only_sale_corrects_the_client(w: Office) -> None:
    sale = w.swept("Alfa", P1)
    w.edit(sale, sale_data("Alpha", P2))
    assert w.sweep() == 0
    [client] = w.clients()
    assert (client.name, client.phone, client.code) == ("Alpha", P2, "CU2612-0001")
    assert w.link(sale).client_id == client.id


def test_a_sale_renamed_to_somebody_known_goes_to_them(w: Office) -> None:
    known = w.found("Beta", P2)
    sale = w.swept("Alpha")
    w.edit(sale, sale_data("beta"))
    assert w.sweep() == 0
    assert w.link(sale).client_id == known.id


def test_a_client_with_other_sales_keeps_its_name(w: Office) -> None:
    w.swept("Alpha", P1)
    sale = w.swept("Alpha", P1)
    w.edit(sale, sale_data("Gamma", P3))
    assert w.sweep() == 0
    assert [(c.name, c.phone) for c in w.clients()] == [("Alpha", P1), ("Gamma", P3)]
    client = w.client_of(sale)
    assert client is not None and client.name == "Gamma"


def test_dropping_the_phone_keeps_the_client(w: Office) -> None:
    sale = w.swept("Alpha", P1)
    client = w.client_of(sale)
    w.edit(sale, sale_data("Alpha"))
    assert w.sweep() == 0
    assert client is not None and w.link(sale).client_id == client.id
    assert w.client(client.id).phone == P1


def test_losing_the_name_detaches_the_sale(w: Office) -> None:
    sale = w.swept("Alpha")
    w.edit(sale, sale_data(None))
    assert w.sweep() == 0
    assert w.link(sale).status == "no_name"


def test_a_switch_to_a_partner_and_back(w: Office) -> None:
    sale = w.swept("Alpha", P1)
    client = w.client_of(sale)
    w.edit(sale, w.partner_data())
    assert w.sweep() == 0 and w.link(sale).status == "not_direct"
    w.edit(sale, sale_data("Alpha", P1))
    assert w.sweep() == 0
    assert client is not None and w.link(sale).client_id == client.id


def test_a_void_takes_the_sale_off_the_lists(w: Office) -> None:
    sale = w.swept("Alpha")
    client = w.client_of(sale)
    assert client is not None
    sales.void_sale(w.db, w.manager, sale, REASON, now=NOW)
    w.db.commit()
    assert w.sweep() == 0
    assert clients.client_sales(w.db, w.manager, client.id).total == 0
    assert clients.client_row(w.db, w.manager, client.id).sale_count == 0


def test_a_persons_choice_survives_edits_but_not_a_partner_sale(w: Office) -> None:
    target = w.found("Beta", P2)
    sale = w.swept("Alpha", P1)
    before = w.client_of(sale)
    assert before is not None
    clients.attach_sale(
        w.db, w.accountant, sale, target.id, seen_version=1, seen_client=before.id, now=NOW
    )
    w.db.commit()
    w.edit(sale, sale_data("Gamma", P3))
    assert w.sweep() == 0
    link = w.link(sale)
    assert (link.client_id, link.chosen_by_user_id) == (target.id, w.accountant.id)
    w.edit(sale, w.partner_data())
    assert w.sweep() == 0
    w.edit(sale, sale_data("Gamma", P3))
    assert w.sweep() == 0
    link = w.link(sale)
    assert link.client_id != target.id and link.chosen_by_user_id is None


def test_a_merged_client_is_still_found_by_its_name_and_phone(w: Office) -> None:
    keep, gone = w.found("Alpha", P1), w.found("Alfa", P2)
    clients.merge_clients(w.db, w.manager, keep_id=keep.id, merge_id=gone.id, now=NOW)
    w.db.commit()
    assert w.found("Alfa").id == keep.id
    assert w.found("Autre", P2).id == keep.id
    assert w.db.scalar(select(func.count()).select_from(Client)) == 2

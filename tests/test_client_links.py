"""app/client_links.py: which client a direct sale belongs to, for new, old and changed sales.

The rule: a link is made automatically only when nothing contradicts it; otherwise the sale waits
in « Ventes sans client » with a suggestion. Above all, the wrong-person cases: a family sharing a
phone, two people with one name, an agent typing the agency's number, a spelling confirmed once."""

from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app import client_links, clients, sales
from app.models import AgencyDetails, Client, SaleClient, SaleClientEvent, SaleVersion
from tests.client_support import NOW, P1, P2, P3, REASON, TODAY, Office, sale_data


@pytest.fixture
def w(session: Session) -> Office:
    return Office(session)


def waits(w: Office, sale: int) -> tuple[str, int | None]:
    link = w.link(sale)
    assert link.client_id is None
    return link.status, link.suggested_client_id


def confirm(w: Office, sale: int, client: Client, **kw: Any) -> None:
    """The accountant attaches the sale to ``client`` from the page."""
    link = w.link(sale)
    clients.attach_sale(
        w.db, w.accountant, sale, client.id, seen_version=link.sale_version,
        seen_client=link.client_id, now=NOW, **kw,
    )  # fmt: skip
    w.db.commit()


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


def test_the_same_name_and_phone_in_another_case_or_spacing_is_the_same_client(w: Office) -> None:
    assert w.found("Alpha Un", P1).id == w.found("  ALPHA   un ", P1).id
    assert w.found("Beta").id == w.found("beta").id  # no phone on either side


def test_a_family_sharing_a_phone_is_never_mixed_up(w: Office) -> None:
    father = w.found("Alpha Pere", P1)
    son = w.swept("Alpha Fils", P1)
    assert waits(w, son) == ("same_phone", father.id)
    assert [c.name for c in w.clients()] == ["Alpha Pere"]  # nobody new, nobody renamed
    assert w.client(father.id).phone == P1


def test_a_spelling_confirmed_once_is_recognised_next_time(w: Office) -> None:
    esma = w.found("ESMA", P1)
    first = w.swept("ESMAA", P1)
    assert waits(w, first) == ("same_phone", esma.id)
    confirm(w, first, esma)
    assert w.client_of(first) == esma and w.client(esma.id).name == "ESMA"  # the record stays
    again = w.swept("esmaa", P1)
    assert w.client_of(again) == esma and w.link(again).chosen_by_user_id is None
    elsewhere = w.swept("ESMAA", P2)  # the same spelling with another phone: somebody else
    assert w.client_of(elsewhere) != esma


def test_waiting_sales_of_the_same_pair_follow_a_confirmation(w: Office) -> None:
    esma = w.found("ESMA", P1)
    one, two = w.swept("ESMAA", P1), w.swept("ESMAA", P1)
    other = w.swept("ESMAH", P1)
    confirm(w, one, esma)
    assert w.sweep() == 0
    assert w.client_of(two) == esma
    assert waits(w, other) == ("same_phone", esma.id)  # another spelling: confirmed apart


def test_two_people_with_one_name_and_no_phone_are_one_client(w: Office) -> None:
    assert w.found("Ali Synth").id == w.found("ALI SYNTH").id


def test_a_phone_on_one_side_only_is_left_to_the_accountant(w: Office) -> None:
    ali = w.found("Ali Synth")
    with_phone = w.swept("Ali Synth", P1)
    assert waits(w, with_phone) == ("same_name", ali.id)
    assert w.client(ali.id).phone is None  # the matching never writes a phone
    known = w.found("Beta", P2)
    without = w.swept("Beta")
    assert waits(w, without) == ("same_name", known.id)
    other_phone = w.swept("Beta", P3)
    assert waits(w, other_phone) == ("same_name", known.id)


def test_a_name_that_several_clients_have_is_left_to_the_accountant(w: Office) -> None:
    w.found("Ali Synth", P1)
    sale = w.swept("Ali Synth", P2)  # same name, other phone: waits; a person makes another one
    assert waits(w, sale)[0] == "same_name"
    second = clients.attach_sale_to_new(
        w.db, w.accountant, sale, name="Ali Synth", phone=P2, request_key="k" * 24,
        seen_version=1, seen_client=None, now=NOW,
    )  # fmt: skip
    w.db.commit()
    assert second.phone == P2
    assert waits(w, w.swept("Ali Synth")) == ("ambiguous", None)


@pytest.mark.parametrize(
    "name", [None, "CLIENT", "client", "Client Direct", "PASSAGER", "X", "x.", "-", "123"]
)
def test_a_placeholder_without_a_phone_is_nobody(w: Office, name: str | None) -> None:
    sale = w.swept(name)
    assert waits(w, sale) == ("no_name", None) and w.clients() == []


def test_a_placeholder_with_a_phone_waits_and_creates_or_renames_nobody(w: Office) -> None:
    alpha = w.found("Alpha", P1)
    known = w.swept("CLIENT", P1)
    assert waits(w, known) == ("no_name", alpha.id)
    unknown = w.swept("PASSAGER", P3)
    assert waits(w, unknown) == ("no_name", None)
    assert [c.name for c in w.clients()] == ["Alpha"]


def test_the_agencys_own_numbers_identify_nobody(w: Office) -> None:
    w.db.add(
        AgencyDetails(
            agency_id=w.agency_id, phones="45 25 00 01 / +33 6 12 34 56 78",
            updated_by_user_id=w.manager.id,
        )
    )  # fmt: skip
    w.db.commit()
    for number in (w.manager.phone, w.staff.phone, "+22245250001", "+33612345678"):
        first = w.found(f"Alpha {number[-4:]}", number)
        assert first.phone is None  # the agency's number is not given to a client
        other = w.swept(f"Beta {number[-4:]}", number)
        assert w.link(other).status == "linked" and w.client_of(other) != first


def test_a_person_cannot_give_a_client_the_agencys_number(w: Office) -> None:
    client = w.found("Alpha")
    with pytest.raises(clients.ClientError, match="agence"):
        clients.edit_client(w.db, w.manager, client.id, name="Alpha", phone=w.staff.phone, now=NOW)


def test_a_partner_sale_has_no_client(w: Office) -> None:
    sale = w.save(w.partner_data())
    assert w.sweep() == 0
    assert w.link(sale).status == "not_direct" and w.clients() == []


def test_every_change_of_a_link_is_in_the_history(w: Office) -> None:
    esma = w.found("ESMA", P1)
    sale = w.swept("ESMAA", P1)
    confirm(w, sale, esma)
    w.edit(sale, w.partner_data())
    assert w.sweep() == 0
    rows = w.db.scalars(
        select(SaleClientEvent).where(SaleClientEvent.sale_id == sale).order_by(SaleClientEvent.id)
    ).all()
    seen = [(r.status, r.client_id, r.from_client_id, r.reason, r.by_user_id) for r in rows]
    assert seen == [
        ("same_phone", None, None, "first", None),
        ("linked", esma.id, None, "attached", w.accountant.id),
        ("not_direct", None, esma.id, "sale_changed", None),
    ]


def test_a_link_that_may_not_change_stays(w: Office, monkeypatch: pytest.MonkeyPatch) -> None:
    sale = w.swept("Alpha", P1)
    client = w.client_of(sale)
    other = w.found("Beta", P2)
    monkeypatch.setattr(client_links, "may_change_client", lambda *_a: False)
    w.edit(sale, w.partner_data())
    assert w.sweep() == 0 and w.client_of(sale) == client
    with pytest.raises(clients.ClientConflict):
        confirm(w, sale, other)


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


def test_a_corrected_sale_that_goes_to_somebody_else_leaves_no_phone_behind(w: Office) -> None:
    known = w.found("Beta", P2)
    sale = w.swept("Alfa", P1)
    empty = w.client_of(sale)
    assert empty is not None
    w.edit(sale, sale_data("Beta", P2))
    assert w.sweep() == 0
    assert w.client_of(sale) == known
    assert w.client(empty.id).phone is None  # M1: P1 no longer points at an empty client
    newcomer = w.swept("Gamma", P1)
    assert w.link(newcomer).status == "linked" and w.client_of(newcomer) != empty


def test_a_client_with_other_sales_keeps_its_name(w: Office) -> None:
    first = w.swept("Alpha")
    second = w.swept("Alpha")
    client = w.client_of(first)
    w.edit(second, sale_data("Alphonse"))
    assert w.sweep() == 0
    assert client is not None and w.client(client.id).name == "Alpha"
    assert w.client_of(second) != client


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


def test_a_persons_choice_does_not_survive_a_new_name_or_phone(w: Office) -> None:
    target = w.found("Beta", P2)
    sale = w.swept("Alpha", P1)
    before = w.client_of(sale)
    assert before is not None
    confirm(w, sale, target)
    w.edit(sale, sale_data("Alpha", P1, pb="25000"))  # a price: the choice stays
    assert w.sweep() == 0 and w.link(sale).chosen_by_user_id == w.accountant.id
    w.edit(sale, sale_data("Gamma", P3))  # M3: waits, the former client suggested
    assert w.sweep() == 0
    assert waits(w, sale) == ("changed", target.id)
    w.edit(sale, sale_data("Gamma", P3, pb="26000"))
    assert w.sweep() == 0 and waits(w, sale) == ("changed", target.id)  # still for a person
    w.edit(sale, w.partner_data())
    assert w.sweep() == 0 and w.link(sale).status == "not_direct"


def test_a_merged_client_is_still_found_by_its_name_and_phone(w: Office) -> None:
    gone = w.found("Alpha", P1)
    kept = w.found("Beta", P2)
    clients.merge_clients(w.db, w.manager, keep_id=kept.id, merge_id=gone.id, now=NOW)
    w.db.commit()
    assert w.client_of(w.swept("Alpha", P1)) == kept
    assert waits(w, w.swept("Gamma", P1)) == ("same_phone", kept.id)


def test_a_persons_correction_does_not_set_off_doubtful_links(w: Office) -> None:
    ali = w.found("Ali Synth")
    with_p1, with_p2 = w.swept("Ali Synth", P1), w.swept("Ali Synth", P2)
    clients.edit_client(w.db, w.manager, ali.id, name="Ali Synth", phone=P1, now=NOW)
    w.db.commit()
    assert w.sweep() == 0
    assert w.client_of(with_p1) == ali  # the same name and the same phone now
    assert waits(w, with_p2) == ("same_name", ali.id)  # another phone: still for a person
    nameless = w.swept("CLIENT", P1)
    clients.edit_client(w.db, w.manager, ali.id, name="Ali Synth Bis", phone=P1, now=NOW)
    w.db.commit()
    assert w.sweep() == 0
    assert waits(w, nameless) == ("no_name", ali.id)  # a placeholder still waits for a person
    # Nobody has its name any more, but a re-check never creates a client: it keeps waiting,
    # and the former name still suggests the renamed client.
    assert waits(w, with_p2) == ("same_name", ali.id)
    assert [c.id for c in w.clients()] == [ali.id]


def test_a_sale_that_raises_anything_does_not_break_the_page(
    w: Office, monkeypatch: pytest.MonkeyPatch
) -> None:
    bad, good = w.sell("Alpha"), w.sell("Beta")
    real = client_links._settle

    def settle(db: Session, agency_id: int, version: SaleVersion, *rest: Any) -> None:
        if version.sale_id == bad:
            raise ValueError("a broken ticket")
        real(db, agency_id, version, *rest)

    monkeypatch.setattr(client_links, "_settle", settle)
    assert w.sweep() == 0
    assert w.link(bad).status == "failed" and w.client_of(good) is not None
    assert clients.unattached_count(w.db, w.manager) == 1

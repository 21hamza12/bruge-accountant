"""A wrong confirmation can be undone (phase G1, review 3). Payments and invoices come next, so a
sale left on the wrong client would become a bill to the wrong person.

The scenario: « Fatima » buys with the phone of « Ahmed » (a family). Her sale waits « même
téléphone que Ahmed »; the accountant wrongly confirms it for Ahmed, so the pair (Fatima, Ahmed's
phone) is remembered and the next sale of Fatima goes to Ahmed by itself. Then the accountant
corrects it, in each natural way; afterwards the next sale goes to the right person, and the
earlier sales the pair linked by itself wait again. Every name is invented."""

from __future__ import annotations

from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import client_links, clients
from app.clients import ClientConflict
from app.models import (
    LINK_LINKED,
    LINK_RECHECK,
    LINK_SAME_NAME,
    LINK_SAME_PHONE,
    Client,
    ClientAlias,
    ClientAliasEvent,
    SaleClientEvent,
)
from tests.client_support import NOW, P1, P2, P3, Office, sale_data

AHMED, FATIMA = "Ahmed Synth", "Fatima Synth"


@pytest.fixture
def w(session: Session) -> Office:
    return Office(session)


def seen(w: Office, sale: int) -> dict[str, Any]:
    link = w.link(sale)
    current = w.client_of(sale)
    return {
        "seen_version": link.sale_version or 1,
        "seen_client": None if current is None else current.id,
    }


def attach(w: Office, sale: int, client: Client) -> None:
    clients.attach_sale(w.db, w.accountant, sale, client.id, now=NOW, **seen(w, sale))
    w.db.commit()


def attach_new(w: Office, sale: int, name: str, phone: str = "", key: str = "k" * 24) -> Client:
    client = clients.attach_sale_to_new(
        w.db, w.accountant, sale, name=name, phone=phone, request_key=key, now=NOW,
        **seen(w, sale),
    )  # fmt: skip
    w.db.commit()
    return client


def edit(w: Office, client: Client, name: str, phone: str) -> None:
    clients.edit_client(w.db, w.accountant, client.id, name=name, phone=phone, now=NOW)
    w.db.commit()


def aliases(w: Office) -> list[ClientAlias]:
    query = select(ClientAlias).where(ClientAlias.agency_id == w.agency_id)
    return list(
        w.db.scalars(query.order_by(ClientAlias.id).execution_options(populate_existing=True))
    )


def alias_actions(w: Office) -> list[str]:
    query = select(ClientAliasEvent.action).where(ClientAliasEvent.agency_id == w.agency_id)
    return list(w.db.scalars(query.order_by(ClientAliasEvent.id)))


def wrongly_confirmed(w: Office) -> tuple[Client, int, int]:
    """Ahmed with P1; Fatima's first sale wrongly confirmed for him; her second one then went to
    him by itself, through the remembered pair."""
    ahmed = w.found(AHMED, P1)
    first = w.swept(FATIMA, P1)
    assert w.link(first).status == LINK_SAME_PHONE
    attach(w, first, ahmed)
    second = w.swept(FATIMA, P1)
    link = w.link(second)
    assert w.client_of(second) == ahmed and link.via_alias_id is not None
    assert link.chosen_by_user_id is None
    [event] = [
        e for e in w.db.scalars(select(SaleClientEvent).where(SaleClientEvent.sale_id == second))
    ]
    assert event.reason == client_links.VIA_ALIAS
    return ahmed, first, second


def waits_again(w: Office, sale: int, former: Client, suggested: Client | None) -> None:
    link = w.link(sale)
    assert (link.status, link.client_id, link.via_alias_id) == (LINK_RECHECK, None, None)
    assert link.former_client_id == former.id  # the debt is never lost
    assert link.suggested_client_id == (None if suggested is None else suggested.id)


# --- the five corrections ---------------------------------------------------------------------


def test_removing_the_phone_of_the_wrong_client(w: Office) -> None:
    ahmed, first, second = wrongly_confirmed(w)
    edit(w, ahmed, AHMED, "")
    [pair] = aliases(w)
    assert pair.retired_at is not None and pair.retired_by_user_id == w.accountant.id
    waits_again(w, second, ahmed, ahmed)
    assert w.client_of(first) == ahmed  # a person's own choice stays, for a person to fix
    third = w.swept(FATIMA, P1)
    fatima = w.client_of(third)
    assert fatima is not None and fatima != ahmed and fatima.name == FATIMA
    assert alias_actions(w) == ["remembered", "phone_changed"]


def test_changing_the_phone_of_the_wrong_client(w: Office) -> None:
    ahmed, _, second = wrongly_confirmed(w)
    edit(w, ahmed, AHMED, "30 00 00 02")
    waits_again(w, second, ahmed, ahmed)
    assert w.client_of(w.swept(FATIMA, P1)) != ahmed


def test_attaching_to_a_new_client_moves_the_pair(w: Office) -> None:
    ahmed, first, second = wrongly_confirmed(w)
    fatima = attach_new(w, first, FATIMA)
    old, new = aliases(w)
    assert old.retired_at is not None and (new.client_id, new.retired_at) == (fatima.id, None)
    waits_again(w, second, ahmed, fatima)
    assert w.client_of(w.swept(FATIMA, P1)) == fatima
    assert alias_actions(w) == ["remembered", "moved", "remembered"]


def test_attaching_to_an_existing_client_moves_the_pair(w: Office) -> None:
    fatima = w.found(FATIMA, P2)
    ahmed, first, second = wrongly_confirmed(w)
    attach(w, first, fatima)
    waits_again(w, second, ahmed, fatima)
    assert w.client_of(w.swept(FATIMA, P1)) == fatima
    assert w.client_of(w.swept(FATIMA, P2)) == fatima


def test_forgetting_the_name(w: Office) -> None:
    ahmed, _, second = wrongly_confirmed(w)
    [pair] = clients.remembered_names(w.db, w.accountant, ahmed.id)
    assert clients.forget_name(w.db, w.accountant, ahmed.id, pair.id, now=NOW) == 1
    w.db.commit()
    assert clients.forget_name(w.db, w.accountant, ahmed.id, pair.id, now=NOW) == 0  # twice
    waits_again(w, second, ahmed, ahmed)  # « même téléphone » again: still the one suggested
    third = w.swept(FATIMA, P1)
    assert w.link(third).status == LINK_SAME_PHONE and w.client_of(third) is None
    assert clients.remembered_names(w.db, w.accountant, ahmed.id) == []
    assert alias_actions(w) == ["remembered", "forgotten"]


def test_a_merge_that_makes_the_true_owner_wins_over_the_pair(w: Office) -> None:
    """The phone was Mariem's; Mariem and Fatima turn out to be one person, whom the accountant
    merges: that client now has the very name and phone, and the owner wins over the pair."""
    mariem = w.found("Mariem Synth", P1)
    fatima = w.found(FATIMA)
    ahmed = w.found(AHMED, P2)
    first = w.swept(FATIMA, P1)
    attach(w, first, ahmed)  # wrong: a pair (Fatima, P1) for Ahmed
    second = w.swept(FATIMA, P1)
    assert w.client_of(second) == ahmed
    clients.merge_clients(w.db, w.manager, keep_id=fatima.id, merge_id=mariem.id, now=NOW)
    w.db.commit()
    waits_again(w, second, ahmed, fatima)
    assert w.client_of(w.swept(FATIMA, P1)) == fatima


def test_a_pair_moved_to_a_client_merged_later_follows_the_merge(w: Office) -> None:
    ahmed, first, _ = wrongly_confirmed(w)
    fatima = attach_new(w, first, FATIMA)
    other = w.found(FATIMA + " Bis", P3)
    clients.merge_clients(w.db, w.manager, keep_id=other.id, merge_id=fatima.id, now=NOW)
    w.db.commit()
    assert w.client_of(w.swept(FATIMA, P1)) == other
    [pair] = clients.remembered_names(w.db, w.accountant, other.id)
    assert pair.client_id == fatima.id  # read through the merge, and forgotten from the kept one
    clients.forget_name(w.db, w.accountant, other.id, pair.id, now=NOW)
    w.db.commit()
    assert w.client_of(w.swept(FATIMA, P1)) is None
    assert ahmed.id not in {a.client_id for a in aliases(w) if a.retired_at is None}


def test_detaching_a_sale_puts_it_back_to_be_checked(w: Office) -> None:
    ahmed, first, _ = wrongly_confirmed(w)
    assert clients.detach_sale(w.db, w.accountant, first, now=NOW, **seen(w, first)) == ahmed.id
    w.db.commit()
    waits_again(w, first, ahmed, ahmed)
    again = clients.detach_sale(
        w.db, w.accountant, first, now=NOW, seen_version=w.link(first).sale_version,
        seen_client=ahmed.id,
    )  # fmt: skip
    assert again == ahmed.id  # twice
    assert w.sweep() == 0 and w.link(first).status == LINK_RECHECK  # the matching leaves it
    # this sale, and the one the forgotten pair had linked by itself
    assert clients.waiting_from(w.db, w.accountant, ahmed.id) == 2
    with pytest.raises(ClientConflict):
        clients.detach_sale(w.db, w.accountant, first, now=NOW, seen_version=1, seen_client=None)


@pytest.mark.parametrize("which", [1, 2])
def test_detaching_a_sale_forgets_the_pair_that_misled(w: Office, which: int) -> None:
    """Whether she detaches the sale she confirmed or the one the pair linked: nothing more goes
    to the wrong client by itself."""
    ahmed, first, second = wrongly_confirmed(w)
    sale = (first, second)[which - 1]
    clients.detach_sale(w.db, w.accountant, sale, now=NOW, **seen(w, sale))
    w.db.commit()
    waits_again(w, sale, ahmed, ahmed)
    waits_again(w, second, ahmed, ahmed)
    third = w.swept(FATIMA, P1)
    assert w.client_of(third) is None and w.link(third).status == LINK_SAME_PHONE
    assert alias_actions(w) == ["remembered", "forgotten"]


def test_detaching_a_sale_leaves_the_pair_of_another_client(w: Office) -> None:
    ahmed, first, _ = wrongly_confirmed(w)
    own = w.swept(AHMED, P1)  # his own name and phone: no pair is involved
    clients.detach_sale(w.db, w.accountant, own, now=NOW, **seen(w, own))
    w.db.commit()
    assert [a.retired_at for a in aliases(w)] == [None]
    assert w.client_of(first) == ahmed and w.client_of(w.swept(FATIMA, P1)) == ahmed


# --- the owner wins, and the history ------------------------------------------------------------


def test_the_owner_of_the_very_name_and_phone_wins_over_a_pair(w: Office) -> None:
    ahmed, first, second = wrongly_confirmed(w)
    fatima = w.found(FATIMA)
    edit(w, ahmed, AHMED, "")
    edit(w, fatima, FATIMA, "30 00 00 01")  # Fatima's own phone now: she owns the pair
    assert w.client_of(w.swept(FATIMA, P1)) == fatima
    assert w.client_of(first) == ahmed  # a person's choice: for a person to correct


def test_giving_the_true_owner_the_name_withdraws_a_live_pair(w: Office) -> None:
    """The pair (Fatima, P1) is remembered for Ahmed; Mariem has P1 and the accountant renames
    her Fatima: she is the owner of the very pair, and the pair is withdrawn at once."""
    mariem = w.found("Mariem Synth", P1)
    ahmed = w.found(AHMED, P2)
    first = w.swept(FATIMA, P1)
    attach(w, first, ahmed)
    second = w.swept(FATIMA, P1)
    edit(w, mariem, FATIMA, "30 00 00 01")
    waits_again(w, second, ahmed, mariem)
    assert w.client_of(w.swept(FATIMA, P1)) == mariem


def test_the_pairs_history_is_append_only_and_holds_ids(w: Office) -> None:
    ahmed, first, _ = wrongly_confirmed(w)
    attach_new(w, first, FATIMA)
    events = list(w.db.scalars(select(ClientAliasEvent).order_by(ClientAliasEvent.id)))
    assert [(e.action, e.by_user_id) for e in events] == [
        ("remembered", w.accountant.id), ("moved", w.accountant.id),
        ("remembered", w.accountant.id),
    ]  # fmt: skip
    assert events[0].client_id == events[1].client_id == ahmed.id


def test_a_sale_whose_client_may_no_longer_change_stays_when_a_pair_goes(
    w: Office, monkeypatch: pytest.MonkeyPatch
) -> None:
    ahmed, _, second = wrongly_confirmed(w)
    monkeypatch.setattr(client_links, "may_change_client", lambda db, agency, sale: sale != second)
    edit(w, ahmed, AHMED, "")
    assert w.link(second).status == LINK_LINKED and w.client_of(second) == ahmed


# --- a rename never makes a duplicate ----------------------------------------------------------


def test_renaming_a_client_does_not_create_one_from_the_sales_waiting_for_it(w: Office) -> None:
    ahmed = w.found(AHMED)
    waiting = w.swept(AHMED, P2)
    assert w.link(waiting).status == LINK_SAME_NAME
    edit(w, ahmed, AHMED + " Salem", "")
    assert w.sweep() == 0
    link = w.link(waiting)
    assert (link.status, link.suggested_client_id) == (LINK_SAME_NAME, ahmed.id)
    assert [c.id for c in w.clients()] == [ahmed.id]
    later = w.swept(AHMED)  # the former name is remembered: it suggests him, never a new client
    assert (w.link(later).status, w.link(later).suggested_client_id) == (LINK_SAME_NAME, ahmed.id)
    assert [c.id for c in w.clients()] == [ahmed.id]
    [former] = clients.remembered_names(w.db, w.accountant, ahmed.id)
    assert (former.name, former.phone) == (AHMED, None)


def test_renaming_back_forgets_the_former_name(w: Office) -> None:
    ahmed = w.found(AHMED)
    edit(w, ahmed, AHMED + " Salem", "")
    edit(w, ahmed, AHMED, "")
    [former] = clients.remembered_names(w.db, w.accountant, ahmed.id)
    assert former.name == AHMED + " Salem"
    assert alias_actions(w) == ["former_name", "renamed", "former_name"]


# --- a debt never vanishes while a sale waits --------------------------------------------------


def test_a_waiting_sale_keeps_its_former_client_however_often_it_changes(w: Office) -> None:
    alpha = w.found("Alpha Synth", P1)
    sale = w.swept("Alpha Synth", P1)
    assert w.client_of(sale) == alpha and w.link(sale).former_client_id is None
    for name, phone in (("Beta Synth", P1), (None, P1), (None, None), ("Alpha Synth", P3)):
        w.edit(sale, sale_data(name, phone))
        assert w.sweep() == 0
        link = w.link(sale)
        assert link.client_id is None and link.former_client_id == alpha.id, (name, phone)
        assert clients.waiting_from(w.db, w.accountant, alpha.id) == 1
    w.edit(sale, sale_data("Alpha Synth", P1))
    assert w.sweep() == 0
    assert w.client_of(sale) == alpha and w.link(sale).former_client_id is None
    assert clients.waiting_from(w.db, w.accountant, alpha.id) == 0


def test_the_former_client_is_read_through_a_merge(w: Office) -> None:
    alpha, beta = w.found("Alpha Synth", P1), w.found("Beta Synth", P2)
    sale = w.swept("Alpha Synth", P1)
    w.edit(sale, sale_data(None, P1))
    assert w.sweep() == 0
    clients.merge_clients(w.db, w.manager, keep_id=beta.id, merge_id=alpha.id, now=NOW)
    w.db.commit()
    assert clients.waiting_from(w.db, w.accountant, beta.id) == 1


def test_correcting_a_client_in_place_asks_may_change_client(
    w: Office, monkeypatch: pytest.MonkeyPatch
) -> None:
    sale = w.swept("Alpah Synth", P1)  # a typo: the client made by this sale alone
    [client] = w.clients()
    asked: list[int] = []

    def frozen(db: Session, agency_id: int, sale_id: int) -> bool:
        asked.append(sale_id)
        return False

    monkeypatch.setattr(client_links, "may_change_client", frozen)
    w.edit(sale, sale_data("Alpha Synth", P1))
    assert w.sweep() == 0
    assert sale in asked
    assert [(c.name, c.phone) for c in w.clients()] == [("Alpah Synth", P1)]
    assert w.client_of(sale) == client

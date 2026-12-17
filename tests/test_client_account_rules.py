"""Client accounts (phase G2): the rules that keep money from being given back twice or kept on
the wrong person, through the real services on the database of the run (SQLite locally,
Postgres in CI). Each test is a way the first G2 lost money. Every name is invented."""

from __future__ import annotations

import secrets
from decimal import Decimal
from typing import Any

import pytest

from app import client_accounts as ca
from app import client_links, clients, sales
from app.client_accounts import AccountConflict
from app.db import make_engine, make_session_factory
from app.models import LINK_LINKED, LINK_NOT_DIRECT
from app.sales import TicketInput
from tests.client_support import NOW, P1, P2, Office, sale_data
from tests.conftest import migrate

D = Decimal


@pytest.fixture
def office(db_url: str) -> Any:
    migrate(db_url)
    engine = make_engine(db_url)
    with make_session_factory(engine)() as s:
        yield Office(s)
    engine.dispose()


def key() -> str:
    return secrets.token_urlsafe(24)


def pay(w: Office, client_id: int, amount: str, *chosen: int) -> Any:
    written = ca.record_payment(
        w.db, w.accountant, client_id, amount=amount, method="cash",
        received_by_user_id=w.accountant.id, request_key=key(), chosen=chosen, now=NOW,
    )  # fmt: skip
    w.db.commit()
    return written


def refund(w: Office, client_id: int, amount: str, who: Any = None, **kw: Any) -> Any:
    written = ca.request_refund(
        w.db, who or w.accountant, client_id, amount=amount, method="cash",
        reason="billet annulé par la compagnie", request_key=key(), now=NOW, **kw,
    )  # fmt: skip
    w.db.commit()
    return written


def refused(w: Office, match: str, client_id: int, amount: str, **kw: Any) -> None:
    with pytest.raises(AccountConflict, match=match):
        refund(w, client_id, amount, **kw)
    w.db.rollback()


def approve(w: Office, refund_id: int, **kw: Any) -> Any:
    written = ca.decide(w.db, w.manager, decision="approve", refund_id=refund_id, now=NOW, **kw)
    w.db.commit()
    return written


def account(w: Office, client_id: int) -> ca.ClientAccount:
    return ca.get_account(w.db, w.accountant, client_id)


def cash(pb: str) -> Any:
    return sale_data("Alpha Client", P1, pb=pb, payment_method="cash")


def with_cancelled_ticket() -> tuple[TicketInput, ...]:
    return (
        TicketInput(
            doc_number="3949100001", airline="199", total_doc="21368", pax_name="SYNTH/ONE",
            pax_type="ADT", rloc="ABC123", trnc="TKTT",
        ),
        TicketInput(
            doc_number="3949100002", airline="199", total_doc="21368", pax_name="SYNTH/TWO",
            pax_type="ADT", rloc="ABC123", trnc="CANX",
        ),
    )  # fmt: skip


# --- 1. cash given back at the counter --------------------------------------------------------


def test_cash_given_back_on_a_sale_never_exceeds_what_was_received_and_is_no_longer_due(
    office: Office,
) -> None:
    """The review's case: a 7 000 cash sale was refunded 7 000 three times."""
    a = office.swept("Alpha Client", P1, pb="7000", payment_method="cash")
    cid = office.client_of(a).id  # type: ignore[union-attr]
    refused(office, "corrigez d'abord le P.B", cid, "7000", who=office.manager, sale_id=a)
    office.edit(a, cash("3000"))  # one ticket of two goes back: 4 000 is due back
    office.sweep()
    waiting = refund(office, cid, "3000", sale_id=a)  # the accountant's: it waits
    assert waiting.row.needs_approval
    # counted and waiting together: only 1 000 is left
    refused(office, "cette vente : 1.000 MRU", cid, "1001", who=office.manager, sale_id=a)
    refund(office, cid, "1000", who=office.manager, sale_id=a)
    refused(office, "cette vente : 0 MRU", cid, "1", who=office.manager, sale_id=a)
    approve(office, waiting.row.id)
    acc = account(office, cid)
    assert acc.balance == 0 and acc.totals.counter_refunds_total == D("4000")


def test_a_counter_refund_is_checked_again_when_the_manager_approves(office: Office) -> None:
    """The review's case: asked on a cash sale, the sale then switched to « Crédit », then
    approved: the client owed 7 000 and had 7 000 back."""
    a = office.swept("Alpha Client", P1, pb="7000", payment_method="cash")
    cid = office.client_of(a).id  # type: ignore[union-attr]
    office.edit(a, cash("0.01"))
    office.sweep()
    asked = refund(office, cid, "6999.99", sale_id=a)
    office.edit(a, sale_data("Alpha Client", P1, pb="7000", payment_method="credit"))
    office.sweep()
    [item] = ca.waiting_items(office.db, office.manager, explain=True)
    assert item.blocked is not None and "crédit" in item.blocked
    with pytest.raises(AccountConflict, match="à crédit"):
        approve(office, asked.row.id)
    office.db.rollback()
    assert account(office, cid).balance == D("7000.00")  # owes it, and got nothing back
    # the P.B put back up while paid at the counter: nothing is due back any more either
    office.edit(a, cash("7000"))
    office.sweep()
    with pytest.raises(AccountConflict, match="cette vente : 0 MRU"):
        approve(office, asked.row.id)
    office.db.rollback()


def test_cash_given_back_beyond_what_is_due_is_owed_again_when_the_price_goes_back_up(
    office: Office,
) -> None:
    a = office.swept("Alpha Client", P1, pb="7000", payment_method="cash")
    cid = office.client_of(a).id  # type: ignore[union-attr]
    office.edit(a, cash("3000"))
    office.sweep()
    refund(office, cid, "4000", who=office.manager, sale_id=a)
    assert account(office, cid).balance == 0
    office.edit(a, cash("7000"))  # the correction was wrong: 7 000 after all
    office.sweep()
    acc = account(office, cid)
    line = acc.line(a)
    assert acc.balance == D("4000.00") and line is not None and line.counter_excess == D("4000")


def test_cash_given_back_then_the_sale_switched_to_credit_is_owed_back(office: Office) -> None:
    a = office.swept("Alpha Client", P1, pb="7000", payment_method="cash")
    cid = office.client_of(a).id  # type: ignore[union-attr]
    office.edit(a, cash("3000"))
    office.sweep()
    refund(office, cid, "4000", who=office.manager, sale_id=a)
    office.edit(a, sale_data("Alpha Client", P1, pb="3000", payment_method="credit"))
    office.sweep()
    assert account(office, cid).balance == D("7000.00")  # 3 000 on credit + 4 000 given back


def test_a_counter_refund_on_a_voided_or_partner_sale_is_refused(office: Office) -> None:
    """The rule gives what was received (nothing is kept any more), but the sale is no longer
    on the client's account: it is refused here, and so is one waiting since before."""
    a = office.swept("Alpha Client", P1, pb="7000", payment_method="cash")
    office.swept("Alpha Client", P1, pb="1000")  # keeps the client when « a » leaves it
    cid = office.client_of(a).id  # type: ignore[union-attr]
    office.edit(a, cash("2000"))
    office.sweep()
    asked = refund(office, cid, "5000", sale_id=a)
    sales.void_sale(office.db, office.manager, a, "annulée pour le test", now=NOW)
    office.db.commit()
    refused(office, "n'est plus sur le compte", cid, "1", who=office.manager, sale_id=a)
    with pytest.raises(AccountConflict, match="n'est plus sur le compte"):
        approve(office, asked.row.id)
    office.db.rollback()


# --- 2. no credit refund while a price waits --------------------------------------------------


def test_no_credit_is_given_back_while_a_sale_waits_for_its_price(office: Office) -> None:
    """The review's case: 40 000 paid on a sale holding a cancelled ticket looked like credit,
    was refunded, and once the price was corrected to 20 000 the client owed 20 000."""
    a = office.swept("Alpha Client", P1, pb="40000")
    cid = office.client_of(a).id  # type: ignore[union-attr]
    pay(office, cid, "40000")
    tickets = with_cancelled_ticket()
    office.edit(a, sale_data("Alpha Client", P1, pb="40000", tickets=tickets))
    office.sweep()
    acc = account(office, cid)
    assert acc.totals.credit == D("40000.00") and acc.available_credit == 0
    refused(office, "Corrigez d'abord le prix de la vente du", cid, "40000", who=office.manager)
    refused(office, "3949100001, 3949100002", cid, "1", who=office.manager)
    office.edit(a, sale_data("Alpha Client", P1, pb="20000", tickets=tickets[:1]))
    office.sweep()
    assert account(office, cid).available_credit == D("20000.00")  # now it is real


def test_a_credit_refund_waiting_is_refused_if_a_price_starts_to_wait(office: Office) -> None:
    a = office.swept("Alpha Client", P1, pb="30000")
    cid = office.client_of(a).id  # type: ignore[union-attr]
    pay(office, cid, "40000")
    asked = refund(office, cid, "10000")
    office.edit(a, sale_data("Alpha Client", P1, pb="30000", tickets=with_cancelled_ticket()))
    office.sweep()
    with pytest.raises(AccountConflict, match="Corrigez d'abord le prix"):
        approve(office, asked.row.id)
    office.db.rollback()


def test_a_cash_sale_waiting_for_its_price_gives_nothing_back_at_the_counter(
    office: Office,
) -> None:
    a = office.swept("Alpha Client", P1, pb="40000", payment_method="cash")
    cid = office.client_of(a).id  # type: ignore[union-attr]
    office.edit(
        a,
        sale_data(
            "Alpha Client", P1, pb="20000", payment_method="cash",
            tickets=with_cancelled_ticket(),
        ),
    )  # fmt: skip
    office.sweep()
    refused(office, "Corrigez d'abord le prix de cette vente", cid, "1", sale_id=a)
    # « Comptes clients » counts it too (decision 31), cash or not
    rows = ca.account_list(office.db, office.accountant).rows
    assert [(r.client.id, r.to_correct) for r in rows] == [(cid, 1)]


# --- 3. a ticked sale edited is matched again once the tick goes ------------------------------


def test_a_ticked_sale_renamed_goes_to_its_person_once_the_tick_is_withdrawn(
    office: Office,
) -> None:
    a = office.swept("Alpha Client", P1, pb="10000")
    office.swept("Alpha Client", P1, pb="5000")  # Alpha is more than this one sale
    cid = office.client_of(a).id  # type: ignore[union-attr]
    w = pay(office, cid, "1000", a)
    office.edit(a, sale_data("Beta Autre", P2, pb="10000"))
    office.sweep()
    assert office.link(a).client_id == cid  # frozen while the tick stands
    ca.withdraw_choice(office.db, office.accountant, w.row.id, a, now=NOW)
    office.db.commit()
    office.sweep()
    link = office.link(a)
    beta = office.client_of(a)
    assert link.status == LINK_LINKED and beta is not None and beta.id != cid
    assert beta.name == "Beta Autre"
    assert account(office, cid).sale(a) is None and account(office, beta.id).sale(a) is not None


def test_a_ticked_sale_turned_partner_counts_nowhere_and_is_unlinked_once_released(
    office: Office,
) -> None:
    a = office.swept("Alpha Client", P1, pb="10000")
    office.swept("Alpha Client", P1, pb="5000")
    cid = office.client_of(a).id  # type: ignore[union-attr]
    w = pay(office, cid, "1000", a)
    office.edit(a, office.partner_data())
    office.sweep()
    # meanwhile: still linked (frozen), but a partner sale is never on a client's account;
    # the tick is ignored and the 1 000 pays the other sale
    acc = account(office, cid)
    assert acc.sale(a) is None and acc.balance == D("4000.00")
    assert office.link(a).status == LINK_LINKED
    ca.request_cancellation(
        office.db, office.manager, w.row.id, reason="saisi par erreur", request_key=key(),
        now=NOW,
    )  # fmt: skip
    office.db.commit()
    office.sweep()
    link = office.link(a)
    assert link.status == LINK_NOT_DIRECT and link.client_id is None


def test_an_unchanged_ticked_sale_keeps_its_client_once_released(office: Office) -> None:
    a = office.swept("Alpha Client", P1, pb="10000")
    cid = office.client_of(a).id  # type: ignore[union-attr]
    w = pay(office, cid, "1000", a)
    ca.withdraw_choice(office.db, office.accountant, w.row.id, a, now=NOW)
    office.db.commit()
    assert office.sweep() == 0
    assert office.link(a).client_id == cid


# --- 4. a paid credit sale that moved ----------------------------------------------------------


@pytest.mark.parametrize("how", ["method", "voided", "partner"])
def test_a_paid_credit_sale_that_moved_shows_its_credit_and_needs_the_managers_word(
    office: Office, how: str
) -> None:
    a = office.swept("Alpha Client", P1, pb="10000")
    cid = office.client_of(a).id  # type: ignore[union-attr]
    paid = pay(office, cid, "10000", a)
    if how == "method":
        office.edit(a, cash("10000"))
    elif how == "voided":
        sales.void_sale(office.db, office.manager, a, "annulée pour le test", now=NOW)
        office.db.commit()
    else:
        ca.withdraw_choice(office.db, office.accountant, paid.row.id, a, now=NOW)
        office.db.commit()
        office.edit(a, office.partner_data())
    office.sweep()
    acc = account(office, cid)
    assert acc.totals.credit == D("10000.00") and acc.moved_credit == D("10000.00")
    [moved] = acc.moved
    assert (moved.sale_id, moved.why) == (a, how)
    assert acc.moved_on(paid.row.id) == [(moved, D("10000.00"))]
    refused(office, "vient d'une vente à crédit déjà payée", cid, "10000")  # the accountant
    refused(office, "en le confirmant", cid, "10000", who=office.manager)
    done = refund(office, cid, "10000", who=office.manager, confirm_moved=True)
    assert done.created and account(office, cid).balance == 0


def test_a_waiting_credit_refund_needs_the_confirmation_if_a_sale_moved_since(
    office: Office,
) -> None:
    a = office.swept("Alpha Client", P1, pb="10000")
    cid = office.client_of(a).id  # type: ignore[union-attr]
    pay(office, cid, "12000")
    asked = refund(office, cid, "2000")
    office.edit(a, cash("10000"))
    office.sweep()
    [item] = ca.waiting_items(office.db, office.manager, explain=True)
    assert item.needs_confirm and item.blocked is None
    with pytest.raises(AccountConflict, match="en le confirmant"):
        approve(office, asked.row.id)
    office.db.rollback()
    approve(office, asked.row.id, confirm_moved=True)
    assert account(office, cid).balance == D("-10000.00")


# --- 5. what only waits is marked ---------------------------------------------------------------


def test_a_sale_counted_only_because_it_waits_is_marked_provisional(office: Office) -> None:
    a = office.swept("Alpha Client", P1, pb="10000")
    b = office.swept("Alpha Client", P1, pb="5000")
    cid = office.client_of(a).id  # type: ignore[union-attr]
    seen = office.link(b).sale_version
    clients.detach_sale(office.db, office.manager, b, seen_version=seen, seen_client=cid, now=NOW)
    office.db.commit()
    acc = account(office, cid)
    line_a, line_b = acc.line(a), acc.line(b)
    assert line_a is not None and not line_a.provisional
    assert line_b is not None and line_b.provisional and line_b.remaining == D("5000")
    assert [s.sale_id for s in acc.provisional] == [b]
    assert ca.money_on_sales(office.db, office.agency_id, [a, b]) == {}
    pay(office, cid, "12000")
    assert ca.money_on_sales(office.db, office.agency_id, [a, b]) == {
        a: D("10000.00"),
        b: D("2000.00"),
    }


# --- 8. a cancellation that leaves the client owing --------------------------------------------


def test_a_cancellation_says_when_its_money_was_already_given_back(office: Office) -> None:
    a = office.swept("Alpha Client", P1, pb="1000")
    cid = office.client_of(a).id  # type: ignore[union-attr]
    p = pay(office, cid, "3000")
    refund(office, cid, "2000", who=office.manager)
    ca.request_cancellation(
        office.db, office.accountant, p.row.id, reason="saisi par erreur", request_key=key(),
        now=NOW,
    )  # fmt: skip
    office.db.commit()
    [item] = ca.waiting_items(office.db, office.manager, explain=True)
    assert item.kind == "cancellation" and item.owed_after == D("2000.00")
    assert client_links.may_change_client(office.db, office.agency_id, a)

"""Client accounts (phase G2): the rules that keep money from being given back twice or kept on
the wrong person, through the real services on the database of the run (SQLite locally,
Postgres in CI). Each test is a way the first G2 lost money. Every name is invented."""

from __future__ import annotations

import secrets
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import select

from app import client_accounts as ca
from app import client_links, clients, sales
from app.client_accounts import AccountConflict, AccountForbidden
from app.db import make_engine, make_session_factory
from app.models import LINK_LINKED, LINK_NOT_DIRECT, AuditEvent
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


def cash(pb: str, **kw: Any) -> Any:
    return sale_data("Alpha Client", P1, pb=pb, payment_method="cash", **kw)


def ticket(n: int, trnc: str = "TKTT") -> TicketInput:
    return TicketInput(
        doc_number=f"39492{n:05d}", airline="199", total_doc="21368", pax_name=f"SYNTH/P{n}",
        pax_type="ADT", rloc="ABC123", trnc=trnc,
    )  # fmt: skip


def answer(w: Office, client_id: int, sale_id: int, said: str, who: Any = None, **kw: Any) -> Any:
    """A person's answer on a sale whose counter history contradicts itself, on the doubt the
    account shows."""
    line = account(w, client_id).line(sale_id)
    assert line is not None and line.counter_doubt is not None
    written = ca.answer_counter(
        w.db, who or w.accountant, client_id, sale_id, answer=said, seen=line.counter_doubt.seen,
        request_key=kw.pop("request_key", None) or key(), now=NOW, **kw,
    )  # fmt: skip
    w.db.commit()
    return written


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


def test_cash_given_back_then_the_price_raised_again_is_a_doubt_not_a_debt(
    office: Office,
) -> None:
    """Review 2, C (and the old « owed again » rule): 4 000 went back once the P.B was 3 000,
    then the P.B is put back to 7 000, still paid at the counter. Either the client paid the
    4 000 again at the counter (nothing owed) or it did not (4 000 owed): the app does not
    know, so it owes nothing plainly, shows the doubt, and a person answers."""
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
    assert line is not None and line.provisional and line.counter_excess == 0
    assert acc.balance == 0
    doubt = line.counter_doubt
    assert doubt is not None and (doubt.kind, doubt.excess, doubt.answer) == (
        "raised",
        D(4000),
        None,
    )
    answer(office, cid, a, "owed")
    acc = account(office, cid)
    line = acc.line(a)
    assert acc.balance == D("4000.00") and line is not None and not line.provisional
    assert line.counter_excess == D("4000")
    answer(office, cid, a, "received", who=office.manager)  # a later answer replaces it
    assert account(office, cid).balance == 0


def test_a_ticket_added_after_a_counter_refund_is_a_doubt_not_a_debt(office: Office) -> None:
    """Review 2, C: 1 000 cash for two tickets; one cancelled, P.B 500, 500 given back; then a
    ticket is added to the same sale, P.B 1 100, paid in cash. The truth is nothing owed."""
    a = office.swept(
        "Alpha Client", P1, pb="1000", payment_method="cash", tickets=(ticket(11), ticket(12))
    )
    cid = office.client_of(a).id  # type: ignore[union-attr]
    office.edit(a, cash("500", tickets=(ticket(11),)))
    office.sweep()
    refund(office, cid, "500", who=office.manager, sale_id=a)
    office.edit(a, cash("1100", tickets=(ticket(11), ticket(13))))
    office.sweep()
    acc = account(office, cid)
    line = acc.line(a)
    assert acc.balance == 0 and line is not None and line.provisional
    assert line.counter_doubt is not None and line.counter_doubt.excess == D(500)
    [row] = ca.account_list(office.db, office.accountant).rows
    assert row.doubts == 1
    answer(office, cid, a, "received")  # the new price was paid at the counter
    acc = account(office, cid)
    assert acc.balance == 0 and not acc.line(a).provisional  # type: ignore[union-attr]
    assert ca.account_list(office.db, office.accountant).rows == []


def test_a_sale_paid_at_the_counter_then_put_on_credit_waits_for_a_persons_answer(
    office: Office,
) -> None:
    """Review 2, A: 1 000 paid in cash; P.B corrected to 600 and 400 given back; then the sale
    goes to « Crédit » at 800. 200 is owed if the cash was real, 1 200 if not. Until a person
    says which, the app counts what the sale says now (800), never turns the 400 into a debt,
    and leaves the line out of reminders."""
    a = office.swept("Alpha Client", P1, pb="1000", payment_method="cash")
    cid = office.client_of(a).id  # type: ignore[union-attr]
    office.edit(a, cash("600"))
    office.sweep()
    refund(office, cid, "400", who=office.manager, sale_id=a)
    office.edit(a, sale_data("Alpha Client", P1, pb="800", payment_method="credit"))
    office.sweep()
    acc = account(office, cid)
    line = acc.line(a)
    assert acc.balance == D("800.00") and line is not None and line.provisional
    doubt = line.counter_doubt
    assert doubt is not None
    assert (doubt.kind, doubt.received, doubt.given, doubt.answer) == (
        "credit", D(1000), D(400), None,
    )  # fmt: skip
    assert not [x for x in acc.totals.lines if x.kind == "refund"]
    [row] = ca.account_list(office.db, office.accountant).rows
    assert row.doubts == 1
    answer(office, cid, a, "received")  # the accountant: the 1 000 was really received
    acc = account(office, cid)
    line = acc.line(a)
    assert acc.balance == D("200.00") and line is not None and not line.provisional
    assert ca.account_list(office.db, office.accountant).rows[0].doubts == 0
    answer(office, cid, a, "owed", who=office.manager)  # nothing was received after all
    acc = account(office, cid)
    assert acc.balance == D("1200.00") and not acc.line(a).provisional  # type: ignore[union-attr]
    events = office.db.scalars(
        select(AuditEvent).where(AuditEvent.event_type == "client_counter_answered")
    ).all()
    assert len(events) == 2 and events[0].details["sale_id"] == a
    assert "Alpha" not in str([e.details for e in events])
    # the sale changes again: the answer no longer covers it, the doubt is back
    office.edit(a, sale_data("Alpha Client", P1, pb="900", payment_method="credit"))
    office.sweep()
    acc = account(office, cid)
    assert acc.balance == D("900.00") and acc.line(a).provisional  # type: ignore[union-attr]


def test_an_answer_needs_the_doubt_it_was_shown(office: Office) -> None:
    a = office.swept("Alpha Client", P1, pb="1000", payment_method="cash")
    cid = office.client_of(a).id  # type: ignore[union-attr]
    with pytest.raises(AccountConflict, match="plus rien à vérifier"):
        ca.answer_counter(
            office.db, office.accountant, cid, a, answer="received", seen="credit:1000:0:1000",
            request_key=key(), now=NOW,
        )  # fmt: skip
    office.db.rollback()
    office.edit(a, sale_data("Alpha Client", P1, pb="1000", payment_method="credit"))
    office.sweep()
    seen = account(office, cid).line(a).counter_doubt.seen  # type: ignore[union-attr]
    office.edit(a, sale_data("Alpha Client", P1, pb="1200", payment_method="credit"))
    office.sweep()
    with pytest.raises(AccountConflict, match="a changé"):
        ca.answer_counter(
            office.db, office.accountant, cid, a, answer="received", seen=seen,
            request_key=key(), now=NOW,
        )  # fmt: skip
    office.db.rollback()
    with pytest.raises(AccountForbidden):
        ca.answer_counter(
            office.db, office.staff, cid, a, answer="received", seen=seen, request_key=key(),
            now=NOW,
        )  # fmt: skip
    office.db.rollback()
    same = key()
    first = answer(office, cid, a, "received", request_key=same)
    again = answer(office, cid, a, "received", request_key=same)
    assert first.created and not again.created and again.row.id == first.row.id


def test_cash_is_given_back_on_a_sale_whose_tickets_are_all_cancelled_then_voided(
    office: Office,
) -> None:
    """Review 2, B: the main case of decision 31. A cash sale whose only ticket is cancelled
    keeps nothing: what it said was received at the counter may go back, while its price
    waits, at P.B 0, and once it is voided; never more than was received."""
    a = office.swept("Alpha Client", P1, pb="1000", payment_method="cash", tickets=(ticket(21),))
    office.swept("Alpha Client", P1, pb="300")  # keeps the client when « a » leaves it
    cid = office.client_of(a).id  # type: ignore[union-attr]
    office.edit(a, cash("1000", tickets=(ticket(21, "CANX"),)))
    office.sweep()
    refused(office, "cette vente : 1.000 MRU", cid, "1001", who=office.manager, sale_id=a)
    refund(office, cid, "600", who=office.manager, sale_id=a)
    office.edit(a, cash("0", tickets=(ticket(21, "CANX"),)))
    office.sweep()
    refund(office, cid, "300", who=office.manager, sale_id=a)
    sales.void_sale(office.db, office.manager, a, "annulée pour le test", now=NOW)
    office.db.commit()
    acc = account(office, cid)
    [voided] = acc.voided
    assert voided.sale_id == a and acc.counter_room(voided) == D(100)
    assert acc.given_back(a) == D(900)
    asked = refund(office, cid, "100", sale_id=a)  # the accountant's waits, then is approved
    refused(office, "cette vente : 0 MRU", cid, "1", who=office.manager, sale_id=a)
    approve(office, asked.row.id)
    acc = account(office, cid)
    assert acc.balance == D("300.00") and acc.totals.counter_refunds_total == D(1000)
    assert [s.sale_id for s in acc.voided] == [a]  # still shown: something went back on it


def test_cash_is_given_back_on_a_voided_cash_sale(office: Office) -> None:
    b = office.swept("Alpha Client", P1, pb="500", payment_method="cash")
    cid = office.client_of(b).id  # type: ignore[union-attr]
    assert account(office, cid).voided == ()
    sales.void_sale(office.db, office.manager, b, "annulée pour le test", now=NOW)
    office.db.commit()
    assert [s.sale_id for s in account(office, cid).voided] == [b]
    refused(office, "cette vente : 500 MRU", cid, "501", who=office.manager, sale_id=b)
    refund(office, cid, "500", who=office.manager, sale_id=b)
    acc = account(office, cid)
    assert acc.balance == 0 and acc.totals.counter_refunds_total == D(500)


def test_a_counter_refund_on_a_partner_sale_is_refused(office: Office) -> None:
    """A sale that became a partner sale is no longer the client's: refused here, and so is
    one waiting since before (for the owner: see « G2 as built »)."""
    a = office.swept("Alpha Client", P1, pb="7000", payment_method="cash")
    office.swept("Alpha Client", P1, pb="1000")
    cid = office.client_of(a).id  # type: ignore[union-attr]
    office.edit(a, cash("2000"))
    office.sweep()
    asked = refund(office, cid, "5000", sale_id=a)
    office.edit(a, office.partner_data())
    office.sweep()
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


def test_only_the_credit_that_could_belong_to_a_sale_waiting_for_its_price_is_held(
    office: Office,
) -> None:
    """Review 2: a sale waiting for its price blocked every credit refund. It holds only what
    its P.B could take (its corrected price is at most what it says now)."""
    a = office.swept("Alpha Client", P1, pb="30000")
    cid = office.client_of(a).id  # type: ignore[union-attr]
    pay(office, cid, "40000")
    asked = refund(office, cid, "10000")
    office.edit(a, sale_data("Alpha Client", P1, pb="30000", tickets=with_cancelled_ticket()))
    office.sweep()
    acc = account(office, cid)
    assert acc.totals.credit == D("40000.00") and acc.totals.held_for_prices == D("30000.00")
    approve(office, asked.row.id)  # the 10 000 is the client's whatever the price becomes
    refused(office, "Corrigez d'abord le prix de la vente du", cid, "1", who=office.manager)


def test_a_cash_sale_waiting_for_its_price_gives_back_what_its_pb_no_longer_keeps(
    office: Office,
) -> None:
    """While it waits with a live ticket left, the sale keeps at most its current P.B (the
    share of the live ticket is unknown, never more than the P.B): what it said was received
    above that may go back."""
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
    refused(office, "cette vente : 20.000 MRU", cid, "20001", who=office.manager, sale_id=a)
    refund(office, cid, "20000", who=office.manager, sale_id=a)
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


def test_a_moved_credit_given_back_with_the_managers_word_stops_asking(office: Office) -> None:
    a = office.swept("Alpha Client", P1, pb="10000")
    cid = office.client_of(a).id  # type: ignore[union-attr]
    pay(office, cid, "10000", a)
    office.edit(a, cash("10000"))
    office.sweep()
    refund(office, cid, "6000", who=office.manager, confirm_moved=True)
    assert account(office, cid).moved_credit == D("4000.00")  # the rest still asks
    refund(office, cid, "4000", who=office.manager, confirm_moved=True)
    pay(office, cid, "500")  # a new payment in excess: its own credit, nothing to confirm
    acc = account(office, cid)
    assert acc.totals.credit == D("500.00") and acc.moved_credit == 0
    asked = refund(office, cid, "500")  # the accountant may give it back
    assert asked.row.needs_approval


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

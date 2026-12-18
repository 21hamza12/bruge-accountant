"""Client accounts (phase G2): the rules that keep money from being given back twice or kept on
the wrong person, through the real services on the database of the run (SQLite locally,
Postgres in CI). Each test is a way an earlier G2 lost money (the third review's sequences p1 to
p11 among them, with the true figures), or an honest case that must keep working. Every name is
invented."""

from __future__ import annotations

import secrets
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import select

from app import client_accounts as ca
from app import client_links, clients, sales
from app.client_accounts import AccountConflict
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
        yield Office(s, apart=True)  # each edit a day later: every price stood at a day's end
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
    # back to « Espèces »: it was on « Crédit » once, so it stays a credit sale, owed
    office.edit(a, cash("0.01"))
    office.sweep()
    with pytest.raises(AccountConflict, match="a été à crédit"):
        approve(office, asked.row.id)
    office.db.rollback()
    line = account(office, cid).line(a)
    assert line is not None and line.said_paid and line.remaining == D("0.01")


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


# --- 9. the third review's sequences: no more money leaves than is owed back -----------------


def credit(pb: str, **kw: Any) -> Any:
    return sale_data("Alpha Client", P1, pb=pb, payment_method="credit", **kw)


def given_back(w: Office, client_id: int) -> tuple[Decimal, Decimal]:
    """(from the credit, at the counter) counted on the account."""
    acc = account(w, client_id)
    rows = [r for r in acc.refunds if r.state == ca.STATE_COUNTED]
    return (
        sum((r.row.amount for r in rows if not r.row.at_counter), D(0)),
        sum((r.row.amount for r in rows if r.row.at_counter), D(0)),
    )


def test_p1_a_paid_credit_sale_switched_to_cash_then_lowered_gives_back_once(
    office: Office,
) -> None:
    """Credit 1 000 paid by RG 1 000; the agent switches it to cash, then lowers it to 400.
    The client paid 1 000 for 300 + 400: 300 is owed back, once, from the credit. Before: 600
    at the counter and 600 from the credit."""
    office.swept("Alpha Client", P1, pb="300")  # on « Crédit »
    a = office.swept("Alpha Client", P1, pb="1000")
    cid = office.client_of(a).id  # type: ignore[union-attr]
    pay(office, cid, "1000", a)
    office.edit(a, cash("1000"))
    office.sweep()
    acc = account(office, cid)
    line = acc.line(a)
    assert line is not None and line.said_paid and line.at_sale == 0  # its method is no money
    assert acc.balance == D("300.00")
    office.edit(a, cash("400"))
    office.sweep()
    refused(office, "a été à crédit", cid, "600", who=office.manager, sale_id=a)
    refused(office, "a été à crédit", cid, "1", who=office.manager, sale_id=a, beyond_limit=True)
    assert account(office, cid).available_credit == D("300.00")
    refund(office, cid, "300", who=office.manager)
    refused(office, "crédit du client", cid, "1", who=office.manager)
    assert account(office, cid).balance == 0
    assert given_back(office, cid) == (D(300), D(0))  # = 1 000 paid - (300 + 400) owed


def test_p1b_a_paid_credit_sale_switched_to_cash_then_voided_gives_back_once(
    office: Office,
) -> None:
    """Credit 1 000 paid by RG 1 000, switched to cash, then voided: the 1 000 paid is the
    client's credit (700 once the other sale's 300 is paid); nothing at the counter."""
    office.swept("Alpha Client", P1, pb="300")
    a = office.swept("Alpha Client", P1, pb="1000")
    cid = office.client_of(a).id  # type: ignore[union-attr]
    pay(office, cid, "1000", a)
    office.edit(a, cash("1000"))
    office.sweep()
    sales.void_sale(office.db, office.manager, a, "annulée pour le test", now=NOW)
    office.db.commit()
    acc = account(office, cid)
    assert acc.voided == () and acc.counter_sales == ()
    refused(office, "a été à crédit", cid, "1000", who=office.manager, sale_id=a)
    assert acc.available_credit == D("700.00")
    refund(office, cid, "700", who=office.manager)
    refused(office, "a été à crédit", cid, "1", who=office.manager, sale_id=a)
    assert account(office, cid).balance == 0
    assert given_back(office, cid) == (D(700), D(0))  # = 1 000 paid - 300 owed


def test_p2_cash_corrected_to_credit_is_a_plain_debt_nobody_can_erase(office: Office) -> None:
    """Cash typed by mistake, corrected to « Crédit »: a plain debt, not provisional; no
    answer can turn it into a payment, and nothing goes back at the counter."""
    a = office.swept("Alpha Client", P1, pb="1000", payment_method="cash")
    cid = office.client_of(a).id  # type: ignore[union-attr]
    office.edit(a, credit("1000"))
    office.sweep()
    acc = account(office, cid)
    line = acc.line(a)
    assert acc.balance == D("1000.00") and line is not None
    assert not line.provisional and not line.said_paid
    office.edit(a, credit("600"))
    office.sweep()
    refused(office, "a été à crédit", cid, "400", sale_id=a)
    refused(office, "a été à crédit", cid, "400", who=office.manager, sale_id=a)
    acc = account(office, cid)
    assert acc.balance == D("600.00") and acc.available_credit == 0
    assert given_back(office, cid) == (D(0), D(0))


def test_p3_cash_given_back_then_the_sale_moves_and_its_price_goes_up(office: Office) -> None:
    """1 000 cash, lowered to 600, 400 given back on A; the sale moves to B and goes back to
    1 000 cash, then to « Crédit »: what went back on A counts on B too (per sale, across the
    agency), so nothing more leaves; on « Crédit » B owes it."""
    office.swept("Alpha Client", P1, pb="300")
    a = office.swept("Alpha Client", P1, pb="1000", payment_method="cash")
    cid = office.client_of(a).id  # type: ignore[union-attr]
    other = office.found("Beta Client", P2, pb="200")
    office.edit(a, cash("600"))
    office.sweep()
    refund(office, cid, "400", who=office.manager, sale_id=a)
    link = office.link(a)
    clients.attach_sale(
        office.db, office.accountant, a, other.id, seen_version=link.sale_version,
        seen_client=cid, now=NOW,
    )  # fmt: skip
    office.db.commit()
    office.edit(a, cash("1000"))
    office.sweep()
    assert office.client_of(a).id == other.id  # type: ignore[union-attr]
    on_b = account(office, other.id)
    assert on_b.counter_room(on_b.sale(a)) == 0  # type: ignore[arg-type]
    refused(office, "cette vente : 0 MRU", other.id, "1", who=office.manager, sale_id=a)
    refused(
        office, "Même en le confirmant", other.id, "1", who=office.manager, sale_id=a,
        beyond_limit=True,
    )  # fmt: skip
    office.edit(a, credit("1000"))
    office.sweep()
    refused(office, "a été à crédit", other.id, "1", who=office.manager, sale_id=a)
    # a credit sale allows nothing at the counter: B owes its P.B and the 400 given back on it
    on_b = account(office, other.id)
    assert on_b.balance == D("1600.00") and on_b.line(a).counter_owed == D(400)  # type: ignore[union-attr]
    assert account(office, cid).balance == D("300.00")  # the 400 was entered on A
    assert given_back(office, cid) == (D(0), D(400)) and given_back(office, other.id) == (
        D(0),
        D(0),
    )


def test_p6_a_typed_then_corrected_price_is_shown_and_goes_back_only_once(
    office: Office,
) -> None:
    """10 000 cash typed, corrected to 1 000: the limit allows 9 000 (the sale said 10 000 was
    received). Whoever decides sees both prices; once given, nothing more can go back, even
    beyond the limit."""
    office.swept("Alpha Client", P1, pb="300")
    a = office.swept("Alpha Client", P1, pb="10000", payment_method="cash")
    cid = office.client_of(a).id  # type: ignore[union-attr]
    office.edit(a, cash("1000"))
    office.sweep()
    acc = account(office, cid)
    sale = acc.sale(a)
    assert sale is not None and acc.counter_room(sale) == D(9000)
    assert [(v.pb, v.payment_method) for v in sale.history] == [
        (D(10000), "cash"), (D(1000), "cash"),
    ]  # fmt: skip
    asked = refund(office, cid, "9000", sale_id=a)
    [item] = ca.waiting_items(office.db, office.manager, explain=True)
    assert [v.pb for v in item.history] == [D(10000), D(1000)] and item.blocked is None
    approve(office, asked.row.id)
    refused(office, "cette vente : 0 MRU", cid, "1", who=office.manager, sale_id=a)
    refused(
        office, "Même en le confirmant", cid, "1", who=office.manager, sale_id=a,
        beyond_limit=True,
    )  # fmt: skip
    assert given_back(office, cid) == (D(0), D(9000))


def test_p10_a_counter_refund_then_credit_then_paid_leaves_what_the_cash_did_not_cover(
    office: Office,
) -> None:
    """1 000 cash, lowered to 600, 400 given back; then « Crédit » at 600; 1 000 paid; P.B 650.
    A credit sale allows nothing at the counter: the 400 given back is owed on top of its P.B,
    so the client owes 650 + 400 - 1 000 = 50, and no credit leaves. Before: 350 more went back
    from a credit that did not exist."""
    a = office.swept("Alpha Client", P1, pb="1000", payment_method="cash")
    cid = office.client_of(a).id  # type: ignore[union-attr]
    office.edit(a, cash("600"))
    office.sweep()
    refund(office, cid, "400", who=office.manager, sale_id=a)
    office.edit(a, credit("600"))
    office.sweep()
    acc = account(office, cid)
    line = acc.line(a)
    assert line is not None and not line.provisional and acc.balance == D("1000.00")
    assert (line.price, line.refunded_at_counter, line.counter_owed) == (D(600), D(400), D(400))
    pay(office, cid, "1000")
    office.edit(a, credit("650"))
    office.sweep()
    acc = account(office, cid)
    assert acc.balance == D("50.00") and acc.available_credit == 0
    refused(office, "crédit du client", cid, "1", who=office.manager)
    refused(office, "a été à crédit", cid, "1", who=office.manager, sale_id=a)
    assert given_back(office, cid) == (D(0), D(400))


def test_p11_a_price_raised_after_cash_went_back_then_a_payment(office: Office) -> None:
    """1 000 cash, lowered to 600, 400 given back, raised to 1 000 cash again, then 500 paid
    by RG: the 500 is the client's credit; nothing more at the counter (the highest P.B rule
    and the rises cap both say 0: 1 000 + 400 rises - 1 000 kept - 400 given)."""
    a = office.swept("Alpha Client", P1, pb="1000", payment_method="cash")
    cid = office.client_of(a).id  # type: ignore[union-attr]
    office.edit(a, cash("600"))
    office.sweep()
    refund(office, cid, "400", who=office.manager, sale_id=a)
    office.edit(a, cash("1000"))
    office.sweep()
    pay(office, cid, "500")
    acc = account(office, cid)
    assert acc.balance == D("-500.00") and acc.available_credit == D("500.00")
    assert not acc.line(a).provisional  # type: ignore[union-attr]
    refused(office, "cette vente : 0 MRU", cid, "1", who=office.manager, sale_id=a)
    refused(
        office, "Même en le confirmant", cid, "1", who=office.manager, sale_id=a,
        beyond_limit=True,
    )  # fmt: skip
    refund(office, cid, "500", who=office.manager)
    assert account(office, cid).balance == 0
    assert given_back(office, cid) == (D(500), D(400))  # = 500 paid + 400 the price lost


# --- 10. the honest cases ------------------------------------------------------------------


def test_one_ticket_of_several_cancelled_price_corrected_difference_returned(
    office: Office,
) -> None:
    a = office.swept(
        "Alpha Client", P1, pb="1000", payment_method="cash", tickets=(ticket(31), ticket(32))
    )
    cid = office.client_of(a).id  # type: ignore[union-attr]
    office.edit(a, cash("1000", tickets=(ticket(31), ticket(32, "CANX"))))
    office.sweep()
    refused(office, "cette vente : 0 MRU", cid, "500", sale_id=a)  # correct the price first
    office.edit(a, cash("500", tickets=(ticket(31),)))
    office.sweep()
    refund(office, cid, "500", who=office.manager, sale_id=a)
    acc = account(office, cid)
    assert acc.balance == 0 and acc.totals.counter_refunds_total == D(500)


def test_a_credit_sale_paid_later(office: Office) -> None:
    a = office.swept("Alpha Client", P1, pb="1000")
    cid = office.client_of(a).id  # type: ignore[union-attr]
    assert account(office, cid).balance == D("1000.00")
    pay(office, cid, "1000", a)
    acc = account(office, cid)
    assert acc.balance == 0 and acc.line(a).paid == D(1000)  # type: ignore[union-attr]


def test_a_credit_sale_said_paid_at_the_counter_is_settled_by_recording_the_payment(
    office: Office,
) -> None:
    """Rule 2: on « Crédit », then « Espèces » with nothing recorded: still owed and flagged
    (the flag travels with the line, a reminder prints it); recording the payment settles it,
    no special button."""
    a = office.swept("Alpha Client", P1, pb="1000")
    cid = office.client_of(a).id  # type: ignore[union-attr]
    office.edit(a, cash("1000"))
    office.sweep()
    acc = account(office, cid)
    line = acc.line(a)
    assert acc.balance == D("1000.00") and line is not None
    # flagged on its line, but not provisional: one edit by an agent must not hide a debt from
    # the reminders
    assert line.said_paid and not line.provisional
    [row] = ca.account_list(office.db, office.accountant).rows
    assert row.said_paid == 1 and row.balance == D("1000.00")
    pay(office, cid, "1000", a)
    assert account(office, cid).balance == 0
    assert ca.account_list(office.db, office.accountant).rows == []


@pytest.mark.parametrize("how", ["voided", "partner"])
def test_a_credit_sale_paid_then_voided_or_partner_gives_its_payments_back_as_credit(
    office: Office, how: str
) -> None:
    """Its payments become the client's real credit: the accountant may give it back (with
    the manager's approval)."""
    a = office.swept("Alpha Client", P1, pb="1000")
    office.swept("Alpha Client", P1, pb="300", payment_method="cash")  # keeps the client
    cid = office.client_of(a).id  # type: ignore[union-attr]
    paid = pay(office, cid, "1000", a)
    if how == "voided":
        sales.void_sale(office.db, office.manager, a, "annulée pour le test", now=NOW)
        office.db.commit()
    else:
        ca.withdraw_choice(office.db, office.accountant, paid.row.id, a, now=NOW)
        office.db.commit()
        office.edit(a, office.partner_data())
    office.sweep()
    acc = account(office, cid)
    assert acc.totals.credit == D("1000.00") and acc.available_credit == D("1000.00")
    asked = refund(office, cid, "1000")
    assert asked.row.needs_approval
    approve(office, asked.row.id)
    assert account(office, cid).balance == 0


def test_the_manager_alone_goes_beyond_the_limit_up_to_the_price_rises(office: Office) -> None:
    """1 000 cash, 600 (400 back), 1 000 again (the client paid the 400 again), 600 again: 400
    is due back, beyond the highest P.B rule. Only the manager, ticking, with a reason."""
    a = office.swept("Alpha Client", P1, pb="1000", payment_method="cash")
    cid = office.client_of(a).id  # type: ignore[union-attr]
    office.edit(a, cash("600"))
    office.sweep()
    refund(office, cid, "400", who=office.manager, sale_id=a)
    office.edit(a, cash("1000"))
    office.edit(a, cash("600"))
    office.sweep()
    refused(office, "Seul le gérant peut dépasser", cid, "400", sale_id=a)
    refused(office, "Seul le gérant peut dépasser", cid, "400", sale_id=a, beyond_limit=True)
    refused(office, "Seul le gérant peut dépasser", cid, "400", who=office.manager, sale_id=a)
    refused(
        office, "on ne peut rendre que 400 MRU", cid, "401", who=office.manager, sale_id=a,
        beyond_limit=True,
    )  # fmt: skip
    done = refund(office, cid, "400", who=office.manager, sale_id=a, beyond_limit=True)
    assert done.row.beyond_limit and not done.row.needs_approval
    [event] = [
        e
        for e in office.db.scalars(
            select(AuditEvent).where(AuditEvent.event_type == "client_refund_entered")
        )
        if e.details["refund_id"] == done.row.id
    ]
    assert event.details["beyond_limit"] is True and "Alpha" not in str(event.details)
    refused(
        office, "Même en le confirmant", cid, "1", who=office.manager, sale_id=a,
        beyond_limit=True,
    )  # fmt: skip
    assert account(office, cid).balance == 0
    assert given_back(office, cid) == (D(0), D(800))  # = 1 400 rises - 600 kept


# --- 11. cash given back beyond what the sale allows is owed (review 4) ------------------------


def test_q1_cash_given_back_on_a_cancelled_ticket_then_the_ticket_restored_is_owed(
    office: Office,
) -> None:
    """Cash 1 000, its only ticket cancelled, 1 000 given back, the ticket restored: the sale
    keeps 1 000 again and allows nothing, so the client owes the 1 000 it got back."""
    a = office.swept("Alpha Client", P1, pb="1000", payment_method="cash", tickets=(ticket(41),))
    cid = office.client_of(a).id  # type: ignore[union-attr]
    office.edit(a, cash("1000", tickets=(ticket(41, "CANX"),)))
    office.sweep()
    asked = refund(office, cid, "1000", sale_id=a)  # the accountant's
    approve(office, asked.row.id)
    office.edit(a, cash("1000", tickets=(ticket(41),)))
    office.sweep()
    acc = account(office, cid)
    line = acc.line(a)
    assert line is not None and (line.at_sale, line.refunded_at_counter) == (D(1000), D(1000))
    assert line.counter_owed == D(1000) and line.remaining == D(1000)
    assert acc.balance == D("1000.00") and acc.totals.credit == 0
    assert line.at_sale + line.paid + line.remaining == line.price + line.counter_owed
    [row] = ca.account_list(office.db, office.accountant).rows
    assert row.balance == D("1000.00")
    pay(office, cid, "1000", a)  # the client brings it back: settled
    assert account(office, cid).balance == 0


def test_q1b_a_counter_refund_that_only_waits_is_not_owed(office: Office) -> None:
    a = office.swept("Alpha Client", P1, pb="1000", payment_method="cash", tickets=(ticket(42),))
    cid = office.client_of(a).id  # type: ignore[union-attr]
    office.edit(a, cash("1000", tickets=(ticket(42, "CANX"),)))
    office.sweep()
    asked = refund(office, cid, "1000", sale_id=a)
    office.edit(a, cash("1000", tickets=(ticket(42),)))
    office.sweep()
    acc = account(office, cid)
    assert acc.balance == 0 and acc.line(a).counter_owed == 0  # type: ignore[union-attr]
    with pytest.raises(AccountConflict, match="cette vente : 0 MRU"):
        approve(office, asked.row.id)  # and it can no longer be approved
    office.db.rollback()


def test_q2_two_tickets_cancelled_cash_given_back_one_restored_owes_its_price(
    office: Office,
) -> None:
    """Two tickets cancelled, 1 000 given back, one restored at P.B 500: the sale keeps 500, so
    500 of the 1 000 is owed."""
    a = office.swept(
        "Alpha Client", P1, pb="1000", payment_method="cash", tickets=(ticket(43), ticket(44))
    )
    cid = office.client_of(a).id  # type: ignore[union-attr]
    office.edit(a, cash("1000", tickets=(ticket(43, "CANX"), ticket(44, "CANX"))))
    office.sweep()
    refund(office, cid, "1000", who=office.manager, sale_id=a)
    office.edit(a, cash("500", tickets=(ticket(43), ticket(44, "CANX"))))
    office.sweep()
    assert account(office, cid).balance == 0  # its price waits: it counts nothing yet
    office.edit(a, cash("500", tickets=(ticket(43), ticket(45))))
    office.sweep()
    acc = account(office, cid)
    line = acc.line(a)
    assert line is not None and line.counter_owed == D(500) and acc.balance == D("500.00")


def test_q3_cash_given_back_then_credit_then_cash_then_the_payment_received(
    office: Office,
) -> None:
    """Cash 1 000 and an open credit sale of 300; price to 600, 400 given back; method to
    « Crédit » then back to cash; the accountant records the 1 000 received. The client paid
    1 000 and got 400: 600 net for the 600 sale, and still owes the 300. No credit, nothing
    may be given back."""
    office.swept("Alpha Client", P1, pb="300")
    a = office.swept("Alpha Client", P1, pb="1000", payment_method="cash")
    cid = office.client_of(a).id  # type: ignore[union-attr]
    office.edit(a, cash("600"))
    office.sweep()
    refund(office, cid, "400", who=office.manager, sale_id=a)
    office.edit(a, credit("600"))
    office.edit(a, cash("600"))
    office.sweep()
    acc = account(office, cid)
    line = acc.line(a)
    assert line is not None and line.said_paid and line.counter_owed == D(400)
    assert acc.balance == D("1300.00")  # 600 + 400 given back + 300
    pay(office, cid, "1000", a)
    acc = account(office, cid)
    assert acc.balance == D("300.00") and acc.totals.credit == 0 and acc.available_credit == 0
    assert acc.line(a).remaining == 0  # type: ignore[union-attr]
    refused(office, "crédit du client", cid, "1", who=office.manager)
    refused(office, "a été à crédit", cid, "1", who=office.manager, sale_id=a)


def test_q4_a_sale_moved_shows_the_room_left_on_every_account(office: Office) -> None:
    """400 given back on A, the sale moved to B: the form on B shows what is left for the sale
    (0), the same figure the request is checked with."""
    office.swept("Alpha Client", P1, pb="300")
    a = office.swept("Alpha Client", P1, pb="1000", payment_method="cash")
    cid = office.client_of(a).id  # type: ignore[union-attr]
    other = office.found("Beta Client", P2, pb="200")
    office.edit(a, cash("600"))
    office.sweep()
    refund(office, cid, "400", who=office.manager, sale_id=a)
    link = office.link(a)
    clients.attach_sale(
        office.db, office.accountant, a, other.id, seen_version=link.sale_version,
        seen_client=cid, now=NOW,
    )  # fmt: skip
    office.db.commit()
    on_b = account(office, other.id)
    sale = on_b.sale(a)
    assert sale is not None and on_b.counter_room(sale) == 0 and on_b.given_back(a) == D(400)
    refused(office, "cette vente : 0 MRU", other.id, "400", who=office.manager, sale_id=a)
    assert on_b.balance == D("200.00")  # within what it allows: nothing owed


# --- 12. a price that lasted less than a day is not evidence of cash (review 4) ----------------


def test_q5_a_price_corrected_the_same_day_opens_no_room(office: Office) -> None:
    """100 000 typed, corrected to 1 000 the same day: a typo. The till was counted on 1 000,
    so nothing may go back; the form still shows both prices and marks the first."""
    office.swept("Alpha Client", P1, pb="300")
    a = office.swept("Alpha Client", P1, pb="100000", payment_method="cash")
    cid = office.client_of(a).id  # type: ignore[union-attr]
    office.edit(a, cash("1000"), same_day=True)
    office.sweep()
    acc = account(office, cid)
    sale = acc.sale(a)
    assert sale is not None and acc.counter_room(sale) == 0
    assert [(v.pb, v.counts, v.corrected) for v in sale.history] == [
        (D(100000), False, True), (D(1000), True, False),
    ]  # fmt: skip
    refused(office, "cette vente : 0 MRU", cid, "99000", sale_id=a)
    refused(
        office, "Même en le confirmant", cid, "1", who=office.manager, sale_id=a,
        beyond_limit=True,
    )  # fmt: skip


def test_q6_a_price_toggled_the_same_day_raises_no_cap(office: Office) -> None:
    """1 000 then 0 / 1 000 five times in one day: the manager's cap was 3 000 for one 1 000
    ticket. Only the price at the end of the day counts: 0, so nothing goes back."""
    office.swept("Alpha Client", P1, pb="300")
    a = office.swept("Alpha Client", P1, pb="1000", payment_method="cash")
    cid = office.client_of(a).id  # type: ignore[union-attr]
    for pb in ("0", "1000", "0", "1000", "0"):
        office.edit(a, cash(pb), same_day=True)
    office.sweep()
    acc = account(office, cid)
    sale = acc.sale(a)
    assert sale is not None and sale.item().rises == 0 and acc.counter_room(sale) == 0
    assert [v.counts for v in sale.history] == [False] * 5 + [True]
    refused(
        office, "Même en le confirmant", cid, "1", who=office.manager, sale_id=a,
        beyond_limit=True,
    )  # fmt: skip


def test_q7_the_price_that_stood_at_the_end_of_each_day_counts(office: Office) -> None:
    """1 000 on day one (the till counted it), a typo of 9 000 corrected to 600 the next day:
    400 may go back, not 8 400."""
    office.swept("Alpha Client", P1, pb="300")
    a = office.swept("Alpha Client", P1, pb="1000", payment_method="cash")
    cid = office.client_of(a).id  # type: ignore[union-attr]
    office.edit(a, cash("9000"))
    office.edit(a, cash("600"), same_day=True)
    office.sweep()
    acc = account(office, cid)
    sale = acc.sale(a)
    assert sale is not None and acc.counter_room(sale) == D(400)
    assert [v.counts for v in sale.history] == [True, False, True]
    refused(office, "cette vente : 400 MRU", cid, "401", who=office.manager, sale_id=a)
    refund(office, cid, "400", who=office.manager, sale_id=a)
    assert account(office, cid).balance == D("300.00")


# --- 13. a cancellation is not a typo: it never lowers what a day received ---------------------


def test_q8_a_ticket_cancelled_at_pb_0_the_same_day_gives_its_cash_back(office: Office) -> None:
    """The common honest case: 1 000 cash, the ticket cancelled and the P.B set to 0 the same
    day. The day received 1 000 (the last version still a live sale): 1 000 may go back, once."""
    a = office.swept("Alpha Client", P1, pb="1000", payment_method="cash", tickets=(ticket(51),))
    cid = office.client_of(a).id  # type: ignore[union-attr]
    office.edit(a, cash("0", tickets=(ticket(51, "CANX"),)), same_day=True)
    office.sweep()
    acc = account(office, cid)
    sale = acc.sale(a)
    assert sale is not None and acc.counter_room(sale) == D(1000)
    assert [(v.pb, v.counts, v.corrected, v.cancelled) for v in sale.history] == [
        (D(1000), True, False, False), (D(0), False, False, True),
    ]  # fmt: skip
    refused(office, "cette vente : 1.000 MRU", cid, "1001", who=office.manager, sale_id=a)
    refund(office, cid, "1000", who=office.manager, sale_id=a)
    acc = account(office, cid)
    sale = acc.sale(a)
    assert sale is not None and acc.counter_room(sale) == 0 and acc.given_back(a) == D(1000)
    assert acc.balance == 0 and sale.item().counter_owed == 0
    refused(office, "cette vente : 0 MRU", cid, "1", who=office.manager, sale_id=a)


def test_q9_a_cash_sale_voided_the_same_day_gives_its_cash_back(office: Office) -> None:
    a = office.swept("Alpha Client", P1, pb="1000", payment_method="cash")
    cid = office.client_of(a).id  # type: ignore[union-attr]
    sales.void_sale(office.db, office.manager, a, "annulée pour le test", now=NOW)
    office.db.commit()
    acc = account(office, cid)
    voided = acc.voided_sale(a)
    assert voided is not None and acc.counter_room(voided) == D(1000)
    assert [(v.counts, v.voided) for v in voided.history] == [(True, False), (False, True)]
    refund(office, cid, "1000", who=office.manager, sale_id=a)
    assert account(office, cid).balance == 0


def test_q10_one_ticket_of_two_cancelled_and_the_price_halved_the_same_day(
    office: Office,
) -> None:
    a = office.swept(
        "Alpha Client", P1, pb="1000", payment_method="cash", tickets=(ticket(52), ticket(53))
    )
    cid = office.client_of(a).id  # type: ignore[union-attr]
    office.edit(a, cash("500", tickets=(ticket(52), ticket(53, "CANX"))), same_day=True)
    office.sweep()
    acc = account(office, cid)
    sale = acc.sale(a)
    assert sale is not None and acc.counter_room(sale) == D(500)
    refused(office, "cette vente : 500 MRU", cid, "501", who=office.manager, sale_id=a)


def test_q11_a_typo_corrected_then_the_ticket_cancelled_the_next_day(office: Office) -> None:
    """100 000 typed, corrected to 1 000 the same day, the ticket cancelled at P.B 0 the next
    day: the till counted 1 000, so 1 000 may go back, not 100 000, even for the manager."""
    office.swept("Alpha Client", P1, pb="300")
    a = office.swept("Alpha Client", P1, pb="100000", payment_method="cash", tickets=(ticket(54),))
    cid = office.client_of(a).id  # type: ignore[union-attr]
    office.edit(a, cash("1000", tickets=(ticket(54),)), same_day=True)
    office.edit(a, cash("0", tickets=(ticket(54, "CANX"),)))
    office.sweep()
    acc = account(office, cid)
    sale = acc.sale(a)
    assert sale is not None and acc.counter_room(sale) == D(1000)
    assert sale.item().rises == D(1000)
    refused(
        office, "Même en le confirmant", cid, "1001", who=office.manager, sale_id=a,
        beyond_limit=True,
    )  # fmt: skip
    refund(office, cid, "1000", who=office.manager, sale_id=a)
    assert account(office, cid).balance == D("300.00")


def test_q12_a_typo_corrected_then_cancelled_all_the_same_day(office: Office) -> None:
    """100 000 typed, corrected to 1 000, then the ticket cancelled at P.B 0, all the same day:
    the last live price of the day is 1 000; the typo is still marked, the cancellation is not
    taken for one."""
    office.swept("Alpha Client", P1, pb="300")
    a = office.swept("Alpha Client", P1, pb="100000", payment_method="cash", tickets=(ticket(55),))
    cid = office.client_of(a).id  # type: ignore[union-attr]
    office.edit(a, cash("1000", tickets=(ticket(55),)), same_day=True)
    office.edit(a, cash("0", tickets=(ticket(55, "CANX"),)), same_day=True)
    office.sweep()
    acc = account(office, cid)
    sale = acc.sale(a)
    assert sale is not None and acc.counter_room(sale) == D(1000)
    assert [(v.pb, v.counts, v.corrected) for v in sale.history] == [
        (D(100000), False, True), (D(1000), True, False), (D(0), False, False),
    ]  # fmt: skip
    refused(
        office, "Même en le confirmant", cid, "1001", who=office.manager, sale_id=a,
        beyond_limit=True,
    )  # fmt: skip


# --- what the figures rest on (the review of G2) ----------------------------------------------


def test_r1_a_price_corrected_with_its_cancellation_needs_the_manager_beyond_the_later_pb(
    office: Office,
) -> None:
    """1 000 cash, the ticket cancelled the same day with the P.B typed 600: the day received
    1 000, but whether 600 was the price or what is due back is not known. Up to 600 goes back
    as usual; beyond, the manager alone, confirming, up to the 1 000."""
    office.swept("Alpha Client", P1, pb="300")
    a = office.swept("Alpha Client", P1, pb="1000", payment_method="cash", tickets=(ticket(61),))
    cid = office.client_of(a).id  # type: ignore[union-attr]
    office.edit(a, cash("600", tickets=(ticket(61, "CANX"),)), same_day=True)
    office.sweep()
    acc = account(office, cid)
    sale = acc.sale(a)
    assert sale is not None
    assert [(v.pb, v.counts, v.cancel_price) for v in sale.history] == [
        (D(1000), True, D(600)), (D(600), False, None),
    ]  # fmt: skip
    assert acc.counter_room(sale) == D(600)
    refused(office, "corrigé avec l'annulation", cid, "601", sale_id=a)
    refused(office, "corrigé avec l'annulation", cid, "601", who=office.manager, sale_id=a)
    refund(office, cid, "600", who=office.manager, sale_id=a)
    refused(office, "au plus 0 MRU", cid, "1", who=office.manager, sale_id=a)
    refund(office, cid, "400", who=office.manager, sale_id=a, beyond_limit=True)
    refused(
        office, "Même en le confirmant", cid, "1", who=office.manager, sale_id=a,
        beyond_limit=True,
    )  # fmt: skip
    assert account(office, cid).balance == D("300.00")


def test_r1b_a_cancellation_at_pb_0_or_at_the_same_pb_changes_nothing(office: Office) -> None:
    a = office.swept("Alpha Client", P1, pb="1000", payment_method="cash", tickets=(ticket(62),))
    b = office.swept("Alpha Client", P1, pb="800", payment_method="cash", tickets=(ticket(63),))
    cid = office.client_of(a).id  # type: ignore[union-attr]
    office.edit(a, cash("0", tickets=(ticket(62, "CANX"),)), same_day=True)
    office.edit(b, cash("800", tickets=(ticket(63, "CANX"),)), same_day=True)
    office.sweep()
    acc = account(office, cid)
    for sale_id, room in ((a, D(1000)), (b, D(800))):
        sale = acc.sale(sale_id)
        assert sale is not None and acc.counter_room(sale) == room
        assert all(v.cancel_price is None for v in sale.history)


def test_r1c_a_partner_version_the_same_day_is_not_the_price_corrected_with_the_cancellation(
    office: Office,
) -> None:
    """50 000 cash; the same day a partner version holding the cancelled ticket (its P.B the
    lowest), then a direct one at 40 000: only the direct one says the corrected price."""
    a = office.swept("Alpha Client", P1, pb="50000", payment_method="cash", tickets=(ticket(64),))
    cid = office.client_of(a).id  # type: ignore[union-attr]
    partner = sale_data(
        None, ag_kind="partner", partner_id=office.partner.id, pb=None,
        tickets=(ticket(64, "CANX"),),
    )  # fmt: skip
    office.edit(a, partner, same_day=True)
    office.edit(a, cash("40000", tickets=(ticket(64, "CANX"),)), same_day=True)
    office.sweep()
    sale = account(office, cid).sale(a)
    assert sale is not None
    [first, between, last] = sale.history
    assert not between.direct and between.gone and 0 < between.pb < D(40000)
    assert (first.pb, first.counts, first.cancel_price) == (D(50000), True, D(40000))
    assert last.cancel_price is None


def test_r2_a_price_raised_after_cash_went_back_is_shown_and_counted(office: Office) -> None:
    """1 000 cash, lowered to 600 the next day, 400 given back, raised to 1 000 a day later:
    the rise is taken as cash paid again (nothing owed), so it is shown to be checked, and the
    client is listed on « Comptes clients » although its account is settled."""
    a = office.swept("Alpha Client", P1, pb="1000", payment_method="cash")
    cid = office.client_of(a).id  # type: ignore[union-attr]
    office.edit(a, cash("600"))
    office.sweep()
    refund(office, cid, "400", who=office.manager, sale_id=a, refunded_on=str(NOW.date()))
    assert not account(office, cid).sale(a).rose_after_refund  # type: ignore[union-attr]
    office.edit(a, cash("1000"))
    office.sweep()
    acc = account(office, cid)
    sale = acc.sale(a)
    assert sale is not None and sale.rose_after_refund and acc.balance == 0
    [row] = [r for r in ca.account_list(office.db, office.accountant).rows if r.client.id == cid]
    assert row.rose_after_refund == 1 and row.balance == 0


def test_r3_cash_given_back_while_the_sale_was_on_another_client_says_so(office: Office) -> None:
    a = office.swept("Alpha Client", P1, pb="1000", payment_method="cash")
    cid = office.client_of(a).id  # type: ignore[union-attr]
    other = office.found("Beta Client", P2, pb="200")
    office.edit(a, cash("600"))
    office.sweep()
    refund(office, cid, "400", who=office.manager, sale_id=a)
    assert account(office, cid).sale(a).given_elsewhere(cid) == ()  # type: ignore[union-attr]
    link = office.link(a)
    clients.attach_sale(
        office.db, office.accountant, a, other.id, seen_version=link.sale_version,
        seen_client=cid, now=NOW,
    )  # fmt: skip
    office.db.commit()
    on_b = account(office, other.id).sale(a)
    assert on_b is not None and on_b.given_elsewhere(other.id) == (cid,)
    assert ca.client_codes(office.db, office.agency_id, [cid]) == {cid: office.client(cid).code}

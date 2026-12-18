"""Client accounts, the application side (phase G2): through the real services, on the database
of the run (SQLite locally, Postgres in CI). Every name is invented."""

from __future__ import annotations

import secrets
from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import select

from app import client_accounts as ca
from app import client_links, clients
from app.client_accounts import AccountConflict, AccountForbidden, ClientAccountError
from app.db import make_engine, make_session_factory
from app.models import (
    AuditEvent,
    ClientPayment,
    ClientPaymentChoice,
)
from app.sales import TicketInput
from tests.client_support import NOW, P1, P2, P3, Office, sale_data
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


def pay(w: Office, client_id: int, amount: str, *chosen: int, who: Any = None, **kw: Any) -> Any:
    actor = who or w.accountant
    written = ca.record_payment(
        w.db, actor, client_id, amount=amount, method=kw.pop("method", "cash"),
        received_by_user_id=actor.id, request_key=kw.pop("request_key", key()),
        chosen=chosen, now=NOW, **kw,
    )  # fmt: skip
    w.db.commit()
    return written


def account(w: Office, client_id: int) -> ca.ClientAccount:
    return ca.get_account(w.db, w.accountant, client_id)


def owed(acc: ca.ClientAccount, sale_id: int) -> tuple[object, ...]:
    line = acc.line(sale_id)
    assert line is not None
    return line.at_sale + line.paid, line.remaining


def three_sales(w: Office) -> tuple[int, int, int, int]:
    """Alpha: 10 000 and 5 000 on credit, 7 000 in cash."""
    a = w.swept("Alpha Client", P1, pb="10000")
    b = w.swept("Alpha Client", P1, pb="5000")
    c = w.swept("Alpha Client", P1, pb="7000", payment_method="cash")
    client = w.client_of(a)
    assert client is not None
    return client.id, a, b, c


# --- the account ------------------------------------------------------------------------------


def test_a_credit_sale_is_owed_a_cash_sale_is_paid_that_day(office: Office) -> None:
    client, a, b, c = three_sales(office)
    acc = account(office, client)
    assert acc.balance == D("15000.00")
    assert owed(acc, a) == (0, D("10000")) and owed(acc, c) == (D("7000"), 0)


def test_a_payment_is_numbered_and_spread_oldest_first(office: Office) -> None:
    client, a, b, _c = three_sales(office)
    first = pay(office, client, "12000")
    second = pay(office, client, "1000")
    assert (first.row.number, second.row.number) == ("RG2612-0001", "RG2612-0002")
    acc = account(office, client)
    assert owed(acc, a) == (D("10000"), 0) and owed(acc, b) == (D("3000"), D("2000"))
    assert acc.balance == D("2000.00")
    assert acc.totals.oldest_unpaid == acc.sale(b).day  # type: ignore[union-attr]
    event = office.db.scalars(
        select(AuditEvent).where(AuditEvent.event_type == "client_payment_recorded")
    ).first()
    assert event is not None and "Alpha" not in str(event.details)


def test_a_double_click_writes_once_and_a_reused_key_is_refused(office: Office) -> None:
    client, *_ = three_sales(office)
    k = key()
    one = pay(office, client, "1000", request_key=k)
    again = pay(office, client, "1000", request_key=k)
    assert one.created and not again.created and again.row.id == one.row.id
    with pytest.raises(ca.StaleRequestKey):
        pay(office, client, "2000", request_key=k)
    assert len(office.db.scalars(select(ClientPayment)).all()) == 1


def test_a_ticked_sale_is_paid_first_and_keeps_its_client_until_the_tick_is_withdrawn(
    office: Office,
) -> None:
    client, a, b, _c = three_sales(office)
    written = pay(office, client, "6000", b)
    acc = account(office, client)
    assert owed(acc, b) == (D("5000"), 0) and owed(acc, a) == (D("1000"), D("9000"))
    other = office.found("Beta Client", P2)
    assert not client_links.may_change_client(office.db, office.agency_id, b)
    link = office.link(b)
    with pytest.raises(clients.ClientConflict) as refused:
        clients.attach_sale(
            office.db, office.accountant, b, other.id, seen_version=link.sale_version,
            seen_client=client, now=NOW,
        )  # fmt: skip
    assert "RG2612-0001" in str(refused.value) and "Retirer ce choix" in str(refused.value)
    office.db.rollback()
    with pytest.raises(clients.ClientConflict):
        clients.detach_sale(
            office.db, office.accountant, b, seen_version=link.sale_version, seen_client=client,
            now=NOW,
        )  # fmt: skip
    office.db.rollback()
    ca.withdraw_choice(office.db, office.accountant, written.row.id, b, now=NOW)
    ca.withdraw_choice(office.db, office.accountant, written.row.id, b, now=NOW)  # twice: same
    office.db.commit()
    assert client_links.may_change_client(office.db, office.agency_id, b)
    acc = account(office, client)
    assert owed(acc, a) == (D("6000"), D("4000"))  # the money follows the oldest again
    clients.attach_sale(
        office.db, office.accountant, b, other.id, seen_version=link.sale_version,
        seen_client=client, now=NOW,
    )  # fmt: skip
    office.db.commit()
    assert account(office, client).balance == D("4000.00")
    assert account(office, other.id).balance == D("29000.00")  # its own 24 000 + 5 000


def test_only_a_linked_sale_that_still_owes_can_be_ticked(office: Office) -> None:
    client, a, b, c = three_sales(office)
    with pytest.raises(AccountConflict):
        pay(office, client, "100", c)  # paid at the counter
    office.db.rollback()
    office.edit(a, sale_data("Alpha Autre", P1, pb="10000"))
    assert office.sweep() == 0
    assert office.link(a).status != "linked"  # it waits, its former client kept
    acc = account(office, client)
    assert acc.sale(a) is not None and acc.balance == D("15000.00")  # still its debt
    with pytest.raises(AccountConflict, match="vérification"):
        pay(office, client, "100", a)
    office.db.rollback()


def test_a_sale_corrected_or_voided_after_payment_rebalances_the_account(office: Office) -> None:
    client, a, b, _c = three_sales(office)
    pay(office, client, "12000")
    office.edit(a, sale_data("Alpha Client", P1, pb="8000"))
    office.sweep()
    acc = account(office, client)
    assert owed(acc, a) == (D("8000"), 0) and owed(acc, b) == (D("4000"), D("1000"))
    from app import sales

    sales.void_sale(office.db, office.manager, a, "annulée pour le test", now=NOW)
    office.db.commit()
    acc = account(office, client)
    assert acc.balance == D("-7000.00") and acc.totals.credit == D("7000.00")


def test_merged_clients_are_one_account(office: Office) -> None:
    kept = office.found("Gamma Un", P1)
    gone = office.found("Gamma Deux", P2)
    pay(office, gone.id, "4000")
    clients.merge_clients(office.db, office.accountant, keep_id=kept.id, merge_id=gone.id, now=NOW)
    office.db.commit()
    acc = account(office, kept.id)
    assert acc.balance == D("44000.00") and len(acc.payments) == 1
    with pytest.raises(AccountConflict):
        account(office, gone.id)
    office.db.rollback()


def test_a_sale_without_a_name_is_a_debt_without_a_name(office: Office) -> None:
    office.swept(None)  # « CLIENT », no phone: belongs to nobody
    found = ca.account_list(office.db, office.accountant)
    assert found.unnamed.total == D("24000") and len(found.unnamed.sales) == 1


def test_a_sale_holding_a_cancelled_ticket_is_shown_and_counts_nothing(office: Office) -> None:
    tickets = (
        TicketInput(
            doc_number="3949000001", airline="199", total_doc="21368", pax_name="SYNTH/ONE",
            pax_type="ADT", rloc="ABC123", trnc="TKTT",
        ),
        TicketInput(
            doc_number="3949000002", airline="199", total_doc="21368", pax_name="SYNTH/TWO",
            pax_type="ADT", rloc="ABC123", trnc="CANX",
        ),
    )  # fmt: skip
    sale = office.swept("Delta Client", P3, pb="40000", tickets=tickets)
    client = office.client_of(sale)
    assert client is not None
    acc = account(office, client.id)
    assert acc.balance == 0 and [x.item_id for x in acc.totals.to_correct] == [sale]
    rows = ca.account_list(office.db, office.accountant).rows
    assert [(r.client.id, r.to_correct) for r in rows] == [(client.id, 1)]


# --- money given back, cancellations, the manager's decisions ---------------------------------


def refund(w: Office, client_id: int, amount: str, who: Any = None, **kw: Any) -> Any:
    written = ca.request_refund(
        w.db, who or w.accountant, client_id, amount=amount, method="cash",
        reason="billet annulé par la compagnie", request_key=key(), now=NOW, **kw,
    )  # fmt: skip
    w.db.commit()
    return written


def test_money_given_back_waits_for_the_manager_and_never_exceeds_the_credit(
    office: Office,
) -> None:
    client, *_ = three_sales(office)
    pay(office, client, "20000")
    assert account(office, client).totals.credit == D("5000.00")
    with pytest.raises(AccountConflict, match="crédit"):
        refund(office, client, "6000")
    office.db.rollback()
    asked = refund(office, client, "3000")
    assert asked.row.needs_approval and account(office, client).balance == D("-5000.00")
    with pytest.raises(AccountConflict):  # 3 000 already wait: 2 000 left to give back
        refund(office, client, "2500")
    office.db.rollback()
    with pytest.raises(AccountForbidden):  # the accountant does not approve
        ca.decide(office.db, office.accountant, decision="approve", refund_id=asked.row.id, now=NOW)
    office.db.rollback()
    with pytest.raises(ClientAccountError):  # a rejection needs a reason
        ca.decide(office.db, office.manager, decision="reject", refund_id=asked.row.id, now=NOW)
    office.db.rollback()
    assert len(ca.waiting_items(office.db, office.manager)) == 1
    ca.decide(office.db, office.manager, decision="approve", refund_id=asked.row.id, now=NOW)
    office.db.commit()
    assert account(office, client).balance == D("-2000.00")
    assert ca.waiting_items(office.db, office.manager) == []
    mine = refund(office, client, "2000", who=office.manager)  # the manager's counts at once
    assert not mine.row.needs_approval and account(office, client).balance == 0


def test_money_given_back_at_the_counter_moves_no_balance(office: Office) -> None:
    client, _a, _b, c = three_sales(office)
    with pytest.raises(AccountConflict, match="corrigez d'abord le P.B"):
        refund(office, client, "3000", who=office.manager, sale_id=c)  # nothing is due back yet
    office.db.rollback()
    office.edit(c, sale_data("Alpha Client", P1, pb="4000", payment_method="cash"))
    office.sweep()
    back = refund(office, client, "3000", who=office.manager, sale_id=c)
    assert back.row.at_counter
    acc = account(office, client)
    assert acc.balance == D("15000.00") and acc.line(c).refunded_at_counter == D("3000")  # type: ignore[union-attr]
    with pytest.raises(AccountConflict, match="cette vente : 0 MRU"):
        refund(office, client, "1", who=office.manager, sale_id=c)  # 7 000 - 4 000 given back
    office.db.rollback()


def test_a_cancellation_by_the_manager_counts_at_once_and_releases_the_ticks(
    office: Office,
) -> None:
    client, _a, b, _c = three_sales(office)
    written = pay(office, client, "5000", b)
    ca.request_cancellation(
        office.db, office.manager, written.row.id, reason="saisi deux fois", request_key=key(),
        now=NOW,
    )  # fmt: skip
    office.db.commit()
    assert account(office, client).balance == D("15000.00")
    assert client_links.may_change_client(office.db, office.agency_id, b)
    with pytest.raises(AccountConflict):
        ca.request_cancellation(
            office.db, office.manager, written.row.id, reason="saisi deux fois",
            request_key=key(), now=NOW,
        )  # fmt: skip
    office.db.rollback()
    assert office.db.scalars(select(ClientPaymentChoice.withdrawn_reason)).all() == [
        "payment_cancelled"
    ]


def test_an_accountants_cancellation_waits_then_counts_once_approved(office: Office) -> None:
    client, *_ = three_sales(office)
    written = pay(office, client, "5000")
    asked = ca.request_cancellation(
        office.db, office.accountant, written.row.id, reason="mauvais client",
        request_key=key(), now=NOW,
    )  # fmt: skip
    office.db.commit()
    assert account(office, client).balance == D("10000.00")  # still counts while it waits
    with pytest.raises(AccountConflict):
        ca.request_cancellation(
            office.db, office.accountant, written.row.id, reason="mauvais client",
            request_key=key(), now=NOW,
        )  # fmt: skip
    office.db.rollback()
    ca.decide(
        office.db, office.manager, decision="reject", cancellation_id=asked.row.id,
        note="le paiement est juste", now=NOW,
    )  # fmt: skip
    office.db.commit()
    assert account(office, client).balance == D("10000.00")
    again = ca.request_cancellation(
        office.db, office.accountant, written.row.id, reason="vraiment une erreur",
        request_key=key(), now=NOW,
    )  # fmt: skip
    ca.decide(office.db, office.manager, decision="approve", cancellation_id=again.row.id, now=NOW)
    office.db.commit()
    assert account(office, client).balance == D("15000.00")


def test_an_accountant_alone_cannot_enter_what_nobody_could_approve(office: Office) -> None:
    client, *_ = three_sales(office)
    pay(office, client, "20000")
    office.manager.is_active = False
    office.db.commit()
    with pytest.raises(ClientAccountError, match="gérant"):
        refund(office, client, "1000")
    office.db.rollback()


def test_agents_see_and_write_nothing(office: Office) -> None:
    client, *_ = three_sales(office)
    for call in (
        lambda: ca.get_account(office.db, office.staff, client),
        lambda: ca.account_list(office.db, office.staff),
        lambda: pay(office, client, "100", who=office.staff),
    ):
        with pytest.raises(AccountForbidden):
            call()
        office.db.rollback()
    denied = office.db.scalars(
        select(AuditEvent).where(AuditEvent.event_type == "permission_denied")
    ).all()
    assert len(denied) == 3


def test_a_payment_dated_in_the_future_or_on_credit_is_refused(office: Office) -> None:
    client, *_ = three_sales(office)
    for bad in (
        {"paid_on": (NOW.date() + timedelta(days=1)).isoformat()},
        {"method": "credit"},
        {"amount": "0"},
    ):
        with pytest.raises(ClientAccountError):
            pay(office, client, bad.pop("amount", "100"), **bad)
        office.db.rollback()


# --- « Comptes clients » ----------------------------------------------------------------------


def test_the_list_shows_who_owes_the_oldest_debt_first_and_searches(office: Office) -> None:
    client, *_ = three_sales(office)
    other = office.found("Epsilon Client", P2, pb="3000")
    settled = office.found("Zeta Client", P3, pb="100")
    pay(office, settled.id, "100")
    found = ca.account_list(office.db, office.accountant)
    assert [r.client.id for r in found.rows] == [client, other.id]
    assert found.owed_total == D("18000.00")
    assert [r.client.id for r in ca.account_list(office.db, office.accountant, "epsilon").rows] == [
        other.id
    ]
